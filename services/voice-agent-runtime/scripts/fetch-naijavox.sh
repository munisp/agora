#!/bin/sh
# SPEC-W121 §2.3: fetch the NaijaVox-2.0 CT2 int8 model (amn-raw conversion
# of Axiveri/NaijaVox-2.0, Apache-2.0) into a local directory, verifying
# model.bin against the HuggingFace LFS sha256 BEFORE accepting it.
#
# Usage: fetch-naijavox.sh [target_dir]   (default: /models/naijavox)
# Idempotent: refuses to overwrite a directory that already verifies.
set -eu

REPO="amn-raw/naijavox-2.0-int8-ct2"
BASE="https://huggingface.co/${REPO}/resolve/main"
MODEL_SHA256="016dd04c81dfa811fc78cce950eec2d4c5e4c3fe6e97397621665cf4e1ffb0ce"
TARGET="${1:-/models/naijavox}"

mkdir -p "$TARGET"

verify() {
    [ -f "$TARGET/model.bin" ] || return 1
    [ -f "$TARGET/config.json" ] || return 1
    [ -f "$TARGET/vocabulary.json" ] || return 1
    [ -f "$TARGET/tokenizer.json" ] || return 1
    grep -q '<|ig|>' "$TARGET/tokenizer.json" || return 1
    grep -q '<|pcm|>' "$TARGET/tokenizer.json" || return 1
    actual=$(sha256sum "$TARGET/model.bin" | awk '{print $1}')
    [ "$actual" = "$MODEL_SHA256" ]
}

if verify; then
    echo "naijavox model already present and verified in $TARGET — nothing to do"
    exit 0
fi

echo "downloading NaijaVox-2.0 CT2 int8 from $REPO -> $TARGET"
curl -fL --retry 3 -o "$TARGET/model.bin.tmp" "$BASE/model.bin"
curl -fL --retry 3 -o "$TARGET/config.json" "$BASE/config.json"
curl -fL --retry 3 -o "$TARGET/vocabulary.json" "$BASE/vocabulary.json"
# The CT2 conversion ships no tokenizer.json; faster-whisper would fall back
# to the STOCK whisper tokenizer and the custom <|ig|>/<|pcm|> codes could
# never resolve. Pull NaijaVox's extended tokenizer + feature config from the
# source model and verify the tokens exist (fail-closed).
SRC="https://huggingface.co/Axiveri/NaijaVox-2.0/resolve/main"
curl -fL --retry 3 -o "$TARGET/tokenizer.json" "$SRC/tokenizer.json"
curl -fL --retry 3 -o "$TARGET/preprocessor_config.json" "$SRC/preprocessor_config.json"
grep -q '<|ig|>' "$TARGET/tokenizer.json" || { echo "FATAL: tokenizer.json lacks <|ig|>" >&2; exit 1; }
grep -q '<|pcm|>' "$TARGET/tokenizer.json" || { echo "FATAL: tokenizer.json lacks <|pcm|>" >&2; exit 1; }

actual=$(sha256sum "$TARGET/model.bin.tmp" | awk '{print $1}')
if [ "$actual" != "$MODEL_SHA256" ]; then
    echo "FATAL: model.bin sha256 mismatch (got $actual, want $MODEL_SHA256)" >&2
    rm -f "$TARGET/model.bin.tmp"
    exit 1
fi
mv "$TARGET/model.bin.tmp" "$TARGET/model.bin"

{
    echo "$MODEL_SHA256  model.bin"
    sha256sum "$TARGET/config.json" | awk '{print $1"  config.json"}'
    sha256sum "$TARGET/vocabulary.json" | awk '{print $1"  vocabulary.json"}'
    sha256sum "$TARGET/tokenizer.json" | awk '{print $1"  tokenizer.json"}'
    sha256sum "$TARGET/preprocessor_config.json" | awk '{print $1"  preprocessor_config.json"}'
} > "$TARGET/SHA256SUMS"

echo "verified: model.bin sha256=$MODEL_SHA256"
echo "NaijaVox-2.0 (Apache-2.0, (c) 2026 Emmanuel Ariyo / Axiveri) ready in $TARGET"
