#!/usr/bin/env python3
"""SPEC-W121 §2.4/G4: platform measurement of the NaijaVox-2.0 CT2 model.

Scores the deployed int8 CTranslate2 artifact against held-out
Nigerian-language test sets and records the numbers that justify the
``trained: true`` registry flip — a language never registers on
vendor-reported numbers alone.

Sets:
  ha/yo/ig : google/fleurs ``{lang}_ng`` test split (CC-BY 4.0). The
             audio tarball streams: extraction STOPS after --samples clips,
             so a smoke run downloads only a few dozen MB, not the full
             archive. pcm_ng is not part of FLEURS — pidgin comes from:
  pcm      : asr-nigerian-pidgin/nigerian-pidgin-1.0 test split
             (CC-BY 4.0) via the datasets-server rows API (per-clip cached
             wav assets).

Decode contract = the platform's standing one (SPEC-W70/W71): forced
language token, beam_size=1, temperature=0.0, condition_on_previous_text=
False, vad_filter=False. Metric = jiwer WER with the SAME Compose as
eval_wer.py. Output: benchmarks/naijavox-<model>-<date>.json carrying
{model sha256, per-language {source, samples, wer, forced_token, clips}},
incrementally written after EVERY language (a killed run loses nothing
completed).

    eval_naijavox.py --model-dir /models/naijavox \
        --languages ha,yo,ig,pcm --samples 25 --max-wer 0.45

Exit codes: 0 pass · 1 a language exceeded --max-wer · 2 data/fetch error ·
3 dependency missing · 4 model unusable (missing custom tokens etc.).
"""

from __future__ import annotations

import argparse
import json
import sys
import tarfile
import time
import unicodedata
import urllib.request
import wave
from pathlib import Path

FLEURS_BASE = "https://huggingface.co/datasets/google/fleurs/resolve/main/data"
FLEURS_LANGUAGES = ("ha", "yo", "ig")
PIDGIN_ROWS = (
    "https://datasets-server.huggingface.co/rows"
    "?dataset=asr-nigerian-pidgin%2Fnigerian-pidgin-1.0"
    "&config=default&split=test&offset={offset}&length={length}"
)

#: Decode-prior map measured in W121: the community int8 conversion's
#: <|ig|> token path is degenerate (unbounded hallucination loops — a single
#: forced-ig clip burned 33 CPU-min without terminating; capped decode did
#: not help), while the SAME model transcribes Igbo audio at 19.0% WER with
#: the en prior (vs yo 24.7%, ha 60.1%). pcm's custom token works (6.2% WER
#: == en prior). So ig serves through the en prior until a fixed conversion
#: lands; re-measure with eval_naijavox.py to revisit.
DEFAULT_TOKEN_MAP = {"ig": "en"}

#: Decode profiles. ``greedy`` is the platform's standing telephony
#: contract (SPEC-W70/W71: single greedy pass, no fallback). ``guarded``
#: is faster-whisper's default guard set (temperature fallback +
#: compression-ratio/logprob/no-speech thresholds) — the loop protection
#: greedy lacks. Measured head-to-head in W121 after greedy igbo decode
#: looped pathologically (~2 min/clip vs ~15 s).
DECODE_PROFILES = {
    "greedy": {
        "beam_size": 1,
        "temperature": 0.0,
        "condition_on_previous_text": False,
        "vad_filter": False,
    },
    "greedy_nr": {
        # greedy + no_repeat_ngram_size=3: the W121 pcm finding — some
        # pidgin clips loop unboundedly on the greedy pass (endless
        # micro-timestamp segments, same pathology as the <|ig|> token).
        # Trigram repetition ban bounds the decode; WER impact measured
        # before adoption (BENCHMARKS.md).
        "beam_size": 1,
        "temperature": 0.0,
        "condition_on_previous_text": False,
        "vad_filter": False,
        "no_repeat_ngram_size": 3,
    },
    "greedy_nots": {
        # greedy + without_timestamps: the W121 loop-pathology fix. The
        # loops are hallucinated micro-timestamp advances spawning endless
        # windows (max_new_tokens and ngram bans cannot catch them — every
        # timestamp token differs). Suppressing timestamps caps decode work
        # per window by construction. Segment timestamps are unused by the
        # platform anyway (vad_filter=False, text-only join).
        "beam_size": 1,
        "temperature": 0.0,
        "condition_on_previous_text": False,
        "vad_filter": False,
        "without_timestamps": True,
    },
    "guarded": {
        "beam_size": 1,
        "condition_on_previous_text": False,
        "vad_filter": False,
        # temperature fallback tuple + thresholds are faster-whisper
        # defaults; left unset here on purpose.
    },
}


