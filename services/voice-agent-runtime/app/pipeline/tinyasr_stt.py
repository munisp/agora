"""SPEC-W120: tinyasr STT backend — STTInterface over the tinyasr-stt sidecar.

The sidecar (services/tinyasr-stt, Rust, Apache-2.0 tinyasr) serves 75
languages across ~30–38 MiB INT4 group models at zero cloud cost. This
client maps the platform's STTInterface onto its HTTP contract:

- ``initial_prompt`` (SPEC-W82 tenant hints) maps to tinyasr's context
  biasing (the ``caption`` slot) — contact/offering names steer the decode
  exactly like whisper's initial_prompt steers CTranslate2.
- A forced ``language=`` is forwarded (the sidecar 422s languages outside
  its registry — surfaced as :class:`TinyASRUnsupportedLanguageError`, never
  swallowed). Without it the sidecar runs tinylid restricted to deployed
  groups and reports the detected code, which this client records as
  ``last_detected_language`` (same contract as FasterWhisperSTT).
- 503 ``model_unavailable``/``registry_unavailable`` and transport errors
  raise :class:`TinyASRUnavailableError` — callers see an honest failure,
  never an empty-string fake success (SPEC §2.4).

Test seam: an ``httpx.AsyncClient`` may be injected (MockTransport in
tests); production constructs its own from ``base_url``.
"""

from __future__ import annotations

import base64

import httpx

from ..logging import get_logger
from ..multilang import normalize_language

log = get_logger("stt.tinyasr")


class TinyASRUnavailableError(RuntimeError):
    """Sidecar unreachable or honestly unavailable (503)."""


class TinyASRUnsupportedLanguageError(RuntimeError):
    """Language outside the sidecar registry (422)."""


class TinyASRDecodeError(RuntimeError):
    """Sidecar rejected the audio or failed the decode (400/413/5xx)."""


class TinyASRSTT:
    """STTInterface over the tinyasr-stt HTTP sidecar (SPEC-W120)."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        base_url = (base_url or "").strip().rstrip("/")
        if not base_url and client is None:
            raise ValueError(
                "TinyASRSTT requires TINYASR_STT_URL (or an injected client)"
            )
        self._base_url = base_url
        self._timeout = timeout_s
        self._client = client or httpx.AsyncClient(
            base_url=base_url, timeout=timeout_s
        )
        # Same contract as FasterWhisperSTT: code of the last AUTO-detection
        # (None when the caller forced language= or nothing ran yet).
        self.last_detected_language: str | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def transcribe_pcm(
        self,
        pcm_s16le: bytes,
        *,
        sample_rate: int,
        channels: int = 1,
        language: str | None = None,
        initial_prompt: str | None = None,
    ) -> str:
        payload: dict = {
            "audio_b64": base64.b64encode(pcm_s16le).decode("ascii"),
            "format": "pcm_s16le",
            "sample_rate": sample_rate,
            "channels": channels,
        }
        lang = normalize_language(language)
        if lang:
            payload["language"] = lang
        if initial_prompt:
            # SPEC-W82 A4.4 analog: the sidecar's context-biasing caption
            # slot carries the tenant hint; only forwarded when set (the
            # pre-W120 call shape stays byte-identical otherwise).
            payload["context"] = {"caption": initial_prompt}
        try:
            resp = await self._client.post("/v1/transcribe", json=payload)
        except httpx.HTTPError as exc:
            log.warning("tinyasr sidecar transport error", error=str(exc))
            raise TinyASRUnavailableError(
                f"tinyasr sidecar unreachable: {exc}"
            ) from exc
        if resp.status_code == 200:
            body = resp.json()
            if language is None:
                detected = normalize_language(body.get("language"))
                self.last_detected_language = detected or None
            return body.get("text", "").strip()
        detail = ""
        try:
            detail = resp.json().get("error", "")
        except Exception:  # noqa: BLE001 — non-JSON error body
            detail = resp.text[:200]
        if resp.status_code == 503:
            log.warning("tinyasr sidecar unavailable", detail=detail)
            raise TinyASRUnavailableError(f"tinyasr unavailable: {detail}")
        if resp.status_code == 422:
            raise TinyASRUnsupportedLanguageError(f"tinyasr: {detail}")
        raise TinyASRDecodeError(
            f"tinyasr decode failed ({resp.status_code}): {detail}"
        )
