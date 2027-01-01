"""SPEC-W115 C5: caller document intake for the voice runtime.

Three surfaces, one OCR pipeline:

  - POST /voice/documents/upload            web chat attachment (public)
  - POST /voice/sessions/{id}/document-link mint an expiring share link
                                            (voice mid-call; session-secret
                                            authorized, K15(b) idiom)
  - POST /voice/documents/claim/{token}     public upload via a share link
  - GET  /voice/sessions/{id}/documents     agent/staff view of a session's
                                            shared documents (session-secret
                                            authorized)

FAIL-CLOSED (C4): every endpoint answers 503 when OCR_SERVICE_URL /
OCR_INTERNAL_TOKEN are unset; link minting additionally requires
VOICE_DOCUMENT_LINK_SECRET. No silent degradation, no mock path.

The share-link token is stateless: base64url(json{sid,t,exp,n}) + "." +
HMAC-SHA256 hex over the payload, verified in constant time. Short TTL
(default 15 min) + the APISIX limit-count on /voice/* bound the abuse
window; a claimed document is correlated to its session via the token's
`sid`, never via client-supplied session ids.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable

import httpx
from fastapi import FastAPI, HTTPException, Request

from .logging import get_logger
from .session_state import store_get, store_save_session

log = get_logger("documents")

#: How long an accepted upload's status is kept for polling (seconds).
JOB_TTL_S = 3600


def document_lookup_sig(secret: str, session_id: str) -> str:
    """HMAC of a conversation id with the link secret: the call worker proves it may read the documents a caller shared
    through that call's link (both processes hold the secret; no other token is needed)."""
    return hmac.new(secret.encode(), f"docs:{session_id}".encode(), hashlib.sha256).hexdigest()


def documents_in_words(docs: list[dict[str, Any]]) -> list[str]:
    """What the receptionist may say about shared documents: their kind and where the check stands -- never the details
    read from them."""
    out = []
    for d in docs:
        kind = _KIND_LABELS.get(str(d.get("kind") or ""), "document")
        status, verdict = d.get("status"), d.get("validation_verdict")
        if status == "processing":
            out.append(f"a {kind}: received, still being checked (about two minutes)")
        elif status == "failed":
            out.append(f"a {kind}: could not be read -- ask them to send a clearer copy")
        elif verdict == "validated":
            out.append(f"a {kind}: received and passed the consistency checks")
        else:
            rule = _policy_rule(d.get("validation_reasons") or [])
            if rule and rule[0] == "policy" and verdict == "rejected":
                out.append(f"a {kind}: not accepted -- it does not meet the policy: {_sentence(rule[1])}")
            elif rule and rule[0] == "policy":
                out.append(f"a {kind}: received but it does not meet the policy: {_sentence(rule[1])} "
                           "A team member will review it")
            elif verdict == "rejected":
                out.append(f"a {kind}: not accepted -- ask them for a complete, readable copy")
            else:
                out.append(f"a {kind}: received; a team member will review it")
    return out

#: Caller-shareable kinds (SPEC-W116 §4: ALL non-KYC kinds — pay stub was
#: the example, not the feature). KYC kinds are NEVER caller-shareable
#: here — they keep their own consent-gated intake (kyc-service, SPEC-W58).
CALLER_DOCUMENT_KINDS = ("pay_stub", "receipt", "document")

_KIND_LABELS = {"pay_stub": "pay stub", "receipt": "receipt", "document": "document"}

#: Magic-byte prefixes -> declared mime (fail-fast pre-check before the
#: bytes ever leave the process; ocr-service re-validates authoritatively).
_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"%PDF", "application/pdf"),
)


def sniff_mime(data: bytes) -> str | None:
    for prefix, mime in _MAGIC:
        if data.startswith(prefix):
            return mime
    # RIFF....WEBP
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# ---------------------------------------------------------------------------
# share-link tokens (C5)
# ---------------------------------------------------------------------------
def mint_document_link(
    *, secret: str, session_id: str, tenant_id: str, ttl_s: int, now: float | None = None
) -> tuple[str, float]:
    """Returns (token, expires_at_epoch). Stateless HMAC token."""
    exp = (now if now is not None else time.time()) + ttl_s
    payload = {
        "sid": session_id,
        "t": tenant_id,
        "exp": int(exp),
        "n": uuid.uuid4().hex[:12],
    }
    raw = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    sig = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}", exp