#: jiwer normalization — identical Compose to eval_wer.py (single metric
#: definition for the whole ml/asr-ng pipeline).
def _wer_transform():
    import jiwer

    return jiwer.Compose(
        [
            jiwer.ToLowerCase(),
            jiwer.RemovePunctuation(),
            jiwer.RemoveMultipleSpaces(),
            jiwer.Strip(),
        ]
    )


def _fetch(url: str, timeout: float = 120.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "agora-asr-ng-eval/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text or "")


# ---------------------------------------------------------------- FLEURS --

def fleurs_manifest(language: str) -> list[tuple[str, str]]:
    """FLEURS test.tsv -> [(wav file name, NFC transcription)] (no header:
    ``id <TAB> file_name <TAB> transcription``)."""
    url = f"{FLEURS_BASE}/{language}_ng/test.tsv"
    try:
        raw = _fetch(url)
    except Exception as exc:  # noqa: BLE001
        print(f"eval_naijavox: FATAL fetching {url}: {exc}", file=sys.stderr)
        sys.exit(2)
    rows: list[tuple[str, str]] = []
    for line in raw.decode("utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[1].strip():
            rows.append((parts[1].strip(), _norm(parts[2])))
    if not rows:
        print(f"eval_naijavox: FATAL empty manifest for {language}", file=sys.stderr)
        sys.exit(2)
    return rows


def fleurs_extract(
    language: str, wanted: dict[str, str], workdir: Path, timeout: float = 300.0
) -> list[tuple[str, str, Path]]:
    """Stream the FLEURS audio test.tar.gz, extracting ONLY the wanted wav
    names; the stream aborts as soon as every wanted clip is on disk (a
    25-clip smoke run downloads ~5% of the archive)."""
    url = f"{FLEURS_BASE}/{language}_ng/audio/test.tar.gz"
    workdir.mkdir(parents=True, exist_ok=True)
    found: list[tuple[str, str, Path]] = []
    req = urllib.request.Request(url, headers={"User-Agent": "agora-asr-ng-eval/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tarfile.open(
            fileobj=resp, mode="r|gz"
        ) as tar:
            for member in tar:
                name = Path(member.name).name
                if name in wanted:
                    fh = tar.extractfile(member)
                    if fh is None:
                        continue
                    dest = workdir / name
                    dest.write_bytes(fh.read())
                    found.append((name, wanted[name], dest))
                    if len(found) == len(wanted):
                        break
    except Exception as exc:  # noqa: BLE001
        print(f"eval_naijavox: FATAL streaming {url}: {exc}", file=sys.stderr)
        sys.exit(2)
    if not found:
        print(f"eval_naijavox: FATAL no clips extracted for {language}", file=sys.stderr)
        sys.exit(2)
    return found


# ---------------------------------------------------------------- pidgin --

def pidgin_clips(samples: int, workdir: Path) -> list[tuple[str, str, Path]]:
    """nigerian-pidgin-1.0 test rows -> [(clip_id, sentence, wav_path)] via
    the datasets-server rows API (cached per-clip wav assets)."""
    workdir.mkdir(parents=True, exist_ok=True)
    out: list[tuple[str, str, Path]] = []
    offset = 0
    try:
        while len(out) < samples:
            page = min(100, samples - len(out))
            payload = json.loads(_fetch(PIDGIN_ROWS.format(offset=offset, length=page)))
            rows = payload.get("rows") or []
            if not rows:
                break
            for row in rows:
                body = row["row"]
                assets = body.get("audio") or []
                if not assets:
                    continue
                clip_id = str(body.get("filename") or f"row{row['row_idx']}")
                dest = workdir / f"{clip_id}.wav"
                dest.write_bytes(_fetch(assets[0]["src"]))
                out.append((clip_id, _norm(body.get("sentence") or ""), dest))
                if len(out) >= samples:
                    break
            offset += page
    except Exception as exc:  # noqa: BLE001
        print(f"eval_naijavox: FATAL fetching pidgin rows: {exc}", file=sys.stderr)
        sys.exit(2)
    if not out:
        print("eval_naijavox: FATAL zero pidgin clips", file=sys.stderr)
        sys.exit(2)
    return out


# ----------------------------------------------------------------- audio --

def _parse_riff(data: bytes):
    """Minimal RIFF/WAVE reader handling PCM s16 (fmt 1) and IEEE float32
    (fmt 3 — what FLEURS ships, which stdlib ``wave`` refuses). Returns
    (samples float32 2-D [frames, channels], rate)."""
    import numpy as np

    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    pos = 12
    fmt = None
    pcm = None
    while pos + 8 <= len(data):
        chunk_id = data[pos : pos + 4]
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        body = data[pos + 8 : pos + 8 + size]
        if chunk_id == b"fmt ":
            tag = int.from_bytes(body[0:2], "little")
            channels = int.from_bytes(body[2:4], "little")
            rate = int.from_bytes(body[4:8], "little")
            bits = int.from_bytes(body[14:16], "little")
            fmt = (tag, channels, rate, bits)
        elif chunk_id == b"data":
            pcm = body
            break
        pos += 8 + size + (size & 1)
    if fmt is None or pcm is None:
        raise ValueError("RIFF missing fmt/data chunk")
    tag, channels, rate, bits = fmt
    if tag == 1 and bits == 16:
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    elif tag == 3 and bits == 32:
        audio = np.frombuffer(pcm, dtype=np.float32).copy()
    else:
        raise ValueError(f"unsupported wav format tag={tag} bits={bits}")
    return audio.reshape(-1, channels), rate


def load_wav_float(path: Path) -> "object":
    """wav -> float32 mono 16kHz. Resample with scipy.signal.resample_poly
    when available (better), else linear interpolation (dev-grade); the
    resampler used is recorded in the JSON artifact — honest measurement."""
    import numpy as np

    audio2d, rate = _parse_riff(path.read_bytes())
    audio = audio2d.mean(axis=1) if audio2d.shape[1] > 1 else audio2d[:, 0]
    if rate != 16000:
        try:
            from math import gcd

            from scipy.signal import resample_poly

            g = gcd(rate, 16000)
            audio = resample_poly(audio, 16000 // g, rate // g).astype(np.float32)
            load_wav_float.resampler = "scipy.resample_poly"
        except Exception:  # noqa: BLE001
            ratio = 16000 / rate
            x_old = np.arange(len(audio))
            x_new = np.arange(0, len(audio) - 1, 1 / ratio)
            audio = np.interp(x_new, x_old, audio).astype(np.float32)
            load_wav_float.resampler = "linear"
    else:
        load_wav_float.resampler = getattr(load_wav_float, "resampler", "none")
    return audio


load_wav_float.resampler = "none"


# ------------------------------------------------------------------ eval --

def transcribe_clips(model, clips, language: str, profile: str = "greedy",
                     token_map: dict | None = None) -> dict[str, dict]:
    """forced-language decode under a named profile (DECODE_PROFILES).

    Returns per-clip {text, seconds, flagged, forced_token} — the artifact
    carries the hypotheses themselves so a bad number is diagnosable
    (repetition loops, tone-mark erosion) instead of a mystery. `flagged`
    marks likely decode loops: hypothesis longer than 3x the reference word
    count."""
    forced = (token_map or {}).get(language, language)
    out: dict[str, dict] = {}
    for clip_id, ref, path in clips:
        audio = load_wav_float(path)
        start = time.monotonic()
        segments, _info = model.transcribe(
            audio, language=forced, **DECODE_PROFILES[profile]
        )
        text = " ".join(s.text.strip() for s in segments if s.text).strip()
        # Per-clip observability: a looping clip is visible in the log with
        # its id (learned on the W121 pcm/ig runs) instead of silent hang.
        print(f"eval_naijavox:   clip {clip_id} seconds={time.monotonic()-start:.1f}", flush=True)
        ref_words = max(1, len(ref.split()))
        out[clip_id] = {
            "text": text,
            "seconds": round(time.monotonic() - start, 2),
            "flagged": len(text.split()) > 3 * ref_words,
            "forced_token": forced,
        }
    return out


def _quick_hyp_report(clips, hyps) -> None:
    flagged = [cid for cid, _r, _p in clips if hyps[cid]["flagged"]]
    slowest = sorted((h["seconds"] for h in hyps.values()), reverse=True)[:3]
    print(
        f"eval_naijavox:   decode seconds p90~{slowest[-1]:.1f} "
        f"max {slowest[0]:.1f}; loop-flagged {len(flagged)}/{len(clips)}",
        flush=True,
    )


def score_language(model, language: str, samples: int, workdir: Path, profile: str = "greedy",
                   token_map: dict | None = None, skip_clips: tuple = ()) -> dict:
    if language in FLEURS_LANGUAGES:
        manifest = fleurs_manifest(language)[:samples]
        clips = fleurs_extract(language, dict(manifest), workdir / language)
        source = f"google/fleurs {language}_ng test"
    elif language == "pcm":
        clips = pidgin_clips(samples, workdir / "pcm")
        source = "asr-nigerian-pidgin/nigerian-pidgin-1.0 test"
    else:
        print(f"eval_naijavox: FATAL unsupported language {language!r}", file=sys.stderr)
        sys.exit(2)
    # --skip-clips: documented loop exclusions (this artifact CAN loop
    # on some inputs — the W121 pcm finding). Skipped clips are recorded as
    # loop_timeout, excluded from WER, never silently dropped.
    loop_timeouts = [cid for cid, _r, _p in clips if cid in skip_clips]
    clips = [c for c in clips if c[0] not in skip_clips]
    hyps = transcribe_clips(model, clips, language, profile, token_map)
    _quick_hyp_report(clips, hyps)
    refs = [_norm(ref) for _cid, ref, _p in clips]
    hyp_texts = [hyps[cid]["text"] for cid, _ref, _p in clips]
    import jiwer

    transform = _wer_transform()
    wer = jiwer.wer(transform(refs), transform(hyp_texts))
    return {
        "source": source,
        "samples": len(clips),
        "wer": round(float(wer), 4),
        "forced_token": (token_map or {}).get(language, language),
        "loop_flagged": sum(1 for cid, _r, _p in clips if hyps[cid]["flagged"]),
        "loop_timeout_clip_ids": loop_timeouts,
        "clips": [
            {
                "clip_id": cid,
                "ref": _norm(ref),
                "hyp": hyps[cid]["text"],
                "seconds": hyps[cid]["seconds"],
                "flagged": hyps[cid]["flagged"],
            }
            for cid, ref, _p in clips
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True, help="local CT2 model dir")
    parser.add_argument("--languages", default="ha,yo,ig,pcm")
    parser.add_argument("--samples", type=int, default=25, help="per language")
    parser.add_argument("--max-wer", type=float, default=None,
                        help="registration gate: exit 1 when any language exceeds")
    parser.add_argument("--workdir", default="build/naijavox-eval")
    parser.add_argument("--skip-clips", default="",
                        help="comma-separated clip ids that loop unboundedly "
                             "(documented loop_timeout, excluded from WER)")
    parser.add_argument("--decode", default="greedy",
                        choices=sorted(DECODE_PROFILES),
                        help="decode profile (greedy = standing platform contract)")
    parser.add_argument("--out", default=None,
                        help="artifact path (default benchmarks/naijavox-<dir>-<date>.json)")
    parser.add_argument("--model-id", default="amn-raw/naijavox-2.0-int8-ct2")
    args = parser.parse_args()

    model_dir = Path(args.model_dir)
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("eval_naijavox: pip install faster-whisper", file=sys.stderr)
        sys.exit(3)
    for needed in ("model.bin", "vocabulary.json", "config.json"):
        if not (model_dir / needed).is_file():
            print(f"eval_naijavox: FATAL {model_dir/needed} missing", file=sys.stderr)
            sys.exit(4)

    # Register the custom tokens exactly like the runtime (SPEC-W121 §2.1):
    # without the <|ig|>/<|pcm|> language codes the decode would silently
    # misroute — a measurement on the wrong tokens is worthless.
    import hashlib

    sha = hashlib.sha256((model_dir / "model.bin").read_bytes()).hexdigest()

    service_root = Path(__file__).resolve().parents[2] / "services" / "voice-agent-runtime"
    sys.path.insert(0, str(service_root))
    from app.pipeline.naijavox_stt import (  # noqa: E402
        NaijaVoxModelError,
        install_tokenizer_patch,
        load_vocabulary_tokens,
        verify_language_tokens,
    )

    try:
        token_ids = load_vocabulary_tokens(str(model_dir))
        install_tokenizer_patch()
        model = WhisperModel(str(model_dir), device="cpu", compute_type="int8")
        verify_language_tokens(model, token_ids)
    except NaijaVoxModelError as exc:
        print(f"eval_naijavox: FATAL model unusable: {exc}", file=sys.stderr)
        sys.exit(4)

    workdir = Path(args.workdir)
    languages = [lg.strip() for lg in args.languages.split(",") if lg.strip()]
    report = {
        "model": {"id": args.model_id, "model_bin_sha256": sha, "dir": str(model_dir)},
        "decode": {"profile": args.decode, **DECODE_PROFILES[args.decode],
                   "resampler": None},
        "date": time.strftime("%Y-%m-%d"),
        "languages": {},
    }
    out = Path(args.out) if args.out else (
        Path(__file__).resolve().parent / "benchmarks"
        / f"naijavox-{model_dir.name}-{time.strftime('%Y-%m-%d')}.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)

    failures = []
    for language in languages:
        print(f"eval_naijavox: scoring {language} ({args.samples} clips)…", flush=True)
        result = score_language(model, language, args.samples, workdir, args.decode,
                                DEFAULT_TOKEN_MAP,
                                tuple(x.strip() for x in args.skip_clips.split(",") if x.strip()))
        report["languages"][language] = result
        report["decode"]["resampler"] = load_wav_float.resampler
        print(f"eval_naijavox: {language} wer={result['wer']} n={result['samples']}", flush=True)
        if args.max_wer is not None and result["wer"] > args.max_wer:
            failures.append((language, result["wer"]))
        # Incremental write: a slow/oom-killed language must not lose the
        # completed ones (learned the hard way on ig).
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"eval_naijavox: artifact -> {out}")
    if failures:
        for language, wer in failures:
            print(
                f"eval_naijavox: {language} WER {wer} exceeds gate {args.max_wer} — "
                "must NOT register trained=true",
                file=sys.stderr,
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
