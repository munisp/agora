"""FastAPI control plane (port 7006, SPEC §11).

- GET  /healthz
- POST /voice/session {site_slug} -> LiveKit access token (livekit backend)
         or ElevenLabs signed URL (elevenlabs backend).
         SPEC-W45 K15(a): the room is PER-SESSION unique
         (site-{slug}-{uuid4hex}) and the grant is scoped to that room
         only — no shared "party line" room (OOS-01).
- POST /voice/chat {site_slug, message, conversation_id?, session_secret?}
         -> text-in/text-out through the same tool layer (no audio).
         SPEC-W45 K15(b): resume requires session_secret (returned at
         creation); conversation_id alone starts a FRESH session.
         SPEC-W45 K15(c): channel_identity (provider-verified, e.g.
         WhatsApp wa_id) is pinned as the verified caller phone ONLY when
         the request carries a valid X-Internal-Token (in-cluster callers;
         the gateway strips client-supplied tokens).
- POST /voice/elevenlabs/tools -> ElevenLabs tool webhook passthrough
         (mounted only when AGENT_BACKEND=elevenlabs)
- GET  /voice/voices -> aggregated TTS provider/voice catalog (SPEC-W10)
- POST /voice/tts-preview {text, language?, provider?, voice?} -> audio/wav
         through the same FallbackTTS chain (SPEC-W10)
- WS   /v1/stt/stream?conversation_id=... -> streaming STT (SPEC-W48-C):
         client streams 16kHz mono PCM16 frames; server emits
         {type:"interim", text, ts} per hop and
         {type:"final", text, start_ts, end_ts} on silence endpointing.
         Auth: same K15(b) session-secret mechanism as /voice/chat — the
         X-Session-Secret header (or session_secret query param) must match
         the named session; unauthenticated upgrades are rejected
         (fail-closed, close 1008 before accept). Input bounded at
         STT_STREAM_MAX_BUFFER_S (8s default) of undrained audio; overflow
         closes with 1008 + reason. Capabilities declared by this endpoint:
         streaming=True, interim_results=True (the LiveKit batch bridge
         keeps streaming=False).
- POST /voice-admin/voices/enroll {name, sample_base64, tenant} -> {voice_id}
         SPEC-W45 K15(d) + verifier F-2: XTTS brand-voice enrollment moved
         off the public /voice/* prefix; guarded by _require_admin_access —
         EITHER X-Internal-Token == VOICE_ADMIN_INTERNAL_TOKEN (service-to-
         service; fail-closed 503 unset / 401 wrong) OR the gateway-injected
         X-User-Roles carrying staff|admin|platform-admin (human path via
         the APISIX api-voice-admin route: OIDC + staff role gate + K1
         header injection). CODER-F removes the public route and adds the
         jwt-auth APISIX /api/voice-admin/* route for staff.
- POST /voice-admin/escalations/{conversation_id}/staff-token -> {room, token}
         SPEC-W45 K15(e): on-demand staff join token for an escalation
         room — replaces publishing the token on the events topic.
         Same _require_admin_access dual guard as enrollment (F-2: the
         admin-web bookings-client reaches it via the gateway too).
- GET  /metrics -> Prometheus text exposition (voice_* inference series)
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import re
import time
import uuid
from datetime import timedelta
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import call_language, metrics, outbound, outbound_script, sip, verification
from . import visitor as visitor_mod
from .visitor import Visitor
from .avatar import PROVIDER_NONE, create_provider, resolve_provider_name
from .chat import ChatService
from .chat_end import ChatEndTracker
from .config import Settings, load_settings
from .dapr_client import DaprClient
from .elevenlabs_adapter import ElevenLabsBackend
from .escalation import LiveKitEscalation, escalation_room_name
from .livekit_worker import ROOM_PREFIX
from .logging import configure_logging, get_logger
from .multilang import resolve_tts_voice
from .pipeline.llm import build_llm
from .pipeline.stt import FasterWhisperSTT, STTInterface
from .pipeline.stt_stream import (
    STREAMING_STT_CAPABILITIES,
    BackpressureError,
    StreamingSTTEngine,
)
from . import documents, tenant_context
from .session_state import DaprSessionStore, SessionStore, store_get
from .ice import IceServerSource
from .transcripts import TranscriptRecorder
from .tts_providers.base import voice_tenant
from .tts_providers.chain import build_fallback_tts

log = get_logger("control-plane")


class SessionRequest(BaseModel):
    site_slug: str = Field(min_length=1)
    participant_name: str | None = None
    # Language the caller chose on the call page (app/call_language.py); unknown or not offered = English.
    language: str | None = None
    # 2026-11-21: the pre-call form (app/visitor.py); rides the caller's token metadata to the worker.
    visitor: Visitor | None = None


CHAT_ERROR_REPLY = "Sorry, something went wrong on my side. Could you send that again in a moment?"


class ChatRequest(BaseModel):
    site_slug: str = Field(min_length=1)
    message: str = Field(min_length=1)
    conversation_id: str | None = None
    # SPEC-W45 K15(b): resume credential issued at session creation
    # (returned as `session_secret` in every chat response). A
    # conversation_id presented WITHOUT the matching secret NEVER resumes
    # confirmed/verified phone, history or escalation state — the server
    # starts a fresh session instead. SPEC-W47: the credential is also
    # accepted via the X-Session-Secret request header (web widget resume;
    # the body field wins when both are present).
    session_secret: str | None = None
    # 2026-11-21: the pre-chat form (name/phone/email, self-reported; app/visitor.py).
    visitor: Visitor | None = None
    # 2027-01-01: upload job ids of files the visitor shared before the chat had a conversation (app/documents.py
    # adopt_jobs attaches them to this conversation).
    document_jobs: list[str] = Field(default_factory=list, max_length=10)
    # SPEC-W3 §3: stream=true switches the response to text/event-stream.
    stream: bool = False
    # Wave 5 #8 A/B prompt testing: candidate persona for eval/ab_test.py.
    # Honored ONLY when EVAL_PERSONA_OVERRIDE=true on the server (off by
    # default — on a public endpoint this would be a prompt-injection hole).
    persona_override: str | None = None
    # SPEC-W6 Part A: omnichannel inbound — which channel the message
    # arrived on ("web" default for existing callers; "whatsapp"/"telegram"
    # from the messaging-gateway bridge). Additive only; threaded into
    # session metadata + turn logging, no behavioral change.
    channel: str = "web"
    # SPEC-W45 K15(c): provider-verified channel identity (WhatsApp wa_id).
    # Honored ONLY when the request also carries a valid X-Internal-Token
    # (in-cluster messaging-gateway bridge; APISIX strips client-supplied
    # tokens) AND channel names a provider-verified source. Otherwise
    # silently ignored — the caller faces the normal OTP gate.
    channel_identity: str | None = None
    # 2026-11-24: the sender's display name on a provider-verified channel (WhatsApp profile name, e-mail From
    # name); honored only together with a pinned channel_identity (internal token), like channel_identity.
    contact_name: str | None = Field(default=None, max_length=120)


class TtsPreviewRequest(BaseModel):
    """SPEC-W10: admin voice preview through the FallbackTTS chain."""

    text: str = Field(min_length=1)
    language: str | None = None
    provider: str | None = None
    voice: str | None = None  # may be provider-qualified ("mms:pcm")


class VoiceEnrollRequest(BaseModel):
    """SPEC-W10: XTTS brand-voice enrollment (admin path; consent gate lives
    in the admin UI — see docs/voices.md)."""

    name: str = Field(min_length=1)
    sample_base64: str = Field(min_length=1)
    tenant: str = Field(min_length=1)


class OutboundCallRequest(BaseModel):
    """SPEC-W101 C3: place an outbound PSTN call (internal callers only)."""

    site_slug: str = Field(min_length=1, max_length=64)
    phone_number: str = Field(min_length=2, max_length=32)
    # 2026-11-22 (app/outbound_script.py): why we are calling and what to say. All optional; without a purpose the
    # receptionist introduces itself and asks how it can help.
    purpose: Literal["confirm_appointment", "waitlist_offer", "no_show_rebook", "callback"] | None = None
    contact_name: str | None = Field(default=None, max_length=120)
    context: dict[str, str] = Field(default_factory=dict, max_length=8)
    # 2026-11-22: ring the business's browser "demo phone" (/app/<slug>/demo-phone) instead of dialing out — for demos
    # without a carrier. Honoured on POST /voice-admin/calls only.
    demo_phone: bool = False


class WhatsAppSendRequest(BaseModel):
    """2026-11-22: the dashboard's "WhatsApp reminder" button (separate from the call buttons)."""

    site_slug: str = Field(min_length=1, max_length=64)
    to: str = Field(min_length=5, max_length=32)
    kind: Literal["reminder", "confirmation"] = "reminder"
    contact_name: str | None = Field(default=None, max_length=120)
    offering: str = Field(min_length=1, max_length=120)
    team_member: str | None = Field(default=None, max_length=80)
    when: str = Field(min_length=1, max_length=80)


