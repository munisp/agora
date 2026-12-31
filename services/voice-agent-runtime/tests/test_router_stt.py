"""SPEC-W120: RouterSTT language routing tests.

Backends are scripted fakes behind the same STTInterface shape — the
existing test-seam discipline (no mocks on production paths; production
wires FasterWhisperSTT / TinyASRSTT via build_stt).
"""

from __future__ import annotations

import pytest

from app.pipeline.router_stt import (
    RouterSTT,
    _DEFAULT_REGISTRY,
    build_stt,
    load_stt_registry,
)


class FakeSTT:
    def __init__(self, name: str):
        self.name = name
        self.last_detected_language = None
        self.calls: list[dict] = []

    async def transcribe_pcm(self, pcm, *, sample_rate, channels=1, language=None, initial_prompt=None):
        self.calls.append({"language": language, "initial_prompt": initial_prompt})
        return self.name


@pytest.fixture
def parts():
    default = FakeSTT("default")
    nigerian = FakeSTT("nigerian")
    tinyasr = FakeSTT("tinyasr")
    return default, nigerian, tinyasr


@pytest.mark.asyncio
async def test_english_and_unknown_go_default(parts):
    default, nigerian, tinyasr = parts
    r = RouterSTT(whisper_default=default, whisper_nigerian=nigerian, tinyasr=tinyasr)
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="en") == "default"
    assert await r.transcribe_pcm(b"", sample_rate=16000) == "default"
    assert [c["language"] for c in default.calls] == ["en", None]
    assert not tinyasr.calls


@pytest.mark.asyncio
async def test_other_non_english_goes_tinyasr(parts):
    default, nigerian, tinyasr = parts
    r = RouterSTT(whisper_default=default, whisper_nigerian=nigerian, tinyasr=tinyasr)
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="fr") == "tinyasr"
    assert not default.calls


@pytest.mark.asyncio
async def test_without_tinyasr_non_english_stays_default(parts):
    default, nigerian, _ = parts
    r = RouterSTT(whisper_default=default, whisper_nigerian=nigerian, tinyasr=None)
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="fr") == "default"


@pytest.mark.asyncio
async def test_nigerian_untrained_stays_on_whisper_tier(parts):
    default, nigerian, tinyasr = parts
    r = RouterSTT(whisper_default=default, whisper_nigerian=nigerian, tinyasr=tinyasr)
    for lang in ("ha", "yo", "ig"):
        assert await r.transcribe_pcm(b"", sample_rate=16000, language=lang) == "default"
    assert not tinyasr.calls
    assert not nigerian.calls


@pytest.mark.asyncio
async def test_pcm_untrained_proxies_to_en_tier(parts):
    default, nigerian, _ = parts
    r = RouterSTT(whisper_default=default, whisper_nigerian=nigerian)
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="pcm") == "default"
    assert not nigerian.calls


@pytest.mark.asyncio
async def test_registry_trained_flip_routes_to_nigerian_tier(parts):
    default, nigerian, tinyasr = parts
    registry = dict(_DEFAULT_REGISTRY)
    registry["pcm"] = {"backend": "ctranslate2", "trained": True}
    r = RouterSTT(
        whisper_default=default,
        whisper_nigerian=nigerian,
        tinyasr=tinyasr,
        registry=registry,
    )
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="pcm") == "nigerian"
    # ha stays honest-untrained.
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="ha") == "default"


@pytest.mark.asyncio
async def test_trained_flip_without_model_stays_default(parts):
    default, _, tinyasr = parts
    registry = dict(_DEFAULT_REGISTRY)
    registry["yo"] = {"backend": "ctranslate2", "trained": True}
    r = RouterSTT(
        whisper_default=default, whisper_nigerian=None, tinyasr=tinyasr, registry=registry
    )
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="yo") == "default"


@pytest.mark.asyncio
async def test_detected_language_delegates(parts):
    default, nigerian, tinyasr = parts
    default.last_detected_language = "yo"
    r = RouterSTT(whisper_default=default, whisper_nigerian=nigerian, tinyasr=tinyasr)
    assert r.last_detected_language == "yo"


def test_registry_load_defaults_and_merge(tmp_path):
    assert load_stt_registry(None) == _DEFAULT_REGISTRY
    p = tmp_path / "reg.json"
    p.write_text('{"languages": {"pcm": {"trained": true}}}')
    table = load_stt_registry(str(p))
    assert table["pcm"]["trained"] is True
    assert table["ha"] == _DEFAULT_REGISTRY["ha"]
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    assert load_stt_registry(str(bad)) == _DEFAULT_REGISTRY


