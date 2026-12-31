"""SPEC-W120: language-routing STT — RouterSTT.

Routes each transcription to the right backend for its language:

- **Nigerian set {ha, yo, ig, pcm}** → the CTranslate2/whisper tier. When the
  routing registry marks the language ``trained: true`` AND a Nigerian tier
  is configured, a dedicated backend serves it — SPEC-W121: the NaijaVox-2.0
  CT2 model (``NAIJAVOX_MODEL_DIR``, real ha/yo/ig/pcm decode incl. first
  real pidgin support) takes precedence over the W120 ``WHISPER_MODEL_NIGERIAN``
  ml/asr-ng artifact; otherwise the honest pre-W120 tiers apply (multilingual
  model for ha/yo/ig, English proxy for pcm — never a pretend pcm
  recognition).
- **Other non-English languages** → the tinyasr sidecar when enabled
  (``VOICE_STT_BACKEND=router``), else faster-whisper (pre-W120 behavior).
- **English / unknown** → the default faster-whisper model.

The registry (``VOICE_STT_REGISTRY_PATH``, optional) is the ops flip that
marks languages trained once ``ml/asr-ng/export_ct2.py`` has produced an
artifact; the built-in table below is the fail-closed default (nothing is
trained). Backend selection itself comes from ``VOICE_STT_BACKEND``:

- ``faster_whisper`` (default): pre-W120 behavior, byte-identical boot —
  RouterSTT is not constructed; ``build_stt`` returns FasterWhisperSTT.
- ``router``: RouterSTT with the tinyasr sidecar enabled
  (``TINYASR_STT_URL`` required) plus the whisper tiers.
"""

from __future__ import annotations

import json
from typing import Any

from ..logging import get_logger
from ..multilang import normalize_language, pidgin_proxy
from .naijavox_stt import NaijaVoxSTT
from .stt import FasterWhisperSTT, STTInterface
from .tinyasr_stt import TinyASRSTT

log = get_logger("stt.router")

#: Languages that route to the Nigerian (fine-tune) tier.
NIGERIAN_LANGUAGES = frozenset({"ha", "yo", "ig", "pcm"})

#: Built-in routing table — fail-closed default: NOTHING is trained until
#: ops registers an artifact (SPEC §2.4). The optional registry file
#: overrides entries wholesale. SPEC-W121: entries MAY carry provenance keys
#: (``model``, ``wer``, ``wer_source``, ``samples``, ``note``) — recorded for
#: ops/audit, NEVER consulted by routing (routing keys on ``trained`` only).
_DEFAULT_REGISTRY: dict[str, dict[str, Any]] = {
    "ha": {"backend": "ctranslate2", "trained": False},
    "yo": {"backend": "ctranslate2", "trained": False},
    "ig": {"backend": "ctranslate2", "trained": False},
    "pcm": {"backend": "ctranslate2", "trained": False},
}


def load_stt_registry(path: str | None) -> dict[str, dict[str, Any]]:
    """Load the routing registry; absent/invalid → built-in defaults.

    An unreadable file is logged, NEVER a silent empty table: the built-in
    table is the same fail-closed content, so routing cannot widen.
    """
    if not path:
        return dict(_DEFAULT_REGISTRY)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        languages = raw.get("languages", raw)
        table = dict(_DEFAULT_REGISTRY)
        for code, entry in languages.items():
            if isinstance(entry, dict):
                merged = {"backend": "ctranslate2", "trained": False}
                merged.update(entry)
                table[normalize_language(code) or code] = merged
        return table
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "stt registry unreadable; using fail-closed defaults",
            path=path,
            error=str(exc)[:200],
        )
        return dict(_DEFAULT_REGISTRY)


