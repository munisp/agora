# ml/asr-ng — Nigerian-language ASR enablement (SPEC-W120 + SPEC-W121)

The honest, runnable approach for training and serving **Hausa (ha),
Yoruba (yo), Igbo (ig), and Nigerian Pidgin (pcm)** on the platform.

## The serving paths

| Path | Status | What it is |
| --- | --- | --- |
| (0) **NaijaVox-2.0 tier** | **serving baseline (W121)** | `Axiveri/NaijaVox-2.0` (Apache-2.0, merged Whisper-large-v3 LoRA) served by `NaijaVoxSTT` through `RouterSTT` when `NAIJAVOX_MODEL_DIR` is set. Real `<|pcm|>` token — first real pidgin support. Platform-measured FLEURS/pidgin WER in `BENCHMARKS.md`; the registry flip in `infra/voice/stt-registry.json` records THOSE numbers, never vendor-reported ones. |
| (a) whisper / CTranslate2 tier | wired (W120) | Fine-tuned whisper served by `FasterWhisperSTT` through `RouterSTT` (`WHISPER_MODEL_NIGERIAN`; NaijaVox takes precedence when both are set). |
| (b) native `.tzf` tinyasr models | manifest-ready | tinyasr publishes its full training stack (`train/`: zipformer-TDT fine-tune, QAT, `export_tzf`). `export_tzf_manifest.py` emits the cut layout it consumes. Long-term: needs a k2-style GPU training project. |

Before W121, path (a) was live only **structurally**: no trained artifact
existed, so RouterSTT kept the honest pre-W120 behavior (ha/yo/ig →
multilingual whisper tier, pcm → English proxy). W121 changes that with
NaijaVox-2.0 — the routing, registry, and measurement now describe a real
deployed model. The own-retrain pipeline below remains the flywheel for
beating NaijaVox on tenant audio (voice-corpus data, `train.py`,
`eval_wer.py` gate, `export_ct2.py register`).

## The data plan (datasets.yaml)

- **NaijaVoices** — 1,800+ h commissioned Nigerian speech (500+ h Hausa);
  the backbone for ha/yo/ig.
- **Mozilla Common Voice (CC0)** — ha/yo/ig community audio; diacritic
  coverage is audited at prepare time (Igbo coverage is known-spotty).
- **AfriSpeech-200 (CC BY 4.0)** — accented conversational speech incl.
  Yoruba/Igbo speakers.
- **FLEURS (CC BY 4.0)** — `ha_ng`, `yo_ng`, `ig_ng` eval splits; held
  out, never trained on. (W121 correction: FLEURS has **no** `pcm_ng`
  config — pidgin eval comes from nigerian-pidgin-1.0 below.)
- **nigerian-pidgin-1.0 (CC BY 4.0)** — the platform's pidgin eval set
  (and a training source): `asr-nigerian-pidgin/nigerian-pidgin-1.0`.
- **WaxalNLP / IroyinSpeech / Nigerian Common Voice** — the corpus growth
  NaijaVox-2.0 used beyond FLEURS (ha/yo/ig/pcm coverage); catalogued in
  `datasets.yaml` for the next own fine-tune.
- **voice-corpus (SPEC-W103)** — the platform's own consented corpus
  service. **This is the pidgin answer:** pcm has essentially no public
  speech corpus, so the corpus is grown deliberately — consented
  commissioned recordings via voice-corpus export, augmented per
  arXiv:2507.17578 (TTS-synthesized speech topping up low-resource
  ratios, validated against human eval sets).

## Measuring the serving model (eval_naijavox.py, W121)

`eval_naijavox.py` scores the deployed NaijaVox CT2 artifact on held-out
data — FLEURS test for ha/yo/ig (streaming extraction; a smoke run pulls
only the clips it scores) and nigerian-pidgin-1.0 test for pcm — under the
platform's exact decode contract, then writes a JSON artifact to
`benchmarks/`. `--max-wer` exits non-zero when any language regresses:
that is the gate for keeping `trained: true` in the registry.

```bash
python3 eval_naijavox.py --model-dir /models/naijavox \
    --languages ha,yo,ig,pcm --samples 25 --max-wer 0.45
```

## Workflow

```bash
# 1. acquire manifests per datasets.yaml (voice-corpus export, CV, …)
# 2. merge + probe + audit
python3 prepare.py --language pcm --out build/pcm \
    exports/voice-corpus.pcm.jsonl exports/fleurs-holdout.pcm.jsonl
# 3. train (GPU host; requirements-train.txt)
python3 train.py --language pcm \
    --train build/pcm.train.jsonl --dev build/pcm.dev.jsonl --out runs/pcm
# 4. gate on held-out FLEURS
python3 eval_wer.py --reference eval/fleurs_pcm_ng.test.jsonl \
    --hypothesis build/pcm.hyp.jsonl --max-wer 0.45
# 5. convert + register (flips RouterSTT's trained=true)
python3 export_ct2.py --language pcm --checkpoint runs/pcm/final \
    --ct2-out /models/ct2/whisper-ng-pcm \
    --registry infra/voice/stt-registry.json
# 6. deploy: WHISPER_MODEL_NIGERIAN=/models/ct2/whisper-ng-pcm \
#          VOICE_STT_BACKEND=router
# 7. (path b) python3 export_tzf_manifest.py --in build/pcm.train.jsonl \
#          --out build/pcm.cuts.jsonl   # feed tinyasr train/prepare_cuts.py
```

## Honesty contract

- `prepare.py` probes every wav from disk; unreadable/short/stereo/≠16 kHz
  audio is dropped with counts, and it **refuses** an empty corpus.
- `train.py` refuses to run without the training stack — no pretend
  training.
- `export_ct2.py` verifies the converter actually produced `model.bin`
  before any registry write, and writes the registry atomically.
- `eval_wer.py`'s `--max-wer` gate exits non-zero above the threshold —
  the artifact must NOT register.
- Stock whisper rides pcm on the English token embedding space (no pcm
  token); the NaijaVox tier adds REAL `<|pcm|>`/`<|ig|>` tokens, and
  adequacy is proven by measured WER (`eval_naijavox.py` on held-out
  FLEURS + nigerian-pidgin-1.0; numbers in `BENCHMARKS.md`), not assumed.
- Meta's MMS weights (the separate remote naija-speech tier) are
  CC-BY-NC 4.0 — non-commercial. NaijaVox-2.0 is Apache-2.0 and is the
  commercially clean Nigerian stack (see services/voice-agent-runtime/NOTICE).

## Tests

```bash
python3 -m pytest ml/asr-ng/tests -q   # synthetic fixtures, 16 tests
```
