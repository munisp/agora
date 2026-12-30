"""SPEC-W120: TinyASRSTT (tinyasr sidecar client) tests.

The sidecar HTTP surface is faked with httpx.MockTransport — the same
injection seam the TTS provider tests use. No network, no models.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from app.pipeline.tinyasr_stt import (
    TinyASRDecodeError,
    TinyASRSTT,
    TinyASRUnavailableError,
    TinyASRUnsupportedLanguageError,
)

SAMPLE_RATE = 16000


def pcm(seconds: float = 0.5) -> bytes:
    return b"\x01\x00" * int(SAMPLE_RATE * seconds)


def make_stt(handler, **kwargs) -> TinyASRSTT:
    client = httpx.AsyncClient(
        base_url="http://tinyasr-stt:7014",
        transport=httpx.MockTransport(handler),
    )
    return TinyASRSTT("http://tinyasr-stt:7014", client=client, **kwargs)


def ok_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    lang = body.get("language") or "es"
    return httpx.Response(
        200,
        json={
            "language": lang,
            "text": "hola mundo",
            "words": [{"text": "hola", "start": 0.0, "end": 0.3}],
        },
    )


@pytest.mark.asyncio
async def test_transcribe_forwards_audio_and_language():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return ok_handler(request)

    stt = make_stt(handler)
    text = await stt.transcribe_pcm(
        pcm(), sample_rate=SAMPLE_RATE, language="ES", initial_prompt="Unilag"
    )
    assert text == "hola mundo"
    raw = base64.b64decode(seen["audio_b64"])
    assert raw == pcm()
    assert seen["sample_rate"] == SAMPLE_RATE
    assert seen["language"] == "es"  # normalized
    # SPEC-W82 analog: the hint rides the context-biasing caption slot.
    assert seen["context"] == {"caption": "Unilag"}
    # Forced language is not a detection.
    assert stt.last_detected_language is None


@pytest.mark.asyncio
async def test_auto_detection_is_recorded():
    stt = make_stt(ok_handler)
    text = await stt.transcribe_pcm(pcm(), sample_rate=SAMPLE_RATE)
    assert text == "hola mundo"
    assert stt.last_detected_language == "es"


@pytest.mark.asyncio
async def test_no_hint_means_no_context_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return ok_handler(request)

    stt = make_stt(handler)
    await stt.transcribe_pcm(pcm(), sample_rate=SAMPLE_RATE, language="en")
    assert "context" not in seen


@pytest.mark.asyncio
async def test_503_raises_unavailable():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "model_unavailable: no groups"})

    stt = make_stt(handler)
    with pytest.raises(TinyASRUnavailableError):
        await stt.transcribe_pcm(pcm(), sample_rate=SAMPLE_RATE)


@pytest.mark.asyncio
async def test_422_raises_unsupported_language():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": "unsupported_language: pcm"})

    stt = make_stt(handler)
    with pytest.raises(TinyASRUnsupportedLanguageError):
        await stt.transcribe_pcm(pcm(), sample_rate=SAMPLE_RATE, language="pcm")


@pytest.mark.asyncio
async def test_transport_error_is_unavailable_not_empty():
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    stt = make_stt(handler)
    with pytest.raises(TinyASRUnavailableError):
        await stt.transcribe_pcm(pcm(), sample_rate=SAMPLE_RATE)


@pytest.mark.asyncio
async def test_other_failure_is_decode_error():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad_audio"})

    stt = make_stt(handler)
    with pytest.raises(TinyASRDecodeError):
        await stt.transcribe_pcm(pcm(), sample_rate=SAMPLE_RATE)


def test_requires_url_without_client():
    with pytest.raises(ValueError):
        TinyASRSTT("")
