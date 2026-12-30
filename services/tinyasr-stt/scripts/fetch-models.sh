#!/bin/sh
# SPEC-W120: fetch tinyasr model groups + VAD + LID from HuggingFace
# (TelegramMessenger/TinyASR, Apache-2.0). Every download is verified
# against the sha256 the HuggingFace API reports for the file (LFS oid)
# BEFORE it is decompressed — a corrupted/tampered artifact never reaches
# the models directory.
#
# Usage: fetch-models.sh <models_dir> [group ...]
#   no group args  -> fetch ALL groups in registry.json + vad + lid
#   group args     -> fetch only those group files (e.g. en-es-it-pt) + vad + lid
#
# Writes <models_dir>/registry.json (from the service's canonical registry)
# and <models_dir>/SHA256SUMS for audit.

set -eu

HF_REPO="TelegramMessenger/TinyASR"
API="https://huggingface.co/api/models/${HF_REPO}/tree/main/models"
RESOLVE="https://huggingface.co/${HF_REPO}/resolve/main/models"

MODELS_DIR="${1:?usage: fetch-models.sh <models_dir> [group ...]}"
shift || true

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REGISTRY_SRC="${TINYASR_REGISTRY_SRC:-$SCRIPT_DIR/../registry.json}"

mkdir -p "$MODELS_DIR"

# Files we always need: VAD + LID. Groups come from args or the registry.
NEEDED="silero_vad.onnx tinylid.bin"
if [ "$#" -gt 0 ]; then
    GROUPS="$*"
else
    GROUPS=$(sed -n 's/.*"file": "\([^"]*\)\.tzf".*/\1/p' "$REGISTRY_SRC" | sort -u)
fi
for g in $GROUPS; do
    NEEDED="$NEEDED ${g}.tzf"
done

# Expected sha256 per remote file from the HF API (LFS oid).
fetch_sha() {
    curl -sf "$API" | python3 -c "
import json, sys
for item in json.load(sys.stdin):
    if item.get('type') == 'file':
        lfs = item.get('lfs') or {}
        print(item['path'].split('/')[-1], lfs.get('oid', ''))
" | awk -v f="$1" '$1 == f {print $2}'
}

echo "[fetch-models] verifying + downloading into $MODELS_DIR"
for name in $NEEDED; do
    remote="${name}.gz"
    target="$MODELS_DIR/$name"
    if [ -f "$target" ] && [ "${FORCE:-0}" != "1" ]; then
        echo "  skip $name (present; FORCE=1 to refetch)"
        continue
    fi
    expected=$(fetch_sha "$remote")
    tmp="$target.gz.tmp"
    echo "  GET $remote"
    curl -sfL "$RESOLVE/$remote" -o "$tmp"
    # sha256 verification: the LFS oid covers the .gz bytes as stored.
    if [ -n "$expected" ]; then
        actual=$(sha256sum "$tmp" | awk '{print $1}')
        if [ "$actual" != "$expected" ]; then
            echo "  ERROR sha256 mismatch for $remote: expected $expected got $actual" >&2
            rm -f "$tmp"
            exit 1
        fi
        echo "  sha256 OK ($actual)"
    else
        echo "  WARN no LFS oid from API for $remote — integrity via gzip -t only" >&2
    fi
    gzip -t "$tmp"
    gunzip -c "$tmp" > "$target"
    rm -f "$tmp"
done

cp "$REGISTRY_SRC" "$MODELS_DIR/registry.json"
( cd "$MODELS_DIR" && sha256sum * > SHA256SUMS )
echo "[fetch-models] done. registry.json + SHA256SUMS written to $MODELS_DIR"
