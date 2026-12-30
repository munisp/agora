#!/usr/bin/env python3
"""SPEC-W120 §3.3: CTranslate2 export + routing-registry writer.

Two honest stages:

1. Convert a fine-tuned whisper checkpoint to a CTranslate2 model
   (shells out to `ct2-transformers-converter`; refuses with a clear
   message when the converter or checkpoint is absent — never a fake
   artifact).
2. Register the artifact: atomically update the STT routing registry
   (default infra/voice/stt-registry.json) marking the language
   ``trained: true`` with the model id — the flip RouterSTT reads
   (SPEC-W120 §3.2). A registry entry is only written for an artifact
   that actually exists on disk.

    export_ct2.py --language yo --checkpoint runs/yo/final \
        --ct2-out /models/ct2/whisper-ng-yo \
        --registry infra/voice/stt-registry.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

VALID_LANGUAGES = ("ha", "yo", "ig", "pcm")


def convert(checkpoint: str, ct2_out: str) -> None:
    if not os.path.isdir(checkpoint):
        print(f"export: checkpoint {checkpoint} not found", file=sys.stderr)
        sys.exit(2)
    converter = shutil.which("ct2-transformers-converter")
    if converter is None:
        print(
            "export: ct2-transformers-converter not installed "
            "(pip install ctranslate2) — run on the conversion host",
            file=sys.stderr,
        )
        sys.exit(3)
    os.makedirs(ct2_out, exist_ok=True)
    subprocess.run(
        [
            converter,
            "--model",
            checkpoint,
            "--output_dir",
            ct2_out,
            "--quantization",
            "int8",
        ],
        check=True,
    )
    model_bin = os.path.join(ct2_out, "model.bin")
    if not os.path.isfile(model_bin):
        print(
            f"export: converter produced no {model_bin} — refusing to "
            "register a phantom artifact",
            file=sys.stderr,
        )
        sys.exit(4)
    print(f"export: CTranslate2 model at {ct2_out}")


def register(registry_path: str, language: str, model_id: str) -> dict:
    """Atomically flip `trained: true` for `language` in the registry."""
    with open(registry_path, encoding="utf-8") as fh:
        registry = json.load(fh)
    languages = registry.setdefault("languages", {})
    entry = languages.setdefault(language, {"backend": "ctranslate2"})
    entry["backend"] = "ctranslate2"
    entry["trained"] = True
    entry["model"] = model_id
    fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(registry_path) or ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(registry, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, registry_path)
    except BaseException:
        os.unlink(tmp)
        raise
    print(f"export: registry {registry_path} — {language} trained=true ({model_id})")
    return registry


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", required=True, choices=VALID_LANGUAGES)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--ct2-out", required=True)
    parser.add_argument("--registry", required=True)
    args = parser.parse_args()
    convert(args.checkpoint, args.ct2_out)
    register(args.registry, args.language, args.ct2_out)


if __name__ == "__main__":
    main()