def test_build_stt_default_is_plain_faster_whisper():
    from app.config import Settings
    from app.pipeline.stt import FasterWhisperSTT

    stt = build_stt(Settings())
    assert isinstance(stt, FasterWhisperSTT)


def test_build_stt_router_requires_url(monkeypatch):
    from app.config import Settings

    from app.config import load_settings

    monkeypatch.setenv("VOICE_STT_BACKEND", "router")
    monkeypatch.delenv("TINYASR_STT_URL", raising=False)
    with pytest.raises(ValueError, match="TINYASR_STT_URL"):
        build_stt(load_settings())


def test_build_stt_router_composes(monkeypatch):
    from app.config import Settings

    from app.config import load_settings

    monkeypatch.setenv("VOICE_STT_BACKEND", "router")
    monkeypatch.setenv("TINYASR_STT_URL", "http://tinyasr-stt:7014")
    stt = build_stt(load_settings())
    assert isinstance(stt, RouterSTT)


# --------------------------------------------------------- SPEC-W121 ------


@pytest.mark.asyncio
async def test_pcm_trained_no_longer_proxies_to_english(parts):
    """W121 parity: a trained pcm goes to the Nigerian tier — the honest
    English proxy only applies while pcm is untrained."""
    default, nigerian, tinyasr = parts
    registry = dict(_DEFAULT_REGISTRY)
    registry["pcm"] = {
        "backend": "ctranslate2",
        "trained": True,
        "model": "naijavox-2.0-ct2-int8",
        "wer": 0.15,
        "wer_source": "platform-measured",
    }
    r = RouterSTT(
        whisper_default=default,
        whisper_nigerian=nigerian,
        tinyasr=tinyasr,
        registry=registry,
    )
    assert await r.transcribe_pcm(b"", sample_rate=16000, language="pcm") == "nigerian"
    assert not default.calls


def test_registry_provenance_fields_survive_load(tmp_path):
    """SPEC-W121: model/wer/wer_source/samples are audit metadata — they
    load verbatim and never change routing (which keys on trained only)."""
    p = tmp_path / "reg.json"
    p.write_text(
        '{"languages": {"ha": {"trained": true, "model": "naijavox-2.0-ct2-int8",'
        ' "wer": 0.26, "wer_source": "platform-measured (fleurs test, N=25)",'
        ' "samples": 25, "note": "kept"}}}'
    )
    table = load_stt_registry(str(p))
    ha = table["ha"]
    assert ha["trained"] is True
    assert ha["model"] == "naijavox-2.0-ct2-int8"
    assert ha["wer"] == 0.26
    assert ha["samples"] == 25
    assert ha["note"] == "kept"


def test_build_stt_naijavox_takes_precedence(monkeypatch, tmp_path):
    """NAIJAVOX_MODEL_DIR set → Nigerian tier is NaijaVoxSTT even when
    WHISPER_MODEL_NIGERIAN is also set (SPEC-W121 precedence)."""
    from app.config import load_settings
    from app.pipeline.naijavox_stt import NaijaVoxSTT

    model_dir = tmp_path / "naijavox"
    model_dir.mkdir()
    monkeypatch.setenv("VOICE_STT_BACKEND", "router")
    monkeypatch.setenv("TINYASR_STT_URL", "http://tinyasr-stt:7014")
    monkeypatch.setenv("NAIJAVOX_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("WHISPER_MODEL_NIGERIAN", "small")
    stt = build_stt(load_settings())
    assert isinstance(stt, RouterSTT)
    assert isinstance(stt._nigerian, NaijaVoxSTT)


def test_build_stt_whisper_nigerian_when_no_naijavox(monkeypatch):
    """W120 path preserved: no NAIJAVOX_MODEL_DIR → WHISPER_MODEL_NIGERIAN
    still builds a FasterWhisperSTT Nigerian tier."""
    from app.config import load_settings
    from app.pipeline.stt import FasterWhisperSTT

    monkeypatch.setenv("VOICE_STT_BACKEND", "router")
    monkeypatch.setenv("TINYASR_STT_URL", "http://tinyasr-stt:7014")
    monkeypatch.delenv("NAIJAVOX_MODEL_DIR", raising=False)
    monkeypatch.setenv("WHISPER_MODEL_NIGERIAN", "small")
    stt = build_stt(load_settings())
    assert isinstance(stt, RouterSTT)
    assert isinstance(stt._nigerian, FasterWhisperSTT)