class RouterSTT:
    """STTInterface router across faster-whisper tiers and tinyasr."""

    def __init__(
        self,
        *,
        whisper_default: FasterWhisperSTT,
        whisper_nigerian: STTInterface | None = None,
        tinyasr: TinyASRSTT | None = None,
        registry: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._default = whisper_default
        self._nigerian = whisper_nigerian
        self._tinyasr = tinyasr
        self._registry = registry or dict(_DEFAULT_REGISTRY)

    @property
    def last_detected_language(self) -> str | None:
        """Detection of the default tier (the router never detects itself)."""
        return self._default.last_detected_language

    def _route(self, language: str | None) -> STTInterface:
        effective = normalize_language(language)
        if effective in NIGERIAN_LANGUAGES:
            entry = self._registry.get(effective, {})
            trained = bool(entry.get("trained")) and self._nigerian is not None
            if effective == "pcm" and not trained:
                # Honest pre-W120 proxy: pcm audio decodes on the en tier.
                effective = pidgin_proxy(effective)
            if trained:
                return self._nigerian  # type: ignore[return-value]
            return self._default
        if effective and effective != "en" and self._tinyasr is not None:
            return self._tinyasr
        return self._default

    async def preload(self) -> None:
        await self._default.preload()
        if self._nigerian is not None:
            await self._nigerian.preload()

    def preload_sync(self) -> None:
        self._default.preload_sync()
        if self._nigerian is not None:
            self._nigerian.preload_sync()

    async def transcribe_pcm(
        self,
        pcm_s16le: bytes,
        *,
        sample_rate: int,
        channels: int = 1,
        language: str | None = None,
        initial_prompt: str | None = None,
    ) -> str:
        backend = self._route(language)
        return await backend.transcribe_pcm(
            pcm_s16le,
            sample_rate=sample_rate,
            channels=channels,
            language=language,
            initial_prompt=initial_prompt,
        )


def build_stt(settings) -> STTInterface:
    """Construct the STT backend from settings (SPEC-W120 wiring point).

    Default (``voice_stt_backend == "faster_whisper"``) returns the plain
    FasterWhisperSTT built EXACTLY as the pre-W120 ``_build_stt`` did —
    byte-identical boot. ``router`` composes RouterSTT.
    """
    base = FasterWhisperSTT(
        model_size=settings.whisper_model,
        device=settings.whisper_device,
        compute_type=settings.whisper_compute_type,
        multilingual_model=settings.whisper_model_multilingual,
        cpu_threads=settings.whisper_cpu_threads,
        num_workers=settings.whisper_num_workers,
    )
    backend = getattr(settings, "voice_stt_backend", "faster_whisper")
    if backend != "router":
        return base
    # SPEC-W121: Nigerian tier precedence — NaijaVox-2.0 (NAIJAVOX_MODEL_DIR)
    # over the W120 ml/asr-ng artifact (WHISPER_MODEL_NIGERIAN). Both decode
    # through the same STTInterface; NaijaVox adds real ig/pcm tokens.
    naijavox_dir = getattr(settings, "naijavox_model_dir", "").strip()
    nigerian_model = getattr(settings, "whisper_model_nigerian", "").strip()
    nigerian: STTInterface | None = None
    if naijavox_dir:
        nigerian = NaijaVoxSTT(
            naijavox_dir,
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
            cpu_threads=settings.whisper_cpu_threads,
            num_workers=settings.whisper_num_workers,
            token_map=getattr(settings, "naijavox_token_map", None) or None,
        )
    elif nigerian_model:
        nigerian = FasterWhisperSTT(
            model_size=nigerian_model,
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
            cpu_threads=settings.whisper_cpu_threads,
            num_workers=settings.whisper_num_workers,
        )
    tinyasr_url = getattr(settings, "tinyasr_stt_url", "").strip()
    if not tinyasr_url:
        raise ValueError(
            "VOICE_STT_BACKEND=router requires TINYASR_STT_URL "
            "(the tinyasr-stt sidecar address)"
        )
    registry = load_stt_registry(getattr(settings, "stt_registry_path", ""))
    log.info(
        "stt router enabled",
        tinyasr_url=tinyasr_url,
        nigerian_tier=("naijavox" if naijavox_dir else ("whisper" if nigerian else "none")),
    )
    return RouterSTT(
        whisper_default=base,
        whisper_nigerian=nigerian,
        tinyasr=TinyASRSTT(tinyasr_url),
        registry=registry,
    )
