#!/usr/bin/env python3
"""SPEC-W120 §3.3: whisper fine-tune for one Nigerian language.

REAL training entry point — deliberately NOT executed in CI (no GPU, no
data volume here; SPEC §2.2). It fine-tunes a whisper checkpoint
(default openai/whisper-small: its tokenizer already covers the Latin
script + diacritics of ha/yo/ig/pcm) on the JSONL produced by prepare.py,
then hands the checkpoint to export_ct2.py for CTranslate2 conversion.

Requirements (documented, not vendored): torch, transformers, datasets,
accelerate, soundfile; one GPU with >= 16 GB VRAM for whisper-small.

    train.py --language yo \
        --train build/yo.train.jsonl --dev build/yo.dev.jsonl \
        --base openai/whisper-small --out runs/yo

Honesty notes:
- pcm is NOT one of whisper's 99 tokenized languages. The tokenizer is
  not extended here; Pidgin fine-tunes onto the English token embedding
  space (documented limitation — adequacy comes from the corpus, and
  eval_wer.py against the nigerian-pidgin-1.0 test set is the gate that
  decides whether the artifact may register trained=true; W121 corrects
  the earlier "FLEURS pcm_ng" reference — FLEURS carries no pcm config).
  SPEC-W121: the deployed Nigerian baseline is NaijaVox-2.0, which DOES
  extend the tokenizer with <|pcm|>/<|ig|>; own retrains may adopt that
  tokenizer to keep the custom tokens.
- This script refuses to run when torch/transformers are missing instead
  of pretending to train.
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def require_training_stack() -> None:
    missing = []
    for module in ("torch", "transformers", "datasets", "soundfile"):
        try:
            __import__(module)
        except ImportError:
            missing.append(module)
    if missing:
        print(
            "train: training stack not installed "
            f"({', '.join(missing)}). This wave ships the pipeline, not "
            "the GPU run — install requirements-train.txt on the training "
            "host and re-run.",
            file=sys.stderr,
        )
        sys.exit(3)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", required=True, choices=["ha", "yo", "ig", "pcm"])
    parser.add_argument("--train", required=True)
    parser.add_argument("--dev", required=True)
    parser.add_argument("--base", default="openai/whisper-small")
    parser.add_argument("--out", required=True)
    parser.add_argument("--epochs", type=float, default=3.0)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--lr", type=float, default=1e-5)
    return parser


def count_jsonl(path: str) -> int:
    with open(path, encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


def main() -> None:
    args = build_arg_parser().parse_args()
    require_training_stack()

    # Imports deferred past the guard so `train.py --help` and CI
    # collection work without the GPU stack.
    import datasets as hf_datasets
    import soundfile
    import torch
    from transformers import (
        Seq2SeqTrainer,
        Seq2SeqTrainingArguments,
        WhisperForConditionalGeneration,
        WhisperProcessor,
    )

    n_train, n_dev = count_jsonl(args.train), count_jsonl(args.dev)
    if n_train == 0:
        print("train: empty train manifest — run prepare.py first", file=sys.stderr)
        sys.exit(2)
    print(f"train: {n_train} train / {n_dev} dev utterances for {args.language}")

    processor = WhisperProcessor.from_pretrained(args.base)
    model = WhisperForConditionalGeneration.from_pretrained(args.base)
    # pcm has no whisper language token: decode through the English space
    # (module docstring honesty note); ha/yo exist, ig does not either.
    forced_lang = args.language if args.language in ("ha", "yo") else "en"
    model.config.forced_decoder_ids = processor.get_decoder_prompt_ids(
        language=forced_lang, task="transcribe"
    )
    model.config.suppress_tokens = []

    def load_jsonl(path: str) -> hf_datasets.Dataset:
        rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
        return hf_datasets.Dataset.from_list(rows)

    def to_features(batch):
        audio, _ = soundfile.read(batch["audio_path"])
        inputs = processor(
            audio, sampling_rate=16_000, return_tensors="pt"
        )
        batch["input_features"] = inputs.input_features[0].numpy()
        batch["labels"] = processor.tokenizer(batch["text"]).input_ids
        return batch

    train_ds = load_jsonl(args.train).map(to_features)
    dev_ds = load_jsonl(args.dev).map(to_features)

    def collate(features):
        import numpy as np

        input_features = torch.tensor(
            np.array([f["input_features"] for f in features]), dtype=torch.float32
        )
        labels = [torch.tensor(f["labels"], dtype=torch.long) for f in features]
        labels = torch.nn.utils.rnn.pad_sequence(
            labels, batch_first=True, padding_value=-100
        )
        return {"input_features": input_features, "labels": labels}

    training_args = Seq2SeqTrainingArguments(
        output_dir=args.out,
        per_device_train_batch_size=args.batch_size,
        learning_rate=args.lr,
        num_train_epochs=args.epochs,
        evaluation_strategy="epoch",
        save_strategy="epoch",
        load_best_model_at_end=True,
        fp16=torch.cuda.is_available(),
        report_to=[],
    )
    trainer = Seq2SeqTrainer(
        model=model,
        args=training_args,
        train_dataset=train_ds,
        eval_dataset=dev_ds,
        data_collator=collate,
    )
    trainer.train()
    final = os.path.join(args.out, "final")
    trainer.save_model(final)
    processor.save_pretrained(final)
    print(f"train: checkpoint at {final} — next: export_ct2.py")


if __name__ == "__main__":
    main()