class LinkTokenError(ValueError):
    """Invalid or expired share-link token (=> 401)."""


def verify_document_link(
    *, secret: str, token: str, now: float | None = None
) -> dict[str, Any]:
    try:
        raw, sig = token.split(".", 1)
    except ValueError:
        raise LinkTokenError("malformed token") from None
    expected = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise LinkTokenError("bad signature")
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except Exception:
        raise LinkTokenError("undecodable payload") from None
    if not isinstance(payload, dict) or not payload.get("sid") or not payload.get("t"):
        raise LinkTokenError("incomplete payload")
    exp = payload.get("exp")
    if not isinstance(exp, int):
        raise LinkTokenError("missing expiry")
    if (now if now is not None else time.time()) > exp:
        raise LinkTokenError("token expired")
    return payload


# ---------------------------------------------------------------------------
# OCR proxy (production httpx client; tests inject a fake with the same
# async extract() signature — sanctioned DI seam, no production mock path)
# ---------------------------------------------------------------------------
class OcrDocumentClient:
    def __init__(self, *, base_url: str, internal_token: str, timeout_s: float):
        self._base = base_url.rstrip("/")
        self._token = internal_token
        self._client = httpx.AsyncClient(timeout=timeout_s)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def extract(
        self,
        *,
        tenant_id: str,
        kind: str,
        filename: str,
        data: bytes,
        mime: str,
        source_channel: str,
    ) -> dict[str, Any]:
        resp = await self._client.post(
            f"{self._base}/v1/ocr/extract",
            files={"file": (filename, data, mime)},
            data={"kind": kind, "tenant_id": tenant_id,
                  "source_channel": source_channel},
            headers={"X-Internal-Token": self._token},
        )
        if resp.status_code != 200:
            raise OcrUpstreamError(resp.status_code)
        return resp.json()


class OcrUpstreamError(RuntimeError):
    def __init__(self, status_code: int):
        super().__init__(f"ocr upstream answered {status_code}")
        self.status_code = status_code


# ---------------------------------------------------------------------------
# human verdict summary (pure)
# ---------------------------------------------------------------------------
_REASON_PHRASES = {
    "net_exceeds_gross": "the net pay is higher than the gross pay",
    "period_inverted": "the pay period dates are reversed",
    "arithmetic_inconsistent": "the pay figures do not add up",
    "period_unparseable": "the pay period dates could not be read",
    "currency_missing": "the currency is missing",
    "no_validator_for_kind": "this document type has no automatic checks",
}


def _policy_rule(reasons: list[str]) -> tuple[str, str] | None:
    """2026-11-26: the first business-policy reason ("policy:<rule>" broken, "policy_unchecked:<rule>" not checkable),
    as (kind, rule sentence). The rule is the business's own wording, not a detail read from the document."""
    for r in reasons or []:
        for prefix in ("policy:", "policy_unchecked:"):
            if isinstance(r, str) and r.startswith(prefix) and r[len(prefix):].strip():
                return prefix[:-1], r[len(prefix):].strip()
    return None


def _sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", "!", "?")) else text + "."


def _human_reason(reason: str) -> str:
    if reason.startswith("policy:"):
        return f"it does not meet our policy ({reason.split(':', 1)[1].strip().rstrip('.')})"
    if reason.startswith("policy_unchecked:"):
        return f"we could not confirm part of our policy ({reason.split(':', 1)[1].strip().rstrip('.')})"
    if reason.startswith("missing_required_field:"):
        field = reason.split(":", 1)[1].replace("_", " ")
        return f"the {field} is missing"
    return _REASON_PHRASES.get(reason, reason.replace("_", " "))


