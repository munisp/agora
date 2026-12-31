"""SPEC-W121 §2.5: NaijaVoxSTT unit tests (fake model — no weights needed).

The real-model path is covered by test_naijavox_real.py, gated on
NAIJAVOX_MODEL_DIR (the PAYMENTS_TEST_DATABASE_URL idiom).
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from app.pipeline.naijavox_stt import (
    NaijaVoxModelError,
    NaijaVoxSTT,
    UnsupportedLanguageError,
    install_tokenizer_patch,
    load_vocabulary_tokens,
    verify_language_tokens,
)


def _write_vocab(dir_path, tokens=("<|ig|>", "<|pcm|>")) -> None:
    # List shape: index == token id, custom tokens at the tail like the real
    # artifact (51866/51867 on a 51,868-entry vocabulary).
    vocab = ["<|en|>"] + [f"tok{i}" for i in range(100)] + list(tokens)
    (dir_path / "vocabulary.json").write_text(json.dumps(vocab), encoding="utf-8")


class _FakeHFTokenizer:
    """token_to_id surface matching the fixture vocabulary ids."""

    IDS = {
        "<|en|>": 0,
        "<|transcribe|>": 7,
        "<|ha|>": 50354,
        "<|yo|>": 50325,
        "<|ig|>": 101,
        "<|pcm|>": 102,
    }

    def token_to_id(self, token):
        return self.IDS.get(token)


class _FakeSegment:
    def __init__(self, text: str) -> None:
        self.text = text


class _FakeInfo:
    language = "ha"


class _FakeModel:
    """Records transcribe() kwargs; returns canned segments."""

    def __init__(self) -> None:
        self.hf_tokenizer = _FakeHFTokenizer()
        self.calls: list[dict] = []

    def transcribe(self, audio, **kwargs):
        self.calls.append({"audio_len": len(audio), **kwargs})
        return [_FakeSegment(" sannu "), _FakeSegment(" duniya")], _FakeInfo()


def _pcm(seconds: float = 0.5, sample_rate: int = 16000) -> bytes:
    n = int(seconds * sample_rate)
    return (np.sin(np.arange(n) * 0.01) * 10000).astype(np.int16).tobytes()


def _stt(tmp_path, **kwargs) -> NaijaVoxSTT:
    _write_vocab(tmp_path)
    return NaijaVoxSTT(str(tmp_path), device="cpu", **kwargs)


def _inject_fake(stt: NaijaVoxSTT) -> _FakeModel:
    """Mirror _load_sync's verification on a fake model (no weights)."""
    fake = _FakeModel()
    stt._model = fake
    stt._custom_token_ids = load_vocabulary_tokens(stt._model_dir)
    install_tokenizer_patch()
    verify_language_tokens(fake, stt._custom_token_ids)
    return fake


# ---------------------------------------------------------- vocabulary ----


def test_load_vocabulary_tokens_list_shape(tmp_path):
    _write_vocab(tmp_path)
    ids = load_vocabulary_tokens(str(tmp_path))
    assert ids == {"<|ig|>": 101, "<|pcm|>": 102}


def test_load_vocabulary_tokens_dict_shape(tmp_path):
    (tmp_path / "vocabulary.json").write_text(
        json.dumps({"<|ig|>": 51866, "<|pcm|>": 51867}), encoding="utf-8"
    )
    assert load_vocabulary_tokens(str(tmp_path)) == {"<|ig|>": 51866, "<|pcm|>": 51867}


def test_load_vocabulary_tokens_missing_token_fails_closed(tmp_path):
    _write_vocab(tmp_path, tokens=("<|ig|>",))  # no <|pcm|>
    with pytest.raises(NaijaVoxModelError, match="pcm"):
        load_vocabulary_tokens(str(tmp_path))


def test_load_vocabulary_tokens_missing_file_fails_closed(tmp_path):
    with pytest.raises(NaijaVoxModelError, match="unreadable"):
        load_vocabulary_tokens(str(tmp_path))


def test_load_vocabulary_tokens_bad_shape_fails_closed(tmp_path):
    (tmp_path / "vocabulary.json").write_text(json.dumps(42), encoding="utf-8")
    with pytest.raises(NaijaVoxModelError, match="shape"):
        load_vocabulary_tokens(str(tmp_path))


# ------------------------------------------------- tokenizer patch --------


def test_tokenizer_patch_resolves_custom_codes_and_is_idempotent():
    import faster_whisper.transcribe as fw_transcribe

    install_tokenizer_patch()
    cls_after_first = fw_transcribe.Tokenizer
    assert getattr(cls_after_first, "_naijavox_patched", False) is True
    install_tokenizer_patch()  # no double-wrap
    assert fw_transcribe.Tokenizer is cls_after_first

    hf = _FakeHFTokenizer()
    tok = fw_transcribe.Tokenizer(hf, True, task="transcribe", language="pcm")
    assert tok.language == 102
    assert tok.language_code == "pcm"
    # Stock codes still flow through the base implementation.
    native = fw_transcribe.Tokenizer(hf, True, task="transcribe", language="en")
    assert native.language_code == "en"


