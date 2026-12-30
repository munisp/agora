"""SPEC-W120: ml/asr-ng pipeline tests on SYNTHETIC fixtures.

Wavs are generated with the stdlib wave module; the "probe" is the real
one (prepare.probe_wav). No datasets are downloaded, nothing is trained —
these tests pin the pipeline's data contract (SPEC §2.2).
"""

from __future__ import annotations

import json
import math
import struct
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import export_ct2  # noqa: E402
import export_tzf_manifest  # noqa: E402
import prepare  # noqa: E402


def write_wav(path: Path, seconds: float = 1.0, rate: int = 16_000, channels: int = 1) -> None:
    n = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(n):
            s = int(8000 * math.sin(2 * math.pi * 440 * i / rate))
            for _ in range(channels):
                frames += struct.pack("<h", s)
        w.writeframes(bytes(frames))


@pytest.fixture
def corpus(tmp_path):
    wavs = []
    for i, (secs, tone) in enumerate([(1.0, True), (2.0, True), (0.1, False), (1.5, False)]):
        p = tmp_path / f"u{i}.wav"
        write_wav(p, seconds=secs)
        wavs.append((p, tone))
    manifest = tmp_path / "src.jsonl"
    with open(manifest, "w", encoding="utf-8") as fh:
        # yo records: two tone-marked (ọ̀, á), one short (dropped),
        # one plain; plus one ha record (filtered out for --language yo).
        texts = ["ọ̀kúnrin", "mo fẹ́ ra á", "kí", "ile"]
        for (p, _), text in zip(wavs, texts):
            fh.write(json.dumps({
                "audio_path": str(p), "text": text,
                "language": "yo", "source": "fixture",
            }) + "\n")
        fh.write(json.dumps({
            "audio_path": str(wavs[0][0]), "text": "sannu",
            "language": "ha", "source": "fixture",
        }) + "\n")
    return manifest


def test_prepare_filters_probes_and_audits_tone(tmp_path, corpus):
    out = tmp_path / "yo"
    stats = prepare.prepare([str(corpus)], "yo", str(out))
    assert stats.total == 5
    assert stats.kept == 3  # short wav dropped; ha filtered
    assert stats.dropped.get("bad_duration") == 1
    assert stats.dropped.get("wrong_language") == 1
    assert stats.tone_marked == 2  # ọ̀kúnrin + "mo fẹ́ ra á"
    train = (tmp_path / "yo.train.jsonl").read_text(encoding="utf-8").strip().splitlines()
    dev = (tmp_path / "yo.dev.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(train) + len(dev) == 3
    texts = [json.loads(line)["text"] for line in train + dev]
    assert "ọ̀kúnrin" in texts  # NFC preserved


def test_prepare_refuses_empty(tmp_path):
    manifest = tmp_path / "empty.jsonl"
    manifest.write_text("")
    with pytest.raises(SystemExit) as exc:
        prepare.prepare([str(manifest)], "yo", str(tmp_path / "x"))
    assert exc.value.code == 2


def test_prepare_drops_bad_audio(tmp_path):
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not a wav")
    good = tmp_path / "good.wav"
    write_wav(good)
    manifest = tmp_path / "m.jsonl"
    with open(manifest, "w") as fh:
        for p in (bad, good):
            fh.write(json.dumps({
                "audio_path": str(p), "text": "ọ̀rọ̀",
                "language": "yo", "source": "fixture",
            }) + "\n")
    stats = prepare.prepare([str(manifest)], "yo", str(tmp_path / "y"))
    assert stats.kept == 1
    assert any(k.startswith("unreadable_audio") for k in stats.dropped)


def test_export_tzf_manifest_shape(tmp_path, corpus):
    out = tmp_path / "yo"
    prepare.prepare([str(corpus)], "yo", str(out))
    cuts = tmp_path / "yo.cuts.jsonl"
    count = export_tzf_manifest.convert(str(tmp_path / "yo.train.jsonl"), str(cuts))
    assert count > 0
    rec = json.loads(cuts.read_text(encoding="utf-8").splitlines()[0])
    assert rec["language"] == "yo"
    assert rec["duration"] and rec["duration"] > 0
    assert rec["supervisions"][0]["text"] == rec["text"]
    assert rec["id"].startswith("cut-")


def test_export_ct2_register_atomic_flip(tmp_path):
    registry = tmp_path / "stt-registry.json"
    registry.write_text(json.dumps({
        "version": 1,
        "languages": {"yo": {"backend": "ctranslate2", "trained": False}},
    }))
    export_ct2.register(str(registry), "yo", "/models/ct2/whisper-ng-yo")
    table = json.loads(registry.read_text())
    assert table["languages"]["yo"]["trained"] is True
    assert table["languages"]["yo"]["model"] == "/models/ct2/whisper-ng-yo"
    assert not list(tmp_path.glob("*.tmp"))  # no temp-file litter


def test_export_ct2_convert_refuses_missing_checkpoint(tmp_path):
    with pytest.raises(SystemExit) as exc:
        export_ct2.convert(str(tmp_path / "nope"), str(tmp_path / "out"))
    assert exc.value.code == 2


def test_eval_wer_identical_is_zero(tmp_path):
    import eval_wer

    rows = [{"audio_path": "a.wav", "text": "Ẹ n lẹ"}, {"audio_path": "b.wav", "text": "Sannu"}]
    ref = tmp_path / "ref.jsonl"
    hyp = tmp_path / "hyp.jsonl"
    ref.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
    hyp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
    report = eval_wer.score(eval_wer.load_jsonl(str(ref)), eval_wer.load_jsonl(str(hyp)))
    assert report["wer"] == 0
    assert report["utterances"] == 2


def test_eval_wer_detects_error(tmp_path):
    import eval_wer

    ref = tmp_path / "ref.jsonl"
    hyp = tmp_path / "hyp.jsonl"
    ref.write_text(json.dumps({"audio_path": "a", "text": "mo fẹ́ ra á"}))
    hyp.write_text(json.dumps({"audio_path": "a", "text": "mo fẹ́"}))
    report = eval_wer.score(eval_wer.load_jsonl(str(ref)), eval_wer.load_jsonl(str(hyp)))
    assert report["wer"] > 0