def verdict_summary(kind: str, verdict: str, reasons: list[str]) -> str:
    """One spoken/display sentence. Honest: a heuristic consistency check,
    never 'authentic' / 'genuine'."""
    label = _KIND_LABELS.get(kind, "document")
    if verdict == "validated":
        return f"Your {label} was received and passed all consistency checks."
    rule = _policy_rule(reasons)
    if verdict == "rejected":
        if rule and rule[0] == "policy":
            return f"We could not accept this {label}. Our policy says: {_sentence(rule[1])}"
        detail = f": {_human_reason(reasons[0])}" if reasons else ""
        return f"We could not accept this {label}{detail}."
    # needs_review
    if rule and rule[0] == "policy":
        return (f"Your {label} was received, but it does not meet our policy: {_sentence(rule[1])} "
                "A team member will review it shortly.")
    if rule:
        return (f"Your {label} was received; we could not confirm this part of our policy: {_sentence(rule[1])} "
                "A team member will review it shortly.")
    return f"Your {label} was received; a team member will review it shortly."


# ---------------------------------------------------------------------------
# route wiring
# ---------------------------------------------------------------------------
TenantResolver = Callable[[str], Awaitable[str]]  # site_slug -> tenant uuid


_JOB_INTERNAL = ("created_at", "tenant_id", "session_id")


def adopt_jobs(jobs: dict[str, dict[str, Any]], session: Any, tenant_id: str, job_ids: list[str]) -> int:
    """Attach web-chat upload jobs to a chat session (2027-01-01). A file shared before the chat's first message had no
    conversation to land on, so the receptionist later said no document had been received. Only jobs of the same
    business that no other conversation has claimed are attached (job ids are unguessable 128-bit tokens held by the
    browser that uploaded them). Returns how many were attached."""
    attached = 0
    for job_id in list(dict.fromkeys(str(j) for j in job_ids if j))[:10]:
        job = jobs.get(job_id)
        if job is None or str(job.get("tenant_id") or "") != str(tenant_id or ""):
            continue
        if job.get("session_id") not in (None, "", session.conversation_id):
            continue
        job["session_id"] = session.conversation_id
        entry = {"job_id": job_id, "channel": "web", "shared_at": job.get("created_at") or time.time()}
        entry.update({k: job.get(k) for k in ("status", "document_id", "kind", "validation_verdict", "validation_reasons")
                      if job.get(k) is not None})
        for existing in session.shared_documents:
            if existing.get("job_id") == job_id:
                existing.update(entry)
                break
        else:
            session.shared_documents.append(entry)
        attached += 1
    return attached