def test_tokenizer_patch_fails_closed_on_missing_token():
    import faster_whisper.transcribe as fw_transcribe

    install_tokenizer_patch()

    class _NoCustom:
        def token_to_id(self, token):
            return 0 if token in ("<|transcribe|>", "<|en|>") else None

    with pytest.raises(NaijaVoxModelError, match="ig"):
        fw_transcribe.Tokenizer(_NoCustom(), True, task="transcribe", language="ig")


def test_verify_language_tokens_rejects_id_mismatch():
    fake = _FakeModel()
    install_tokenizer_patch()
    with pytest.raises(NaijaVoxModelError, match="inconsistent"):
        verify_language_tokens(fake, {"<|ig|>": 999, "<|pcm|>": 102})


def test_verify_language_tokens_rejects_missing_hf_tokenizer():
    install_tokenizer_patch()
    with pytest.raises(NaijaVoxModelError, match="hf_tokenizer"):
        verify_language_tokens(object(), {"<|ig|>": 101, "<|pcm|>": 102})


# --------------------------------------------------------------- decode ----


@pytest.mark.asyncio
async def test_transcribe_forces_language_and_records_detection(tmp_path):
    stt = _stt(tmp_path)
    fake = _inject_fake(stt)
    text = await stt.transcribe_pcm(_pcm(), sample_rate=16000, language="pcm")
    assert text == "sannu duniya"
    call = fake.calls[0]
    assert call["language"] == "pcm"
    # Standing platform decode contract (SPEC-W70/W71).
    assert call["beam_size"] == 1
    assert call["temperature"] == 0.0
    assert call["condition_on_previous_text"] is False
    assert call["vad_filter"] is False
    assert call["without_timestamps"] is True  # W121 measured loop fix
    assert "initial_prompt" not in call  # never forwarded when unset
    assert stt.last_detected_language == "pcm"


@pytest.mark.asyncio
async def test_transcribe_normalizes_language(tmp_path):
    stt = _stt(tmp_path)
    fake = _inject_fake(stt)
    await stt.transcribe_pcm(_pcm(), sample_rate=16000, language="YO")
    assert fake.calls[0]["language"] == "yo"


@pytest.mark.asyncio
async def test_transcribe_rejects_unsupported_language(tmp_path):
    stt = _stt(tmp_path)
    _inject_fake(stt)
    with pytest.raises(UnsupportedLanguageError):
        await stt.transcribe_pcm(_pcm(), sample_rate=16000, language="fr")


@pytest.mark.asyncio
async def test_transcribe_short_audio_returns_empty(tmp_path):
    stt = _stt(tmp_path)
    fake = _inject_fake(stt)
    assert await stt.transcribe_pcm(_pcm(0.05), sample_rate=16000, language="ha") == ""
    assert fake.calls == []  # model never touched


@pytest.mark.asyncio
async def test_initial_prompt_forwarded_only_when_set(tmp_path):
    stt = _stt(tmp_path)
    fake = _inject_fake(stt)
    await stt.transcribe_pcm(
        _pcm(), sample_rate=16000, language="ig", initial_prompt="Nnamdi Azikiwe"
    )
    assert fake.calls[0]["initial_prompt"] == "Nnamdi Azikiwe"


@pytest.mark.asyncio
async def test_default_token_map_routes_ig_decode_through_en_prior(tmp_path):
    """Measured W121 finding: this conversion's <|ig|> token loops — the
    decode must leave through the en prior while the caller's language stays
    'ig' end-to-end."""
    stt = _stt(tmp_path)
    fake = _inject_fake(stt)
    text = await stt.transcribe_pcm(_pcm(), sample_rate=16000, language="ig")
    assert text == "sannu duniya"
    assert fake.calls[0]["language"] == "en"  # decode prior, NOT ig
    assert stt.last_detected_language == "ig"  # caller language preserved


@pytest.mark.asyncio
async def test_pcm_decode_uses_its_own_working_token(tmp_path):
    stt = _stt(tmp_path)
    fake = _inject_fake(stt)
    await stt.transcribe_pcm(_pcm(), sample_rate=16000, language="pcm")
    assert fake.calls[0]["language"] == "pcm"  # measured working on artifact


@pytest.mark.asyncio
async def test_token_map_override(tmp_path):
    stt = _stt(tmp_path, token_map={"ig": "ig"})
    fake = _inject_fake(stt)
    await stt.transcribe_pcm(_pcm(), sample_rate=16000, language="ig")
    assert fake.calls[0]["language"] == "ig"  # explicit override respected


@pytest.mark.asyncio
async def test_missing_model_dir_fails_closed():
    stt = NaijaVoxSTT("/nonexistent/naijavox", device="cpu")
    with pytest.raises(NaijaVoxModelError, match="not a directory"):
        await stt.preload()


@pytest.mark.asyncio
async def test_missing_tokenizer_json_fails_closed(tmp_path):
    # vocabulary.json present but the CT2 files/tokenizer.json are not.
    _write_vocab(tmp_path)
    stt = NaijaVoxSTT(str(tmp_path), device="cpu")
    with pytest.raises(NaijaVoxModelError, match="lacks model.bin"):
        await stt.preload()
