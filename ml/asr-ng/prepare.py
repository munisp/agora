#!/usr/bin/env python3
"""SPEC-W120 §3.3: merge + normalize ASR manifests into train/dev JSONL.

Input: one or more source manifests (JSONL lines of
``{"audio_path", "text", "language", "source"}``), as exported by the
voice-corpus service (SPEC-W103) or converted from public corpora
(datasets.yaml). What this script does HONESTLY:

- NFC-normalizes transcripts (tone diacritics must survive; Yoruba/Igbo
  are tonal — stripping them silently would corrupt the training signal).
- Probes every referenced wav from disk (16 kHz, mono, duration bounds) —
  never trusts manifest claims (same posture as voice-corpus ingest).
- Audits diacritic coverage for tonal languages and reports it — a low
  percentage is a data-readiness warning, surfaced not hidden.
- Deterministic dev split (stable hash of audio_path) so runs reproduce.

It does NOT fabricate audio, does NOT train, and refuses (non-zero exit)
when zero usable utterances remain.

Usage:
    prepare.py --language yo --out build/yo manifest1.jsonl [manifest2.jsonl ...]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import unicodedata
import wave
from dataclasses import dataclass, field

REQUIRED_RATE = 16_000
MIN_SECONDS = 0.5
MAX_SECONDS = 30.0
DEV_FRACTION = 0.05

#: Tonal languages and the diacritic marks whose coverage we audit.
#: Combining acute/grave/macron (tone) — dot-below vowels (Igbo ị ọ ụ,
#: Yoruba ẹ ọ ṣ) are vowel-quality letters, correctly NOT tone marks
#: (mirrors the voice-corpus QA, SPEC-W103).
TONAL_LANGUAGES = frozenset({"yo", "ig", "ha"})
TONE_MARKS = ("́", "̀", "̄", "̂", "̌")


@dataclass
class Stats:
    total: int = 0
    kept: int = 0
    dev: int = 0
    dropped: dict = field(default_factory=dict)
    tone_marked: int = 0

    def drop(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1


def probe_wav(path: str) -> tuple[int, int, float]:
    """(rate, channels, seconds) read from the file itself."""
    with wave.open(path, "rb") as w:
        rate = w.getframerate()
        ch = w.getnchannels()
        seconds = w.getnframes() / float(rate)
    return rate, ch, seconds


def has_tone_mark(text: str) -> bool:
    return any(mark in text for mark in TONE_MARKS)


def is_dev(audio_path: str) -> bool:
    digest = hashlib.sha256(audio_path.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") / 2**32 < DEV_FRACTION


def normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip()


def prepare(
    manifests: list[str],
    language: str,
    out_prefix: str,
    probe=probe_wav,
) -> Stats:
    stats = Stats()
    train_path = f"{out_prefix}.train.jsonl"
    dev_path = f"{out_prefix}.dev.jsonl"
    with open(train_path, "w", encoding="utf-8") as train_f, open(
        dev_path, "w", encoding="utf-8"
    ) as dev_f:
        for manifest in manifests:
            with open(manifest, encoding="utf-8") as fh:
                for line_no, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    stats.total += 1
                    try:
                        rec = json.loads(line)
                        audio_path = rec["audio_path"]
                        text = normalize_text(rec["text"])
                        lang = rec["language"]
                    except (KeyError, json.JSONDecodeError) as exc:
                        stats.drop(f"bad_record:{manifest}:{line_no}:{exc}")
                        continue
                    if lang != language:
                        stats.drop("wrong_language")
                        continue
                    if not text:
                        stats.drop("empty_text")
                        continue
                    try:
                        rate, ch, seconds = probe(audio_path)
                    except Exception as exc:  # noqa: BLE001
                        stats.drop(f"unreadable_audio:{type(exc).__name__}")
                        continue
                    if rate != REQUIRED_RATE:
                        stats.drop("bad_rate")
                        continue
                    if ch != 1:
                        stats.drop("not_mono")
                        continue
                    if not (MIN_SECONDS <= seconds <= MAX_SECONDS):
                        stats.drop("bad_duration")
                        continue
                    if language in TONAL_LANGUAGES and has_tone_mark(text):
                        stats.tone_marked += 1
                    stats.kept += 1
                    out = {
                        "audio_path": audio_path,
                        "text": text,
                        "language": language,
                        "source": rec.get("source", "unknown"),
                        "seconds": round(seconds, 3),
                    }
                    if is_dev(audio_path):
                        stats.dev += 1
                        dev_f.write(json.dumps(out, ensure_ascii=False) + "\n")
                    else:
                        train_f.write(json.dumps(out, ensure_ascii=False) + "\n")
    if stats.kept == 0:
        print(
            "prepare: FATAL — zero usable utterances; refusing to write "
            "an empty corpus",
            file=sys.stderr,
        )
        sys.exit(2)
    coverage = (
        f"{stats.tone_marked}/{stats.kept} "
        f"({100.0 * stats.tone_marked / stats.kept:.1f}%)"
        if stats.kept
        else "n/a"
    )
    print(
        json.dumps(
            {
                "language": language,
                "total": stats.total,
                "kept": stats.kept,
                "dev": stats.dev,
                "train": stats.kept - stats.dev,
                "dropped": stats.dropped,
                "tone_mark_coverage": coverage
                if language in TONAL_LANGUAGES
                else "n/a (non-tonal)",
            },
            ensure_ascii=False,
        )
    )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", required=True)
    parser.add_argument("--out", required=True, help="output prefix")
    parser.add_argument("manifests", nargs="+")
    args = parser.parse_args()
    prepare(args.manifests, args.language, args.out)


if __name__ == "__main__":
    main()