def wire_document_routes(
    app: FastAPI,
    *,
    settings: Any,
    sessions: Any,
    ocr_client: Any | None = None,
    tenant_resolver: TenantResolver | None = None,
) -> None:
    """Register the SPEC-W115 document endpoints. `ocr_client` and
    `tenant_resolver` are injectable for tests; production wiring (in
    control_plane.create_app) passes the real httpx client and the
    tenant_context-based resolver."""

    if ocr_client is None:
        ocr_client = OcrDocumentClient(
            base_url=settings.ocr_service_url or "http://ocr:7020",
            internal_token=settings.ocr_internal_token,
            timeout_s=settings.ocr_timeout_s,
        )
    app.state.ocr_document_client = ocr_client

    def _ocr_ready() -> bool:
        return bool(settings.ocr_service_url and settings.ocr_internal_token)

    async def _resolve_tenant(site_slug: str) -> str:
        if tenant_resolver is not None:
            return await tenant_resolver(site_slug)
        raise HTTPException(status_code=503, detail="tenant resolution unavailable")

    async def _read_caller_upload(request: Request) -> tuple[str, bytes, str, str]:
        """(filename, data, kind, mime) with fail-fast validation."""
        form = await request.form()
        upload = form.get("file")
        kind = form.get("kind")
        if upload is None or not getattr(upload, "filename", None):
            raise HTTPException(status_code=400, detail="multipart field 'file' required")
        if kind not in CALLER_DOCUMENT_KINDS:
            raise HTTPException(
                status_code=400,
                detail=f"kind must be one of {list(CALLER_DOCUMENT_KINDS)}",
            )
        data = await upload.read()
        if not data:
            raise HTTPException(status_code=400, detail="empty file")
        if len(data) > settings.max_document_bytes:
            raise HTTPException(status_code=413, detail="file too large")
        mime = sniff_mime(data)
        if mime is None:
            raise HTTPException(
                status_code=415,
                detail="unsupported file type (jpeg, png, webp or pdf only)",
            )
        return upload.filename, data, kind, mime

    # 2026-11-26: reading a document takes ~2 minutes on the GPU host, past the
    # ~100 s an edge proxy (Cloudflare) holds a request open. A caller-facing
    # upload can ask for `respond=async`: the file is validated and accepted at
    # once (202 + job_id), the read finishes in the background and lands on the
    # session; the browser polls GET /voice/documents/jobs/{job_id}. Single
    # replica (voice), so jobs live in this process; a restart loses only the
    # job's status -- the OCR row and the session entry are the durable record.
    jobs: dict[str, dict[str, Any]] = {}
    app.state.document_jobs = jobs
    # Documents shared through a call's link, by conversation id. A live call's session lives in the call worker, not
    # in this process's store, so the link's own token is the correlation; the worker reads these back (below).
    link_docs: dict[str, list[dict[str, Any]]] = {}
    app.state.link_documents = link_docs
    background: set[asyncio.Task] = set()

    def _prune_jobs() -> None:
        cutoff = time.time() - JOB_TTL_S
        for jid in [j for j, v in jobs.items() if v.get("created_at", 0) < cutoff]:
            jobs.pop(jid, None)

    def _wants_async(form: Any) -> bool:
        return str(form.get("respond") or "").strip().lower() == "async"

    async def _update_session_entry(session_id: str, job_id: str, update: dict[str, Any]) -> None:
        listed = link_docs.setdefault(session_id, [])
        for entry in listed:
            if entry.get("job_id") == job_id:
                entry.update(update)
                break
        else:
            listed.append({"job_id": job_id, **update})
        session = await store_get(sessions, session_id)
        if session is None:
            return
        for entry in session.shared_documents:
            if entry.get("job_id") == job_id:
                entry.update(update)
                break
        else:
            session.shared_documents.append({"job_id": job_id, **update})
        session.touch()
        try:
            await store_save_session(sessions, session)
        except Exception as exc:  # noqa: BLE001
            log.warning("documents.session_save_failed", error=str(exc)[:200])

    def _start_job(*, tenant_id: str, kind: str, filename: str, data: bytes, mime: str,
                   channel: str, session_id: str | None) -> str:
        _prune_jobs()
        job_id = uuid.uuid4().hex
        # tenant_id / session_id are internal (never returned by the poll); session_id may be filled in later by
        # adopt_jobs when the file was shared before the chat had a conversation.
        jobs[job_id] = {"status": "processing", "kind": kind, "created_at": time.time(), "tenant_id": tenant_id,
                        "session_id": session_id}

        async def run() -> None:
            try:
                result = await ocr_client.extract(
                    tenant_id=tenant_id, kind=kind, filename=filename,
                    data=data, mime=mime, source_channel=channel,
                )
                verdict = result.get("validation_verdict") or "needs_review"
                reasons = result.get("validation_reasons") or []
                done = {"status": "done", "document_id": result.get("document_id"), "kind": kind,
                        "validation_verdict": verdict, "validation_reasons": reasons,
                        "summary": verdict_summary(kind, verdict, reasons)}
            except Exception as exc:  # noqa: BLE001 -- reported to the poller, never raised
                log.warning("documents.ocr_background_failed", error=str(exc)[:200])
                done = {"status": "failed", "kind": kind,
                        "summary": "Sorry, I couldn't read that document. Please try again, or send a clearer copy."}
            jobs[job_id] = {**jobs.get(job_id, {}), **done}
            sid = jobs[job_id].get("session_id") or session_id
            if sid:
                await _update_session_entry(sid, job_id, {
                    k: done.get(k) for k in ("status", "document_id", "kind", "validation_verdict", "validation_reasons")
                } | {"channel": channel, "shared_at": time.time()})

        task = asyncio.create_task(run())
        background.add(task)
        task.add_done_callback(background.discard)
        return job_id

    def _accepted(job_id: str, kind: str) -> Any:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=202, content={
            "job_id": job_id, "status": "processing", "kind": kind,
            "summary": "Got it — I'm checking your document now. This usually takes about two minutes.",
        })

    @app.get("/voice/documents/jobs/{job_id}")
    async def document_job(job_id: str) -> dict[str, Any]:
        """The status of an accepted upload (public; the job id is an unguessable
        128-bit token and the answer carries only the verdict, never the fields)."""
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return {k: v for k, v in job.items() if k not in _JOB_INTERNAL} | {"job_id": job_id}

    async def _attach_to_session(session_id: str, entry: dict[str, Any]) -> bool:
        """Append the shared-document ref to the session (fail-open on
        save errors — the OCR row is the durable record)."""
        session = await store_get(sessions, session_id)
        if session is None:
            return False
        session.shared_documents.append(entry)
        session.touch()
        try:
            await store_save_session(sessions, session)
        except Exception as exc:  # noqa: BLE001
            log.warning("documents.session_save_failed", error=str(exc)[:200])
        return True

    @app.post("/voice/documents/upload")
    async def upload_caller_document(request: Request) -> dict[str, Any]:
        """Web chat attachment intake (public; APISIX limit-count fronted)."""
        if not _ocr_ready():
            raise HTTPException(status_code=503, detail="document intake not configured")
        form = await request.form()
        site_slug = form.get("site_slug")
        if not isinstance(site_slug, str) or not site_slug:
            raise HTTPException(status_code=400, detail="site_slug required")
        filename, data, kind, mime = await _read_caller_upload(request)
        tenant_id = await _resolve_tenant(site_slug)
        if _wants_async(form):
            sid = form.get("session_id")
            sid = sid if isinstance(sid, str) and sid else None
            job_id = _start_job(tenant_id=tenant_id, kind=kind, filename=filename, data=data,
                                mime=mime, channel="web", session_id=sid)
            if sid:
                await _update_session_entry(sid, job_id, {"status": "processing", "kind": kind,
                                                           "channel": "web", "shared_at": time.time()})
            return _accepted(job_id, kind)
        try:
            result = await ocr_client.extract(
                tenant_id=tenant_id, kind=kind, filename=filename,
                data=data, mime=mime, source_channel="web",
            )
        except OcrUpstreamError as exc:
            log.warning("documents.ocr_upstream_failed", status=exc.status_code)
            raise HTTPException(status_code=502, detail="document analysis failed") from exc
        verdict = result.get("validation_verdict") or "needs_review"
        reasons = result.get("validation_reasons") or []
        session_id = form.get("session_id")
        if isinstance(session_id, str) and session_id:
            await _attach_to_session(session_id, {
                "document_id": result.get("document_id"),
                "kind": kind,
                "validation_verdict": verdict,
                "validation_reasons": reasons,
                "channel": "web",
                "shared_at": time.time(),
            })
        return {
            "document_id": result.get("document_id"),
            "kind": kind,
            "validation_verdict": verdict,
            "validation_reasons": reasons,
            "summary": verdict_summary(kind, verdict, reasons),
        }

    @app.post("/voice/sessions/{session_id}/document-link")
    async def mint_link(session_id: str, request: Request) -> dict[str, Any]:
        """Mint an expiring caller share link for a live session. The
        session secret (K15(b) resume credential) authorizes the mint —
        a public caller who only knows the conversation id cannot attach
        documents to someone else's session."""
        if not (_ocr_ready() and settings.document_link_secret):
            raise HTTPException(status_code=503, detail="document sharing not configured")
        session = await store_get(sessions, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")
        try:
            body = await request.json()
        except Exception:
            body = {}
        secret = (body or {}).get("session_secret") or request.headers.get("X-Session-Secret")
        if not session.check_secret(secret):
            raise HTTPException(status_code=401, detail="invalid session secret")
        tenant_id = await _resolve_tenant(session.site_slug)
        token, exp = mint_document_link(
            secret=settings.document_link_secret,
            session_id=session_id,
            tenant_id=tenant_id,
            ttl_s=settings.document_link_ttl_s,
        )
        return {
            "upload_url": f"/voice/documents/claim/{token}",
            "expires_at": exp,
            "expires_in_s": settings.document_link_ttl_s,
        }

    @app.post("/voice/documents/claim/{token}")
    async def claim_link(token: str, request: Request) -> dict[str, Any]:
        """Caller upload via a share link (public; the token IS the auth)."""
        if not (_ocr_ready() and settings.document_link_secret):
            raise HTTPException(status_code=503, detail="document sharing not configured")
        try:
            payload = verify_document_link(
                secret=settings.document_link_secret, token=token
            )
        except LinkTokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        filename, data, kind, mime = await _read_caller_upload(request)
        session_id = payload["sid"]
        # The signed token names the conversation: a live call's session is held by the call worker, not this process's
        # store (2026-11-26), so a missing session here is not an error -- the result is kept by conversation id.
        if _wants_async(await request.form()):
            job_id = _start_job(tenant_id=payload["t"], kind=kind, filename=filename, data=data,
                                mime=mime, channel="voice", session_id=session_id)
            await _update_session_entry(session_id, job_id, {"status": "processing", "kind": kind,
                                                              "channel": "voice", "shared_at": time.time()})
            return _accepted(job_id, kind)
        try:
            result = await ocr_client.extract(
                tenant_id=payload["t"], kind=kind, filename=filename,
                data=data, mime=mime, source_channel="voice",
            )
        except OcrUpstreamError as exc:
            log.warning("documents.ocr_upstream_failed", status=exc.status_code)
            raise HTTPException(status_code=502, detail="document analysis failed") from exc
        verdict = result.get("validation_verdict") or "needs_review"
        reasons = result.get("validation_reasons") or []
        entry = {
            "document_id": result.get("document_id"),
            "kind": kind,
            "status": "done",
            "validation_verdict": verdict,
            "validation_reasons": reasons,
            "channel": "voice",
            "shared_at": time.time(),
        }
        link_docs.setdefault(session_id, []).append(entry)
        await _attach_to_session(session_id, dict(entry))
        return {
            "document_id": result.get("document_id"),
            "kind": kind,
            "validation_verdict": verdict,
            "validation_reasons": reasons,
            "summary": verdict_summary(kind, verdict, reasons),
        }

    @app.get("/voice/internal/documents/{session_id}")
    async def internal_session_documents(session_id: str, request: Request) -> dict[str, Any]:
        """The documents shared in a conversation, for the call worker's check_shared_documents tool. Signed with the
        link secret (document_lookup_sig); answers kinds and check results only."""
        if not settings.document_link_secret:
            raise HTTPException(status_code=503, detail="document sharing not configured")
        sig = request.headers.get("X-Document-Sig") or ""
        if not hmac.compare_digest(sig, document_lookup_sig(settings.document_link_secret, session_id)):
            raise HTTPException(status_code=401, detail="invalid signature")
        docs = list(link_docs.get(session_id, []))
        session = await store_get(sessions, session_id)
        if session is not None:
            seen = {d.get("job_id") or d.get("document_id") for d in docs}
            docs += [dict(d) for d in session.shared_documents if (d.get("job_id") or d.get("document_id")) not in seen]
        keep = ("kind", "status", "validation_verdict", "validation_reasons", "channel", "shared_at")
        return {"documents": [{k: d.get(k) for k in keep} for d in docs]}

    @app.get("/voice/sessions/{session_id}/documents")
    async def list_session_documents(session_id: str, request: Request) -> dict[str, Any]:
        """Agent/staff view of a session's shared documents (session-secret
        authorized — the list carries extracted verdicts, i.e. caller PII
        class data, so it is never public-by-id)."""
        session = await store_get(sessions, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")
        secret = request.headers.get("X-Session-Secret")
        if not session.check_secret(secret):
            raise HTTPException(status_code=401, detail="invalid session secret")
        return {"documents": [dict(d) for d in session.shared_documents]}
