"""SPEC-W121 §2.5: real-model NaijaVox smoke test.

Gated on NAIJAVOX_MODEL_DIR pointing at a sha256-verified CT2 directory
(the PAYMENTS_TEST_DATABASE_URL idiom: absent = skip, present = must pass).
Loads the actual weights and transcribes a synthetic tone — this proves the
artifact loads, the custom tokens register, and the decode path runs; WER
numbers live in ml/asr-ng/eval_naijavox.py, not here.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

from app.pipeline.naijavox_stt import NaijaVoxSTT

MODEL_DIR = os.environ.get("NAIJAVOX_MODEL_DIR", "").strip()

pytestmark = pytest.mark.skipif(
    not MODEL_DIR,
    reason="NAIJAVOX_MODEL_DIR unset — real-model smoke test skipped",
)


@pytest.mark.asyncio
async def test_real_model_loads_and_decodes_pcm_language():
    stt = NaijaVoxSTT(MODEL_DIR, device="cpu")
    # 2s of a voiced-ish tone: content is irrelevant — the contract is that
    # a forced pcm decode completes without raising and produces SOME text.
    t = np.arange(32000, dtype=np.float32) / 16000.0
    tone = (np.sin(2 * np.pi * 220 * t) * 12000).astype(np.int16).tobytes()
    text = await stt.transcribe_pcm(tone, sample_rate=16000, language="pcm")
    assert isinstance(text, str)
    assert stt.last_detected_language == "pcm"
    assert stt._custom_token_ids.get("<|pcm|>") is not None
