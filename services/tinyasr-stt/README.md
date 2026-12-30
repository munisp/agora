# tinyasr-stt (SPEC-W120)

HTTP sidecar that serves **tinyasr** (Apache-2.0, vendored at pinned rev
`c2e03f26…`, see `vendor/tinyasr/VENDORED.md`) to the OpenDesk voice stack.
It is the edge/cheap tier of the platform's STT: ~30–38 MiB INT4 models,
zero cloud cost, on-device-class CPU decode, 75 languages across group
files. Nigerian languages (`ha`, `yo`, `ig`, `pcm`) are deliberately NOT
routed here — they are served by the fine-tuned whisper tier (see
`ml/asr-ng/` and `infra/voice/stt-registry.json`); this service 422s them
honestly via `unsupported_language`.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /healthz` | dependency-aware: registry presence, groups total/deployed |
| `GET /v1/languages` | registry view with per-language `deployed` flags |
| `POST /v1/detect` | `{audio_b64, format, sample_rate, channels}` → `{language, probability}` (tinylid, candidates restricted to deployed groups) |
| `POST /v1/transcribe` | `+ language?, context?{title,description,caption}` → `{text, language, words[]}` |

**Audio contract:** base64 s16le PCM mono/stereo 8–48 kHz, or RIFF/WAVE
16-bit PCM; resampled to 16 kHz mono f32. Over `TINYASR_MAX_MINUTES`
(default 30) → 413. Junk → 400.

**Errors (fail-closed):** 400 `bad_audio` · 413 too long · 422
`unsupported_language` (with `supported` list) / `no_speech` · 503
`model_unavailable` / `registry_unavailable`. No silent fallbacks, no
empty-200 fakes.

**Context biasing:** `context.{title,description,caption}` maps to
tinyasr's context-biasing sources — the voice-agent forwards
tenant/offering/contact names so Nigerian names and places decode with
the right spellings.

## Config (env)

`PORT` (7014) · `TINYASR_MODELS_DIR` (`/models`) ·
`TINYASR_REGISTRY_PATH` (`/models/registry.json`) ·
`TINYASR_MAX_MINUTES` (30) · `TINYASR_THREADS` (0 = library default)

## Models

Fetched at deploy time, never committed:

```bash
services/tinyasr-stt/scripts/fetch-models.sh /models            # all groups
services/tinyasr-stt/scripts/fetch-models.sh /models en-es-it-pt # minimal set
```

Every artifact is sha256-verified against the HuggingFace API's LFS oid
before decompression; `SHA256SUMS` is written for audit. Attribution:
`NOTICE` (Apache-2.0 tinyasr + models, MIT Silero VAD, CC BY 3.0 YODAS
training data).

## Tests

```bash
cargo test --locked                                    # unit + API (fake backend seam)
TINYASR_TEST_MODEL_DIR=/models cargo test --locked --test real_model  # real weights
```

The production path always wires `TinyasrBackend`; scripted fakes exist
only under `cfg(test)` behind the `AsrBackend` trait (SPEC §2.3).
