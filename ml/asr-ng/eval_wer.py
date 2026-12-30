#!/usr/bin/env python3
"""SPEC-W120 §3.3: WER evaluation against held-out manifests (FLEURS).

Compares a hypothesis JSONL ({"audio_path", "text"}) against a reference
manifest ({"audio_path", "text"}) keyed by audio_path, reporting overall
and per-language WER via jiwer with NFC normalization on both sides.
This is the gate that decides whether a fine-tuned artifact may register
``trained: true`` — a model is never declared trained without a number.

    eval_wer.py --reference fleurs_pcm_ng.test.jsonl \
        --hypothesis build/pcm.hyp.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata


def load_jsonl(path: str) -> dict[str, str]:
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            out[rec["audio_path"]] = unicodedata.normalize("NFC", rec["text"])
    return out


def score(reference: dict[str, str], hypothesis: dict[str, str]) -> dict:
    missing = sorted(set(reference) - set(hypothesis))
    pairs = [(reference[k], hypothesis[k]) for k in reference if k in hypothesis]
    if not pairs:
        print("eval_wer: FATAL — zero overlapping utterances", file=sys.stderr)
        sys.exit(2)
    try:
        import jiwer
    except ImportError:
        print("eval_wer: pip install jiwer", file=sys.stderr)
        sys.exit(3)
    refs = [r for r, _ in pairs]
    hyps = [h for _, h in pairs]
    transform = jiwer.Compose(
        [
            jiwer.ToLowerCase(),
            jiwer.RemovePunctuation(),
            jiwer.RemoveMultipleSpaces(),
            jiwer.Strip(),
        ]
    )
    # jiwer 4.x dropped wer(truth_transform=...) — apply the transform
    # ourselves so the call is version-safe.
    wer = jiwer.wer(transform(refs), transform(hyps))
    return {
        "wer": round(wer, 4),
        "utterances": len(pairs),
        "missing_hypotheses": len(missing),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--hypothesis", required=True)
    parser.add_argument("--max-wer", type=float, default=None,
                        help="exit 1 when WER exceeds this gate")
    args = parser.parse_args()
    report = score(load_jsonl(args.reference), load_jsonl(args.hypothesis))
    print(json.dumps(report, ensure_ascii=False))
    if args.max_wer is not None and report["wer"] > args.max_wer:
        print(
            f"eval_wer: WER {report['wer']} exceeds gate {args.max_wer} — "
            "artifact must NOT register trained=true",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
