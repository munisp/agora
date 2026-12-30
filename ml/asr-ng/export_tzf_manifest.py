#!/usr/bin/env python3
"""SPEC-W120 §3.3: emit the cut-manifest layout tinyasr's train pipeline
expects (serving path (b): native .tzf Nigerian models).

The tinyasr HuggingFace repo publishes its full training stack
(train/prepare_cuts.py, train/finetune.sh, train/qat_and_export.sh,
zipformer-TDT recipes). That pipeline consumes k2/icefall-style "cuts":
JSONL records of {id, wav, text, language, duration}. This script
converts our prepare.py output into that layout, so a future GPU project
can run tinyasr's own trainer on Nigerian data without re-munging.

    export_tzf_manifest.py --in build/yo.train.jsonl --out build/yo.cuts.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def to_cut(rec: dict, index: int) -> dict:
    return {
        "id": f"cut-{index:08d}",
        "wav": rec["audio_path"],
        "text": rec["text"],
        "language": rec["language"],
        "duration": rec.get("seconds"),
        "supervisions": [
            {
                "text": rec["text"],
                "language": rec["language"],
                "start": 0.0,
                "duration": rec.get("seconds"),
            }
        ],
    }


def convert(manifest_in: str, manifest_out: str) -> int:
    count = 0
    with open(manifest_in, encoding="utf-8") as fin, open(
        manifest_out, "w", encoding="utf-8"
    ) as fout:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            for key in ("audio_path", "text", "language"):
                if key not in rec:
                    print(
                        f"export_tzf_manifest: record {count} missing {key}",
                        file=sys.stderr,
                    )
                    sys.exit(2)
            if rec.get("seconds") is None:
                print(
                    f"export_tzf_manifest: record {count} lacks probed "
                    "duration — re-run prepare.py (it probes every wav)",
                    file=sys.stderr,
                )
                sys.exit(2)
            fout.write(json.dumps(to_cut(rec, count), ensure_ascii=False) + "\n")
            count += 1
    if count == 0:
        print("export_tzf_manifest: empty input", file=sys.stderr)
        sys.exit(2)
    print(f"export_tzf_manifest: {count} cuts → {manifest_out}")
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--in", dest="manifest_in", required=True)
    parser.add_argument("--out", dest="manifest_out", required=True)
    args = parser.parse_args()
    convert(args.manifest_in, args.manifest_out)


if __name__ == "__main__":
    main()
