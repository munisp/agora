# ml/asr-ng — Nigerian-language ASR enablement (SPEC-W120)

The honest, runnable approach for training and serving **Hausa (ha),
Yoruba (yo), Igbo (ig), and Nigerian Pidgin (pcm)** on the platform.

## The two serving paths

| Path | Status | What it is |
| --- | --- | --- |
| (a) whisper / CTranslate2 tier | **wired in this wave** | Fine-tuned whisper served by `FasterWhisperSTT` through `RouterSTT` (services/voice-agent-runtime). Near-term. |
| (b) native `.tzf` tinyasr models | **manifest-ready** | tinyasr publishes its full training stack (`train/`: zipformer-TDT fine-tune, QAT, `export_tzf`). `export_tzf_manifest.py` emits the cut layout it consumes. Long-term: needs a k2-style GPU training project. |

Path (a) is live **structurally** in this wave: routing, registry flips,
and the whisper tier are wired and tested. What is deliberately NOT here
is a trained artifact (SPEC §2.2 — no GPU/data volume in CI, and no
trained model is ever claimed before `eval_wer.py` produces a number).
Until `export_ct2.py register` flips `trained: true`, RouterSTT keeps the
honest pre-W120 behavior: ha/yo/ig → multilingual whisper tier, pcm →
English proxy (never a pretend Pidgin recognition).

## The data plan (datasets.yaml)

- **NaijaVoices** — 1,800+ h commissioned Nigerian speech (500+ h Hausa);
  the backbone for ha/yo/ig.
- **Mozilla Common Voice (CC0)** — ha/yo/ig community audio; diacritic
  coverage is audited at prepare time (Igbo coverage is known-spotty).
- **AfriSpeech-200 (CC BY 4.0)** — accented conversational speech incl.
  Yoruba/Igbo speakers.
- **FLEURS (CC BY 4.0)** — `pcm_ng`, `ha`, `yo`, `ib` eval splits;
  held out, never trained on.
- **voice-corpus (SPEC-W103)** — the platform's own consented corpus
  service. **This is the pidgin answer:** pcm has essentially no public
  speech corpus, so the corpus is grown deliberately — consented
  commissioned recordings via voice-corpus export, augmented per
  arXiv:2507.17578 (TTS-synthesized speech topping up low-resource
  ratios, validated against human eval sets).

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
- pcm rides the English token embedding space (whisper has no pcm token);
  adequacy is proven by the FLEURS `pcm_ng` WER gate, not assumed.

## Tests

```bash
python3 -m pytest ml/asr-ng/tests -q   # synthetic fixtures, 8 tests
```