class DemoPhoneAction(BaseModel):
    call_id: str = Field(min_length=8, max_length=64)
    # Answer only: the WhatsApp number confirmations go to (the person demoing, not the contributor on the booking).
    whatsapp: str | None = Field(default=None, max_length=32)


class VoiceSessionResponse(BaseModel):
    backend: str
    room: str | None = None
    url: str | None = None
    token: str | None = None
    signed_url: str | None = None
    # SPEC-W9 Part A (additive): avatar presence for this session, e.g.
    # {"provider": "tavus", "status": "joining"}. None when AVATAR_PROVIDER
    # is `none` (default) — the client renders audio-only in that case.
    avatar: dict | None = None
    # RTCIceServer list (STUN/TURN) for the browser's rtcConfig; None = client defaults.
    ice_servers: list[dict] | None = None


def create_app(
    settings: Settings | None = None,
    *,
    stt_stream_recognizer: STTInterface | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    configure_logging(settings.log_level)

    # SPEC-W46 P-02: booking invokes go direct (compose service address,
    # daprd fallback on transport failure) — one hop instead of two on
    # every tenant-context fetch, availability check and booking lookup.
    dapr = DaprClient(
        settings.dapr_base_url,
        settings.http_timeout_s,
        direct_bases={settings.booking_app_id: settings.booking_base_url},
    )
    # SPEC-W97 G8: session/history persistence backend — "memory" (default,
    # dev-grade in-process) or "dapr" (DaprSessionStore through the
    # `statestore` Redis component; sessions + chat history survive
    # restarts, fail-open on state-store errors).
    sessions = (
        DaprSessionStore(
            dapr,
            store_name=settings.session_state_store,
            ttl_s=settings.session_ttl_s,
        )
        if settings.session_store_backend == "dapr"
        else SessionStore(ttl_s=settings.session_ttl_s)
    )
    # SPEC-W48-C: recognizer for the /v1/stt/stream WebSocket endpoint,
    # behind the STTInterface seam (app/pipeline/stt.py). Default is the
    # real in-process faster-whisper impl (lazy model load, same settings
    # as the batch path); tests inject a stub recognizer through the same
    # interface — no mocks on the production path.
    if stt_stream_recognizer is None:
        stt_stream_recognizer = FasterWhisperSTT(
            model_size=settings.whisper_model,
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
        )
    # Primary LLM endpoint + optional circuit-broken fallback chain
    # (LLM_FALLBACK_* envs, VOICE-SCALING §3).
    llm = build_llm(settings)
    # 2026-11-24: text conversations end after CHAT_END_IDLE_S quiet seconds (0 = never) and reach the CRM like calls.
    chat_end = (ChatEndTracker(dapr=dapr, settings=settings, idle_s=settings.chat_end_idle_s)
                if settings.chat_end_idle_s > 0 else None)
    chat_service = ChatService(settings=settings, dapr=dapr, llm=llm, sessions=sessions,
                               transcripts=TranscriptRecorder(settings.conversation_url), chat_end=chat_end)
    # SPEC-W10 Part A: TTS provider fallback chain (default "piper" =
    # pre-W10 behavior). Backs the /voice/voices, /voice/tts-preview and
    # /voice/voices/enroll endpoints below.
    tts_chain = build_fallback_tts(settings)
    ice_source = IceServerSource(settings.cf_turn_key_id, settings.cf_turn_api_token)
    elevenlabs = (
        ElevenLabsBackend(settings=settings, dapr=dapr, sessions=sessions)
        if settings.agent_backend == "elevenlabs"
        else None
    )

    app = FastAPI(title="OpenDesk voice-agent-runtime", version="0.1.0")
    # Exposed for in-process tests/embedding (K15(b) session credentials for
    # /v1/stt/stream auth are minted here); not part of the HTTP surface.
    app.state.session_store = sessions

    # SPEC-W115 C5: caller document intake (web chat attachments + voice
    # mid-call share links). Tenant resolution reuses the cached
    # tenant-context fetch (site_slug -> tenant uuid); the endpoints
    # fail closed (503) when OCR_SERVICE_URL / OCR_INTERNAL_TOKEN are
    # unset — see app/documents.py.
    async def _document_tenant_resolver(site_slug: str) -> str:
        ctx = await tenant_context.fetch_tenant_context(dapr, settings, site_slug)
        return ctx.tenant_id

    documents.wire_document_routes(
        app,
        settings=settings,
        sessions=sessions,
        tenant_resolver=_document_tenant_resolver,
    )
    chat_service.document_jobs = getattr(app.state, "document_jobs", None)

    if chat_end is not None:

        @app.on_event("startup")
        async def _start_chat_end() -> None:
            chat_end.start()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        if chat_end is not None:
            await chat_end.stop()
        await dapr.aclose()
        await tts_chain.aclose()
        if elevenlabs is not None:
            await elevenlabs.aclose()

    if elevenlabs is not None:

        @app.on_event("startup")
        async def _sync_elevenlabs_dtmf() -> None:
            """SPEC-W93: converge the hosted agent's native DTMF input
            settings with our config. BEST-EFFORT: voice must keep working
            when the ElevenLabs control plane is unreachable, so any
            failure is a warning, never a startup abort."""
            try:
                result = await elevenlabs.sync_dtmf_input()
                log.info("elevenlabs dtmf provisioning", status=result.get("status"))
            except Exception as exc:  # noqa: BLE001
                log.warning("elevenlabs dtmf provisioning failed", error=str(exc)[:200])

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "voice-agent-runtime",
            "backend": settings.agent_backend,
        }

    @app.get("/metrics")
    async def prometheus_metrics() -> PlainTextResponse:
        """Hand-rolled Prometheus text exposition (VOICE-SCALING §3)."""
        return PlainTextResponse(
            metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8"
        )

    @app.post("/voice/session", response_model=VoiceSessionResponse)
    async def create_voice_session(req: SessionRequest) -> VoiceSessionResponse:
        if settings.agent_backend == "elevenlabs":
            assert elevenlabs is not None
            try:
                payload = await elevenlabs.get_signed_url()
            except Exception as exc:  # noqa: BLE001
                log.warning("elevenlabs signed url failed", error=str(exc))
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return VoiceSessionResponse(
                backend="elevenlabs", signed_url=payload.get("signed_url")
            )

        # LiveKit backend: mint an access token for a PER-SESSION unique
        # room `site-{slug}-{uuid4hex}` (K15(a)/OOS-01: the legacy shared
        # `site-{slug}` room let any token holder join and eavesdrop on
        # every concurrent caller of the same tenant — a "party line").
        # The grant is scoped to exactly this room (no room_list/admin,
        # no wildcard) so a leaked token cannot roam other tenants' rooms.
        from livekit import api as lk_api

        room = f"{ROOM_PREFIX}{req.site_slug}-{uuid.uuid4().hex}"
        identity = f"web-{uuid.uuid4().hex[:8]}"
        # The worker reads the caller's chosen language from their participant metadata.
        caller_language = (
            call_language.normalize(req.language, settings.call_languages) if settings.naija_speech_url else ""
        )
        token = (
            lk_api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
            .with_identity(identity)
            .with_name(req.participant_name or "Caller")
            .with_grants(
                lk_api.VideoGrants(
                    room_join=True,
                    room=room,
                    can_publish=True,
                    can_subscribe=True,
                )
            )
            .with_ttl(timedelta(minutes=30))
        )
        metadata = visitor_mod.token_metadata(caller_language, req.visitor)
        if metadata:
            token = token.with_metadata(metadata)
        token = token.to_jwt()
        log.info("livekit session token minted", room=room, identity=identity, language=caller_language or "en")

        # SPEC-W9 Part A: optional avatar presence. Fire-and-forget — the
        # provider join is a background task; misconfiguration is reported
        # synchronously via check_ready, everything else degrades in the
        # background (warning log, audio-only session). Never blocks or
        # fails session creation.
        avatar_payload: dict | None = None
        provider_name = resolve_provider_name(settings, tenant_ctx=None)
        provider = (
            create_provider(provider_name, settings)
            if provider_name != PROVIDER_NONE
            else None
        )
        if provider is not None:
            not_ready = provider.check_ready()
            if not_ready:
                log.warning(
                    "avatar provider not ready", provider=provider_name, detail=not_ready
                )
                avatar_payload = {
                    "provider": provider_name,
                    "status": "unavailable",
                    "detail": not_ready,
                }
            else:
                asyncio.create_task(provider.join_room(room, tenant_ctx=None))
                avatar_payload = {"provider": provider_name, "status": "joining"}

        return VoiceSessionResponse(
            backend="livekit",
            room=room,
            url=settings.livekit_public_url or settings.livekit_url,
            token=token,
            avatar=avatar_payload,
            ice_servers=await ice_source.get(),
        )

    # SPEC-W45 K15(c): channels whose provider cryptographically verifies
    # the sender identity (WhatsApp wa_id via the messaging-gateway).
    PROVIDER_VERIFIED_CHANNELS = frozenset({"whatsapp", "telegram", "email"})

    def _valid_internal_token(request: Request) -> bool:
        """Constant-time check against VOICE_ADMIN_INTERNAL_TOKEN. False
        when unset (fail closed) — never raises; used for soft authorization
        (channel-identity pinning) where the public path must keep working."""
        token = settings.voice_admin_internal_token
        if not token:
            return False
        supplied = request.headers.get("X-Internal-Token", "")
        return bool(supplied) and hmac.compare_digest(supplied, token)

    # SPEC-W45 K15(d)/(e) + verifier F-2: staff-grade realm roles accepted
    # on the gateway human path (APISIX api-voice-admin route: OIDC
    # bearer_only + staff|admin|platform-admin role gate + SPEC-W44 K1
    # injection of X-User-Roles from the verified JWT).
    ADMIN_GATEWAY_ROLES = frozenset({"staff", "admin", "platform-admin"})

    def _gateway_admin_role_present(request: Request) -> bool:
        """True when the gateway-injected X-User-Roles header carries a
        staff-grade role.

        TRUST BOUNDARY (F-2, R1-adjacent residual — read before reusing):
        this header is trusted ONLY because the APISIX boundary makes it
        unspoofable by clients: global rule 1 strips any client-supplied
        x-user-roles before route plugins run, and the api-voice-admin
        route re-injects the claim-derived value after OIDC verification.
        An IN-CLUSTER caller that reaches this service directly (bypassing
        the gateway) could still spoof X-User-Roles absent a networkPolicy
        pinning ingress to APISIX — that residual is accepted for the
        human path; the X-Internal-Token path below remains the strong
        path for service-to-service calls."""
        raw = request.headers.get("X-User-Roles", "")
        roles = {r.strip().lower() for r in raw.split(",") if r.strip()}
        return bool(roles & ADMIN_GATEWAY_ROLES)

    TENANT_ADMIN_ROLES = frozenset({"owner", "admin"})

    def _caller_roles(request: Request) -> set[str]:
        raw = request.headers.get("X-User-Roles", "")
        return {r.strip().lower() for r in raw.split(",") if r.strip()}

    def _caller_tenant(request: Request) -> str | None:
        """The business this request acts for, from the gateway-verified token: the X-Tenant-Slug the page names must
        be one of the caller's X-Tenant-Slugs (re-injected by APISIX after OIDC; client copies are stripped). Agency
        staff may name any business. One business on the token and none named: that one. Otherwise None."""
        wanted = (request.headers.get("X-Tenant-Slug") or request.query_params.get("tenant") or "").strip().lower()
        mine = [t.strip().lower() for t in request.headers.get("X-Tenant-Slugs", "").split(",") if t.strip()]
        if wanted:
            if wanted in mine or _caller_roles(request) & ADMIN_GATEWAY_ROLES:
                return wanted
            return None
        return mine[0] if len(mine) == 1 else None

    def _require_admin_access(request: Request) -> None:
        """Hard guard for /voice-admin/* (K15(d)/(e); verifier F-2 fix).

        EITHER path authorizes:
        (1) X-Internal-Token == VOICE_ADMIN_INTERNAL_TOKEN — the
            service-to-service path (e.g. messaging-gateway), constant-time
            compare. Fail-closed 503 when the env is UNSET and no other
            auth applies (the 503 only fires on the token path; a valid
            gateway role never depends on the token being configured).
        (2) X-User-Roles containing staff|admin|platform-admin — the human
            path via the APISIX api-voice-admin route (OIDC + staff role
            gate + K1 header injection; admin-web voices-client /
            bookings-client call through the gateway). See
            _gateway_admin_role_present for the trust-boundary caveat.
        401 when neither path authorizes. (F-2 root cause: APISIX strips
        client X-Internal-Token and injects nothing in its place, so a
        token-only guard 401'd EVERY gateway-authenticated staff call.)
        """
        if _gateway_admin_role_present(request):
            return
        if not settings.voice_admin_internal_token:
            log.error(
                "voice-admin route hit but VOICE_ADMIN_INTERNAL_TOKEN is "
                "unset (fail closed)"
            )
            raise HTTPException(
                status_code=503,
                detail="voice admin not configured (VOICE_ADMIN_INTERNAL_TOKEN unset)",
            )
        supplied = request.headers.get("X-Internal-Token", "")
        if not supplied or not hmac.compare_digest(
            supplied, settings.voice_admin_internal_token
        ):
            raise HTTPException(
                status_code=401,
                detail="admin access required (X-Internal-Token or staff gateway role)",
            )

    # SPEC-W101 C2/C3: POST /v1/calls — dial OUT over the LiveKit SIP
    # outbound trunk. Internal service-to-service endpoint (campaigns,
    # ops tooling): the gateway never routes it (no APISIX change), so the
    # X-Internal-Token path is the ONLY authorization — same fail-closed
    # posture as the voice-admin token path. Every dial is paced through
    # the token bucket BEFORE the carrier sees a call start (CPS is the
    # binding constraint; R1).
    outbound_pacer = outbound.OutboundPacer(cps=settings.outbound_cps)
    app.state.outbound_pacer = outbound_pacer

    @app.post("/v1/calls")
    async def place_outbound_call_endpoint(
        req: OutboundCallRequest, request: Request
    ) -> dict[str, Any]:
        if not settings.voice_admin_internal_token:
            log.error(
                "/v1/calls hit but VOICE_ADMIN_INTERNAL_TOKEN is unset (fail closed)"
            )
            raise HTTPException(
                status_code=503,
                detail="outbound calls not configured (VOICE_ADMIN_INTERNAL_TOKEN unset)",
            )
        supplied = request.headers.get("X-Internal-Token", "")
        if not supplied or not hmac.compare_digest(
            supplied, settings.voice_admin_internal_token
        ):
            raise HTTPException(status_code=401, detail="internal token required")
        await outbound_pacer.acquire()
        try:
            call = await outbound.place_outbound_call(
                settings, req.site_slug, req.phone_number,
                purpose=req.purpose, contact_name=req.contact_name, context=req.context,
            )
        except outbound.OutboundError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return {
            "room": call.room,
            "call_id": call.call_id,
            "status": "dialing",
            "site_slug": call.site_slug,
            "phone_number": call.phone_number,
            "purpose": req.purpose or "general",
        }

    @app.get("/voice/chat/staff-messages")
    async def voice_chat_staff_messages(conversation_id: str, request: Request, after: int = 0) -> Any:
        """2026-11-23: replies a person sent from the human inbox (Chatwoot) to this web chat; the widget polls it
        while a handoff is active. Same resume credential as the chat itself (X-Session-Secret)."""
        return await chat_service.staff_messages(conversation_id, request.headers.get("X-Session-Secret"), after)

    @app.post("/voice/chat")
    async def voice_chat(req: ChatRequest, request: Request) -> Any:
        # SPEC-W47 (K15(b), UIMOB-04 service side): the web widget may carry
        # the resume credential in the X-Session-Secret HEADER instead of the
        # JSON body — accept both (body wins when both are present). This is
        # purely additive: SessionStore.get_or_create still enforces the
        # constant-time match, and a missing/wrong secret still spawns a
        # fresh unverified session (no resume, no state leak).
        session_secret = (
            req.session_secret
            or request.headers.get("X-Session-Secret")
            or None
        )
        # K15(c): pin the provider-verified channel identity (wa_id) as the
        # session's verified phone — but ONLY for an internal-token-
        # authorized in-cluster caller on a provider-verified channel. A
        # public web caller cannot forge it (APISIX strips client-supplied
        # X-Internal-Token, and the value is ignored without a match).
        pin: str | None = None
        if (
            req.channel_identity
            and req.channel in PROVIDER_VERIFIED_CHANNELS
            and _valid_internal_token(request)
        ):
            # SPEC-W88: the pin is the CANONICAL session identity form
            # ("+"-prefixed E.164 via verification.canonical_e164) — the
            # WhatsApp wa_id (digits, no "+") and the telegram/SIP
            # "+"-forms converge to one form, so verified_phone compares
            # and booking-side contact resolution are form-independent.
            # Non-conforming identities pin NOTHING (supersedes the W85
            # leniency; both production gateway paths conform).
            if req.channel == "email":
                # 2026-11-24: the email channel pins the sender's address (lower-cased), not a phone.
                addr = req.channel_identity.strip().lower()
                pin = addr if "@" in addr and " " not in addr and len(addr) <= 254 else None
            else:
                pin = verification.canonical_e164(req.channel_identity) or None
            if pin is None:
                log.warning(
                    "channel_identity present but not E.164-conforming; ignoring",
                    channel=req.channel,
                )
        # SPEC-W3 §3 SSE streaming chat: stream=true answers with
        # text/event-stream frames `data: {"delta": "..."}` per LLM chunk
        # (through the same tool layer) and a terminal
        # `data: {"done": true, ...}` frame. The buffered path is unchanged.
        if req.stream:

            async def event_source():
                try:
                    async for event in chat_service.handle_message_stream(
                        site_slug=req.site_slug,
                        message=req.message,
                        conversation_id=req.conversation_id,
                        session_secret=session_secret,
                        visitor=req.visitor,
                        document_jobs=req.document_jobs,
                    ):
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                except Exception as exc:  # noqa: BLE001
                    log.warning("chat stream failed", site_slug=req.site_slug, error=str(exc))
                    # 2027-01-01: the visitor always gets a reply, never a raw error (the widget showed "service
                    # unreachable"); the error stays in the log.
                    yield f"data: {json.dumps({'done': True, 'reply': CHAT_ERROR_REPLY, 'error': 'chat_failed'})}\n\n"

            return StreamingResponse(
                event_source(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        try:
            return await chat_service.handle_message(
                site_slug=req.site_slug,
                message=req.message,
                conversation_id=req.conversation_id,
                session_secret=session_secret,
                persona_override=req.persona_override,
                channel=req.channel,
                pin_verified_identity=pin,
                visitor=req.visitor,
                document_jobs=req.document_jobs,
                pinned_name=(req.contact_name or "").strip() or None if pin else None,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("chat failed", site_slug=req.site_slug, error=str(exc))
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # SPEC-W48-C: streaming STT over WebSocket (POST-upgraded).
    # Client streams 16kHz mono PCM16 frames; per hop an
    # {type:"interim", text, ts} event is emitted from a rolling
    # STT_STREAM_WINDOW_S window; on STT_STREAM_SILENCE_MS of trailing
    # silence the segment endpoints as {type:"final", text, start_ts,
    # end_ts}. Undrained input is bounded at STT_STREAM_MAX_BUFFER_S
    # (default 8s) of audio; overflow closes 1008 + reason.
    # ------------------------------------------------------------------
    @app.websocket("/v1/stt/stream")
    async def stt_stream(websocket: WebSocket) -> None:
        # Auth (fail-closed): the same K15(b) session-secret mechanism as
        # /voice/chat — the caller names an existing conversation_id (query
        # param) and presents its resume credential in the X-Session-Secret
        # header (session_secret query param accepted as a fallback for
        # WebSocket clients that cannot set headers; the header wins).
        # SessionStore.check_secret is constant-time; unknown conversation,
        # missing or wrong secret => reject the upgrade with 1008 before
        # accept. A wrong secret NEVER binds the socket to the session.
        conversation_id = websocket.query_params.get("conversation_id", "")
        secret = websocket.headers.get("X-Session-Secret") or websocket.query_params.get(
            "session_secret"
        )
        session = await store_get(sessions, conversation_id) if conversation_id else None
        if session is None or not session.check_secret(secret):
            log.warning("stt stream upgrade rejected: bad session credentials")
            await websocket.close(code=1008, reason="valid conversation_id and X-Session-Secret required")
            return
        session.touch()
        await websocket.accept()
        engine = StreamingSTTEngine(
            stt_stream_recognizer,
            window_s=settings.stt_stream_window_s,
            hop_s=settings.stt_stream_hop_s,
            silence_ms=settings.stt_stream_silence_ms,
            max_buffer_s=settings.stt_stream_max_buffer_s,
            # SPEC-W75 B3: observe every hop's recognizer latency into the
            # voice_stt_stream_hop_seconds histogram.
            on_hop_timing=metrics.get_registry().stt_stream_hop.observe,
        )
        await websocket.send_json(
            {
                "type": "ready",
                "capabilities": engine.capabilities,
                "window_s": settings.stt_stream_window_s,
                "hop_s": settings.stt_stream_hop_s,
                "silence_ms": settings.stt_stream_silence_ms,
            }
        )
        overflow: list[str] = []

        async def _receiver() -> None:
            try:
                while True:
                    data = await websocket.receive_bytes()
                    if not data:  # text frame or empty payload: ignore
                        continue
                    engine.feed(data)
            except WebSocketDisconnect:
                pass
            except BackpressureError as exc:
                overflow.append(str(exc))
            except ValueError as exc:  # malformed PCM frame
                overflow.append(str(exc))
            finally:
                engine.finish()

        recv_task = asyncio.create_task(_receiver())
        try:
            while True:
                if overflow:
                    await websocket.close(code=1008, reason=overflow[0][:120])
                    break
                events = await engine.process_pending()
                for event in events:
                    await websocket.send_json(event)
                if engine.finished and engine.drained:
                    final = await engine.flush_final()
                    if final is not None:
                        await websocket.send_json(final)
                    await websocket.close(code=1000)
                    break
                if not events:
                    await asyncio.sleep(0.01)
        finally:
            recv_task.cancel()
            await asyncio.gather(recv_task, return_exceptions=True)

    # ------------------------------------------------------------------
    # SPEC-W10 Part A: voice provider catalog, preview, brand-voice enroll.
    # Same (unauthenticated, internal-network) posture as the other control
    # plane endpoints; enrollment is an admin path at the BFF layer.
    # ------------------------------------------------------------------
    @app.get("/voice/voices")
    async def list_tts_voices(request: Request) -> dict[str, Any]:
        """Aggregate the configured TTS providers with availability flags;
        unavailable providers are listed with available:false and no voices.
        Cloned voices are listed only for the caller's own business."""
        voice_tenant.set(_caller_tenant(request))
        providers_out: list[dict[str, Any]] = []
        for name, provider in tts_chain.providers_in_order():
            try:
                available = await provider.available()
            except Exception:  # noqa: BLE001 - probe must never 5xx the route
                available = False
            voices: list[dict[str, Any]] = []
            if available:
                try:
                    voices = [v.as_dict() for v in await provider.list_voices()]
                except Exception as exc:  # noqa: BLE001
                    log.warning("voice catalog fetch failed", provider=name, error=str(exc)[:200])
            providers_out.append(
                {"name": name, "available": available, "voices": voices}
            )
        return {"providers": providers_out}

    @app.post("/voice/tts-preview")
    async def tts_preview(req: TtsPreviewRequest, request: Request) -> Response:
        """Synthesize a preview clip through the same FallbackTTS chain the
        calls use. Voice resolution: explicit `voice` param, then
        TTS_VOICE_MAP (provider-qualified), then PIPER_VOICE_MAP, then the
        default piper voice (app/multilang.py resolve_tts_voice)."""
        voice_tenant.set(_caller_tenant(request))  # a cloned voice speaks only for its own business
        voice_spec = (req.voice or "").strip() or resolve_tts_voice(
            req.language or "",
            settings.tts_voice_map,
            settings.piper_voice_map,
            settings.piper_voice,
        )
        try:
            wav = await tts_chain.synthesize(
                req.text,
                voice=voice_spec,
                language=(req.language or "").strip(),
                provider=(req.provider or "").strip().lower() or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            log.warning("tts preview failed", error=str(exc)[:200])
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return Response(content=wav, media_type="audio/wav")

    # ------------------------------------------------------------------
    # SPEC-W45 K15(d): staff-only admin prefix. Enrollment moved off the
    # public /voice/* prefix (OOS-04); guarded by _require_admin_access —
    # X-Internal-Token (VOICE_ADMIN_INTERNAL_TOKEN, fail closed) for
    # in-cluster service callers OR the gateway-injected staff-grade
    # X-User-Roles for humans (verifier F-2). CODER-F drops the public
    # APISIX route and exposes /api/voice-admin/* with jwt-auth + staff
    # role for the admin UI; the internal token remains the strong
    # in-cluster path.
    # ------------------------------------------------------------------
    @app.post("/voice-admin/voices/enroll")
    async def enroll_brand_voice(
        req: VoiceEnrollRequest, request: Request
    ) -> dict[str, Any]:
        """Enroll a brand voice on the XTTS provider (requires `xtts` in
        TTS_PROVIDER_CHAIN). Consent (NDPA) is captured in the admin UI."""
        # Agency staff (or the internal token) for any business; a business's owner/admin for their own.
        tenant = req.tenant.strip().lower()
        if not (_caller_roles(request) & TENANT_ADMIN_ROLES and _caller_tenant(request) == tenant):
            _require_admin_access(request)
        xtts = tts_chain.provider("xtts")
        if xtts is None:
            raise HTTPException(
                status_code=400,
                detail="xtts provider not enabled (add 'xtts' to TTS_PROVIDER_CHAIN)",
            )
        try:
            base64.b64decode(req.sample_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail="sample_base64 is not valid base64"
            ) from exc
        try:
            voice_id = await xtts.enroll_voice(req.name, req.sample_base64, tenant)
        except Exception as exc:  # noqa: BLE001
            log.warning("voice enrollment failed", tenant=req.tenant, error=str(exc)[:200])
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        log.info("brand voice enrolled", tenant=req.tenant, voice_id=voice_id)
        return {"voice_id": voice_id}

    # ------------------------------------------------------------------
    # 2026-11-22: the DEMO PHONE — a browser page (/app/<slug>/demo-phone) that stands in for the contributor's phone so
    # outbound calls can be shown live without a carrier. A dashboard call with demo_phone=true leaves a ring here for
    # that business (one at a time, 45 s); the page polls, rings, and on Answer joins the outcall- room as the callee
    # with the call brief in its metadata (outbound.build_outbound_call_context reads it). The receptionist, prompt,
    # tools and transcript are exactly those of a real outbound call. In-memory: the voice control plane runs 1 replica.
    # ------------------------------------------------------------------
    DEMO_RING_S = 45.0
    demo_rings: dict[str, dict[str, Any]] = {}

    def _tenant_staff(request: Request, site: str) -> None:
        if not (_caller_roles(request) & TENANT_ADMIN_ROLES and _caller_tenant(request) == site):
            _require_admin_access(request)

    def _ring_demo_phone(site: str, number: str, req: OutboundCallRequest, request: Request) -> dict[str, Any]:
        call_id = uuid.uuid4().hex
        room = outbound.outbound_room_name(site, call_id)
        attrs = outbound_script.to_attributes(req.purpose, req.contact_name, req.context)
        attrs[outbound_script.ATTR_PREFIX + "phone"] = number
        demo_rings[site] = {
            "call_id": call_id, "room": room, "site_slug": site, "phone_number": number,
            "contact_name": req.contact_name or "", "purpose": req.purpose or "general", "attributes": attrs,
            "expires_at": time.time() + DEMO_RING_S,
        }
        log.info("demo phone ringing", site_slug=site, purpose=req.purpose or "general",
                 by=request.headers.get("X-User-Id", "internal"), room=room)
        return {"room": room, "call_id": call_id, "status": "ringing_demo_phone", "site_slug": site,
                "phone_number": number, "purpose": req.purpose or "general"}

    def _current_ring(site: str) -> dict[str, Any] | None:
        ring = demo_rings.get(site)
        if ring and ring["expires_at"] < time.time():
            demo_rings.pop(site, None)
            return None
        return ring

    @app.get("/voice-admin/demo-phone/ring")
    async def demo_phone_ring(request: Request) -> dict[str, Any]:
        site = _caller_tenant(request) or ""
        if not site:
            raise HTTPException(status_code=400, detail="tenant required")
        _tenant_staff(request, site)
        ring = _current_ring(site)
        if not ring:
            return {"ringing": False}
        return {"ringing": True, **{k: ring[k] for k in ("call_id", "contact_name", "phone_number", "purpose")},
                "seconds_left": max(0, int(ring["expires_at"] - time.time()))}

    @app.post("/voice-admin/demo-phone/answer")
    async def demo_phone_answer(body: DemoPhoneAction, request: Request) -> dict[str, Any]:
        site = _caller_tenant(request) or ""
        _tenant_staff(request, site)
        ring = _current_ring(site)
        if not ring or ring["call_id"] != body.call_id:
            raise HTTPException(status_code=410, detail="this call is no longer ringing")
        demo_rings.pop(site, None)
        wa = re.sub(r"[\s().-]", "", body.whatsapp or "")
        if re.fullmatch(r"0[789]\d{9}", wa):
            wa = "+234" + wa[1:]
        if re.fullmatch(r"\+?\d{8,15}", wa):
            ring["attributes"][outbound_script.ATTR_PREFIX + "whatsapp"] = wa if wa.startswith("+") else "+" + wa
        from livekit import api as lk_api

        token = (
            lk_api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
            .with_identity(outbound.DEMO_IDENTITY_PREFIX + body.call_id[:12])
            .with_name(ring["contact_name"] or "Demo phone")
            .with_metadata(json.dumps({"agora_outbound": ring["attributes"]}))
            .with_grants(lk_api.VideoGrants(room_join=True, room=ring["room"], can_publish=True, can_subscribe=True))
            .with_ttl(timedelta(minutes=30))
            .to_jwt()
        )
        log.info("demo phone answered", site_slug=site, room=ring["room"],
                 whatsapp=bool(ring["attributes"].get(outbound_script.ATTR_PREFIX + "whatsapp")))
        return {"room": ring["room"], "url": settings.livekit_public_url or settings.livekit_url, "token": token,
                "ice_servers": await ice_source.get()}

    @app.post("/voice-admin/demo-phone/decline")
    async def demo_phone_decline(body: DemoPhoneAction, request: Request) -> dict[str, Any]:
        site = _caller_tenant(request) or ""
        _tenant_staff(request, site)
        ring = _current_ring(site)
        if ring and ring["call_id"] == body.call_id:
            demo_rings.pop(site, None)
            log.info("demo phone declined", site_slug=site, room=ring["room"])
        return {"declined": True}

    @app.post("/voice-admin/whatsapp")
    async def send_staff_whatsapp(req: WhatsAppSendRequest, request: Request) -> dict[str, Any]:
        """Send one appointment WhatsApp (reminder/confirmation) to the number staff chose, through the messaging-gateway.
        Same access rule as the call buttons. The text is composed from the facts (app/whatsapp_messages.py)."""
        from .whatsapp_messages import appointment_text
        import httpx

        site = req.site_slug.strip().lower()
        _tenant_staff(request, site)
        to = re.sub(r"[\s().-]", "", req.to)
        if re.fullmatch(r"0[789]\d{9}", to):
            to = "+234" + to[1:]
        if not re.fullmatch(r"\+?\d{8,15}", to):
            raise HTTPException(status_code=422, detail="not a phone number")
        business = site
        try:
            async with httpx.AsyncClient(timeout=settings.http_timeout_s) as client:
                r = await client.get(f"{settings.booking_url.rstrip('/')}/public/sites/{site}")
                if r.status_code == 200:
                    business = (r.json() or {}).get("business_name") or site
                text = appointment_text(req.kind, business, req.contact_name, req.offering, req.when, req.team_member)
                g = await client.post(f"{settings.messaging_gateway_url.rstrip('/')}/v1/whatsapp/send",
                                      json={"to": to, "message": text})
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"WhatsApp could not be reached: {exc}") from exc
        if g.status_code >= 400:
            detail = "WhatsApp is not switched on for this business" if g.status_code == 503 else f"WhatsApp refused it ({g.status_code})"
            raise HTTPException(status_code=502, detail=detail)
        log.info("staff whatsapp sent", site_slug=site, kind=req.kind, by=request.headers.get("X-User-Id", "internal"))
        return {"status": "sent", "to": to, "message": text}

    @app.post("/voice-admin/calls")
    async def place_staff_outbound_call(req: OutboundCallRequest, request: Request) -> dict[str, Any]:
        """2026-11-22: the dashboard's call buttons (Call to confirm / Call to rebook / Offer slot by phone / Call back).
        Same dial path as POST /v1/calls, reached through the signed-in APISIX /api/voice-admin/* route: a business's
        owner/admin may call for their own business only; agency staff (or the internal token) for any. Local Nigerian
        numbers (0803...) are dialed as +234..., the form contacts and bookings store them in."""
        site = req.site_slug.strip().lower()
        _tenant_staff(request, site)
        number = re.sub(r"[\s().-]", "", req.phone_number)
        if re.fullmatch(r"0[789]\d{9}", number):
            number = "+234" + number[1:]
        if req.demo_phone:
            return _ring_demo_phone(site, number, req, request)
        await outbound_pacer.acquire()
        try:
            call = await outbound.place_outbound_call(
                settings, site, number, purpose=req.purpose, contact_name=req.contact_name, context=req.context,
            )
        except outbound.OutboundError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        log.info("staff outbound call", site_slug=site, purpose=req.purpose or "general",
                 by=request.headers.get("X-User-Id", "internal"), room=call.room)
        return {"room": call.room, "call_id": call.call_id, "status": "dialing", "site_slug": call.site_slug,
                "phone_number": call.phone_number, "purpose": req.purpose or "general"}

    @app.post("/voice-admin/escalations/{conversation_id}/staff-token")
    async def mint_escalation_staff_token(
        conversation_id: str, request: Request
    ) -> dict[str, Any]:
        """K15(e): on-demand staff join token for an escalation room.

        Replaces publishing the token on the events topic (any consumer
        could hijack the room). The staff dashboard calls this endpoint
        (via the APISIX /api/voice-admin/* gateway route — verifier F-2:
        same dual _require_admin_access guard as enrollment) when an
        operator picks up an escalation; the token is returned to that
        caller only. Scoped to the escalation room."""
        _require_admin_access(request)
        room = escalation_room_name(conversation_id)
        token = LiveKitEscalation(settings).staff_join_token(room)
        log.info("escalation staff token minted", room=room)
        return {
            "room": room,
            "url": settings.livekit_public_url or settings.livekit_url,
            "token": token,
            "ice_servers": await ice_source.get(),
        }

    @app.get("/voice/ice-servers")
    async def ice_servers() -> dict[str, Any]:
        """Relay credentials for a browser joining a room it already holds a token for (the staff call page).
        Reached only through the signed-in /api/voice/* gateway route; the anonymous path is closed."""
        return {"ice_servers": await ice_source.get()}

    if elevenlabs is not None:

        @app.post("/voice/elevenlabs/tools")
        async def elevenlabs_tools(payload: dict[str, Any]) -> dict[str, Any]:
            try:
                return await elevenlabs.handle_tool_webhook(payload)
            except Exception as exc:  # noqa: BLE001
                log.warning("elevenlabs tool webhook failed", error=str(exc))
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    return app
