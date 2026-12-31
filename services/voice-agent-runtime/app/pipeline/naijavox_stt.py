"""SPEC-W121 §2.1: NaijaVoxSTT — Nigerian-language tier on the NaijaVox-2.0 artifact.

NaijaVox-2.0 (Axiveri, Apache-2.0) is a Whisper-large-v3 LoRA fine-tune, fully
merged, with two tokens added to the whisper vocabulary: ``<|ig|>`` (Igbo) and
``<|pcm|>`` (Nigerian Pidgin). It is the first open model that actually hears
Pidgin, and it materially outperforms zero-shot whisper on ha/yo/ig (vendor:
FLEURS WER pcm 14.7 / yo 22.3 / ha 25.8 / ig 30.5 vs ~66-100%+ zero-shot).
This tier serves the model through the platform's standing STTInterface seam
behind RouterSTT — the same decode contract as FasterWhisperSTT
(SPEC-W70/W71: beam_size=1, temperature=0.0, condition_on_previous_text=False,
vad_filter=False; short audio -> "").

The model runs from a LOCAL CTranslate2 directory (env ``NAIJAVOX_MODEL_DIR``)
provisioned by ``scripts/fetch-naijavox.sh`` (sha256-verified). The directory
carries the CT2 files (model.bin/config.json/vocabulary.json) PLUS NaijaVox's
extended ``tokenizer.json`` — without it faster-whisper falls back to the
stock whisper tokenizer and the custom tokens cannot resolve.

faster-whisper 1.0 note: ``WhisperModel.transcribe(language=...)`` validates
against the stock whisper language table, which has no ig/pcm. This module
installs a small Tokenizer subclass (``install_tokenizer_patch``) that accepts
exactly those two codes and resolves their ids via ``token_to_id`` on the
model's own tokenizer.json — fail-closed when a token is absent. Detection
honesty: whisper's language head cannot emit ig/pcm, so auto-detection only
returns native codes; the router forces the caller's language for the
Nigerian set. Fail-closed everywhere else too: missing directory, unreadable
vocabulary, missing tokenizer.json, or an id mismatch between tokenizer.json
and vocabulary.json is a boot-time ``NaijaVoxModelError`` — never a silent
fallthrough to English.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import numpy as np

from ..logging import get_logger
from ..multilang import normalize_language

log = get_logger("stt.naijavox")


class NaijaVoxModelError(RuntimeError):
    """Model dir / vocabulary / tokenizer is unusable — fail-closed boot error."""


class UnsupportedLanguageError(ValueError):
    """Language outside the NaijaVox supported set (defense in depth)."""


#: Languages this tier actually serves. Nigerian-accented English stays on the
#: default tier this wave (SPEC-W121 §1).
SUPPORTED_LANGUAGES = frozenset({"ha", "yo", "ig", "pcm"})

#: Custom codes NaijaVox adds to the whisper language table.
_EXTRA_CODES = ("ig", "pcm")

#: Decode-prior map, MEASURED in W121 (ml/asr-ng/BENCHMARKS.md): the
#: community int8 conversion's <|ig|> token path is degenerate — a forced-ig
#: decode loops unboundedly (a single clip burned 33 CPU-min without
#: terminating; max_new_tokens did not bound it) — while the SAME model
#: transcribes Igbo audio at 19.0% WER with the en prior (yo prior: 24.7%,
#: ha: 60.1%). pcm's custom token works (6.2% WER, identical to the en
#: prior), so only ig is remapped. The map is a decode prior only: routing,
#: detection bookkeeping, and the registry still speak "ig". When a fixed
#: CT2 conversion lands, re-run ml/asr-ng/eval_naijavox.py and revisit.
DEFAULT_TOKEN_MAP: dict[str, str] = {"ig": "en"}

#: Custom tokens added by the NaijaVox fine-tune; ids are resolved from the
#: model directory's vocabulary.json at load, never hard-coded.
_CUSTOM_TOKENS = {"ig": "<|ig|>", "pcm": "<|pcm|>"}


def load_vocabulary_tokens(model_dir: str) -> dict[str, int]:
    """Resolve custom-token ids from ``<model_dir>/vocabulary.json``.

    Returns e.g. ``{"<|ig|>": 51866, "<|pcm|>": 51867}``. Raises
    NaijaVoxModelError when the file is missing/unreadable, has an unexpected
    shape, or lacks a required token — fail-closed (SPEC-W121 truth #6).
    """
    path = os.path.join(model_dir, "vocabulary.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        raise NaijaVoxModelError(
            f"naijavox vocabulary unreadable: {path} ({exc})"
        ) from exc
    # CTranslate2 vocabulary.json is either a flat list (index == token id) or
    # a {token: id} mapping; accept both, validate contents.
    if isinstance(raw, list):
        index = {tok: i for i, tok in enumerate(raw)}
    elif isinstance(raw, dict):
        index = raw
    else:
        raise NaijaVoxModelError(
            f"naijavox vocabulary has unexpected shape: {type(raw).__name__}"
        )
    out: dict[str, int] = {}
    missing: list[str] = []
    for token in _CUSTOM_TOKENS.values():
        tid = index.get(token)
        if isinstance(tid, int):
            out[token] = tid
        else:
            missing.append(token)
    if missing:
        raise NaijaVoxModelError(
            "naijavox vocabulary lacks custom token(s): " + ", ".join(missing)
        )
    return out


def install_tokenizer_patch() -> None:
    """Permit NaijaVox's custom <|ig|>/<|pcm|> codes on ``language=``.

    faster-whisper's Tokenizer validates the language code against the stock
    whisper table; NaijaVox extends that table by two. The patch replaces the
    module-level Tokenizer symbol with a subclass that handles exactly those
    two codes (ids resolved via token_to_id on the model's extended
    tokenizer.json — None is a fail-closed boot error) and defers everything
    else to the stock implementation. Idempotent.
    """
    import faster_whisper.transcribe as fw_transcribe

    if getattr(fw_transcribe.Tokenizer, "_naijavox_patched", False):
        return
    base = fw_transcribe.Tokenizer

    class NaijaTokenizer(base):  # type: ignore[misc]
        _naijavox_patched = True

        def __init__(self, tokenizer, multilingual, task=None, language=None):
            if multilingual and language in _EXTRA_CODES:
                import faster_whisper.tokenizer as fw_tok

                if task not in fw_tok._TASKS:
                    raise ValueError(
                        "'%s' is not a valid task (accepted tasks: %s)"
                        % (task, ", ".join(fw_tok._TASKS))
                    )
                self.tokenizer = tokenizer
                self.task = tokenizer.token_to_id("<|%s|>" % task)
                self.language = tokenizer.token_to_id("<|%s|>" % language)
                self.language_code = language
                if self.language is None or self.task is None:
                    raise NaijaVoxModelError(
                        f"tokenizer.json lacks the NaijaVox <|{language}|> token"
                    )
            else:
                super().__init__(
                    tokenizer, multilingual, task=task, language=language
                )

    fw_transcribe.Tokenizer = NaijaTokenizer
    log.info("naijavox tokenizer patch installed", extra_codes=list(_EXTRA_CODES))


def verify_language_tokens(model: Any, expected: dict[str, int]) -> None:
    """Post-load invariant: every supported language resolves to the id the
    CT2 vocabulary declares (strict equality for the custom codes — a
    tokenizer.json/vocabulary.json mismatch means a silently wrong SOT
    sequence, so it is a boot error, not a warning)."""
    import faster_whisper.transcribe as fw_transcribe

    hf_tokenizer = getattr(model, "hf_tokenizer", None)
    if hf_tokenizer is None or not hasattr(hf_tokenizer, "token_to_id"):
        raise NaijaVoxModelError(
            "faster-whisper model exposes no hf_tokenizer with token_to_id"
        )
    tok_cls = fw_transcribe.Tokenizer
    for code in sorted(SUPPORTED_LANGUAGES):
        tok = tok_cls(hf_tokenizer, True, task="transcribe", language=code)
        if not isinstance(tok.language, int):
            raise NaijaVoxModelError(
                f"language token for '{code}' did not resolve — refusing to "
                "serve a silently wrong decode"
            )
        if code in _EXTRA_CODES and tok.language != expected[_CUSTOM_TOKENS[code]]:
            raise NaijaVoxModelError(
                f"tokenizer.json id for '{code}' ({tok.language}) != "
                f"vocabulary.json id ({expected[_CUSTOM_TOKENS[code]]}) — "
                "artifact set is inconsistent, refusing to boot"
            )


class NaijaVoxSTT:
    """STTInterface over a local NaijaVox CT2 model (faster-whisper)."""

    def __init__(
        self,
        model_dir: str,
        *,
        device: str = "auto",
        compute_type: str = "int8",
        cpu_threads: int = 0,
        num_workers: int = 1,
        token_map: dict[str, str] | None = None,
    ) -> None:
        self._model_dir = (model_dir or "").strip()
        self._device = device
        self._compute_type = compute_type
        self._cpu_threads = cpu_threads
        self._num_workers = num_workers
        # Decode-prior map (DEFAULT_TOKEN_MAP rationale is measured, see
        # above); values must be codes faster-whisper accepts natively.
        self._token_map = dict(DEFAULT_TOKEN_MAP if token_map is None else token_map)
        self._model: Any = None
        self._lock = asyncio.Lock()
        # Custom token ids resolved from vocabulary.json at load (never
        # hard-coded) — kept for verification and tests.
        self._custom_token_ids: dict[str, int] = {}
        # Set from the forced language or native detection (ig/pcm can never
        # be auto-detected — see module docstring).
        self.last_detected_language: str | None = None

    # -- loading ---------------------------------------------------------

    def _load_sync(self):
        if not self._model_dir or not os.path.isdir(self._model_dir):
            raise NaijaVoxModelError(
                f"NAIJAVOX_MODEL_DIR is not a directory: {self._model_dir!r}"
            )
        for needed in ("model.bin", "config.json", "vocabulary.json", "tokenizer.json"):
            if not os.path.isfile(os.path.join(self._model_dir, needed)):
                raise NaijaVoxModelError(
                    f"naijavox model dir lacks {needed} — run "
                    "scripts/fetch-naijavox.sh (fail-closed)"
                )
        # Vocabulary first: without the custom tokens there is no ig/pcm
        # support, and loading a 1.5GB model before failing would be worse.
        token_ids = load_vocabulary_tokens(self._model_dir)
        from faster_whisper import WhisperModel  # deferred: heavy, optional

        device = self._device
        if device == "auto":
            try:
                import ctranslate2

                device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
            except Exception:  # noqa: BLE001
                device = "cpu"
        log.info(
            "loading naijavox model",
            dir=self._model_dir,
            device=device,
            compute_type=self._compute_type,
        )
        install_tokenizer_patch()
        model = WhisperModel(
            self._model_dir,
            device=device,
            compute_type=self._compute_type,
            cpu_threads=self._cpu_threads,
            num_workers=self._num_workers,
        )
        verify_language_tokens(model, token_ids)
        self._custom_token_ids = token_ids
        log.info("naijavox model ready", custom_tokens=dict(token_ids))
        return model

    async def _ensure_model(self):
        if self._model is not None:
            return self._model
        async with self._lock:
            if self._model is None:
                self._model = await asyncio.to_thread(self._load_sync)
        return self._model

    def preload_sync(self) -> None:
        """Eagerly load the model (worker prewarm hook runs synchronously)."""
        if self._model is None:
            self._model = self._load_sync()

    async def preload(self) -> None:
        await self._ensure_model()

    # -- decode ----------------------------------------------------------

    @staticmethod
    def _pcm_to_float32(pcm_s16le: bytes, sample_rate: int, channels: int) -> np.ndarray:
        audio = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        if sample_rate != 16000:
            ratio = 16000 / sample_rate
            x_old = np.arange(len(audio))
            x_new = np.arange(0, len(audio) - 1, 1 / ratio)
            audio = np.interp(x_new, x_old, audio).astype(np.float32)
        return audio

    async def transcribe_pcm(
        self,
        pcm_s16le: bytes,
        *,
        sample_rate: int,
        channels: int = 1,
        language: str | None = None,
        initial_prompt: str | None = None,
    ) -> str:
        effective = normalize_language(language)
        if effective is not None and effective not in SUPPORTED_LANGUAGES:
            # Defense in depth: the router only sends the Nigerian set here.
            raise UnsupportedLanguageError(
                f"naijavox tier serves {sorted(SUPPORTED_LANGUAGES)}, got {effective!r}"
            )
        model = await self._ensure_model()
        audio = self._pcm_to_float32(pcm_s16le, sample_rate, channels)
        if len(audio) < 1600:  # < 100 ms — same contract as FasterWhisperSTT
            return ""
        # Decode prior: measured token_map (ig -> en on this artifact; see
        # DEFAULT_TOKEN_MAP). The CALLER's language is unchanged — routing,
        # detection bookkeeping and billing still see "ig".
        forced = self._token_map.get(effective, effective) if effective else None

        def _run() -> str:
            extra_kwargs = {"initial_prompt": initial_prompt} if initial_prompt else {}
            segments, info = model.transcribe(
                audio,
                language=forced,
                beam_size=1,
                temperature=0.0,
                condition_on_previous_text=False,
                vad_filter=False,
                # SPEC-W121 measured loop fix: this artifact can hallucinate
                # micro-timestamp advances and loop unboundedly on greedy
                # decode (measured: 6/25 pcm test clips, all ig clips via the
                # broken custom token). Timestamps are suppressed — decode
                # work per window is capped by construction; the platform
                # uses text only (vad_filter=False, no timestamp consumers).
                without_timestamps=True,
                **extra_kwargs,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text).strip()
            detected = getattr(info, "language", None)
            # Honest detection bookkeeping: forced language wins; otherwise
            # record the native detection (never ig/pcm — see module docs).
            self.last_detected_language = effective or detected
            return text

        return await asyncio.to_thread(_run)
