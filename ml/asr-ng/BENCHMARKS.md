# BENCHMARKS — NaijaVox-2.0 Nigerian tier (SPEC-W121)

Platform-measured WER for the deployed NaijaVox-2.0 CT2 int8 artifact. These
numbers — never vendor-reported ones — are what
`infra/voice/stt-registry.json` records. Artifact:
`benchmarks/naijavox-2.0-ct2-int8-2026-12-31.json` (per-clip refs/hyps,
seconds, loop flags, clip ids).

## Setup

- Model: `amn-raw/naijavox-2.0-int8-ct2` (community int8 CTranslate2
  conversion of `Axiveri/NaijaVox-2.0`, Apache-2.0), model.bin sha256
  `016dd04c…ff0ce` (HF LFS oid, verified by fetch + at load).
  Tokenizer: extended `tokenizer.json` from `Axiveri/NaijaVox-2.0`
  (`<|ig|>`=51866, `<|pcm|>`=51867, verified against vocabulary.json).
- Runtime: faster-whisper 1.0.3, CTranslate2 int8, CPU (2 vCPU sandbox).
- Decode (`greedy_nots` profile — the production tier decode):
  `beam_size=1, temperature=0.0, condition_on_previous_text=False,
  vad_filter=False, without_timestamps=True` + per-language decode prior
  (`DEFAULT_TOKEN_MAP`, see ig below).
- Sets: FLEURS test (CC-BY 4.0) `ha_ng`/`yo_ng`/`ig_ng`, first 25 clips by
  manifest order (clip ids in the artifact); pcm: `nigerian-pidgin-1.0`
  test (CC-BY 4.0) first 25 rows (FLEURS has NO pcm config — W121
  correction).
- Metric: jiwer WER, same Compose as `eval_wer.py` (lowercase, strip
  punctuation, collapse spaces, strip; NFC both sides).
  `wer_no_diacritics` strips combining marks + maps ẹ/ọ/ṣ/ị/ụ to base
  letters on both sides — an interpretation aid, not the gate.

## Measured results (n = 25 per language)

| Language | Decode prior | WER (raw) | WER (no diacritics) | Vendor-reported |
| --- | --- | --- | --- | --- |
| Hausa | `ha` (native) | **22.5%** | 22.5% | 25.8% |
| Yoruba | `yo` (native) | **54.7%** | **28.8%** | 22.3% |
| Igbo | `en` (prior, see below) | **35.2%** | 29.6% | 30.5% |
| Nigerian Pidgin | `pcm` (native custom token) | **16.0%** | 16.0% | 14.7% |

Reference points for the "parity" question: zero-shot whisper-large-v3 on
these languages is ~66–100%+ WER; pre-W121 the platform had NO trained
Nigerian artifact at all (pcm proxied to English with unmeasured quality).

## Measured findings that shaped the tier

1. **The conversion's `<|ig|>` token path is degenerate.** A forced-ig
   greedy decode loops unboundedly (one clip: 33+ CPU-min without
   terminating; `max_new_tokens=128` did NOT bound it — hallucinated
   micro-timestamp advances spawn endless window progress). The SAME model
   transcribes the same Igbo audio at **19.0% WER with the en prior**
   (5-clip token experiment: en 19.0% / yo 24.7% / ha 60.1%). The tier
   therefore serves ig via `DEFAULT_TOKEN_MAP {"ig": "en"}`; routing,
   detection bookkeeping, and billing still speak "ig". Revisit when a
   fixed CT2 conversion lands (fetch script + vocabulary verification will
   catch a changed artifact).
2. **Timestamp hallucination loops are real on pcm too.** 6 of 25 pidgin
   test clips looped unboundedly under greedy+timestamps (clip ids recorded
   in `W121-NOTES.md` / the harness `--skip-clips` doc). **The fix is
   `without_timestamps=True`** (`greedy_nots`): the same 25 clips — loopers
   included — then decode in 7–9s each with WER 16.0%. ngram bans do not
   catch these loops (every timestamp token differs). The production tier
   decode therefore includes `without_timestamps=True`; timestamps are
   unused by the platform (`vad_filter=False`, text-only join).
3. **Yoruba's raw WER is a tone-mark story.** FLEURS yo refs carry
   combining marks on ~42% of letters; stripped WER is 28.8% (word choice
   largely right, tone production the gap). Vendor's raw 22.3% claims
   stronger diacritic fidelity than this artifact shows in our runtime —
   recorded as vendor-reported only, not registered.
4. **pcm's custom token works.** `pcm`-forced and `en`-forced decodes of
   the same clips produced identical text (5-clip experiment) — the
   fine-tune's pcm capability is real.

## Reproduce

```bash
services/voice-agent-runtime/scripts/fetch-naijavox.sh /models/naijavox
cd ml/asr-ng
python3 eval_naijavox.py --model-dir /models/naijavox \
    --languages ha,yo,ig,pcm --samples 25 --decode greedy_nots \
    --out benchmarks/naijavox-2.0-ct2-int8-<date>.json
```

`--max-wer 0.45` is the regression gate for re-runs on the GPU host
(larger `--samples`); `--skip-clips` documents loop outliers instead of
silently hanging.
