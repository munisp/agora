"""2027-01-01 e2e: web chat replies may only say an action is done when a tool did it (app/claim_guard.py), the
reply is never empty, and files shared before the chat's first message reach the conversation."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from app import claim_guard
from app.async_tools import AsyncToolRunner
from app.chat import ChatService
from app.documents import adopt_jobs
from app.session_state import SessionState


def test_claims_in_english_yoruba_and_pidgin():
    assert claim_guard.claims("I have recorded your details, and our team will reach out.") == {"details"}
    assert claim_guard.claims("Mo ti ṣètò ìpàdé Retirement Benefits Consultation fún Tuesday") == {"booking"}
    assert claim_guard.claims("Your appointment is confirmed for Tuesday 5 January at 10:30 am.") == {"booking"}
    assert claim_guard.claims("I don book am for you.") == {"booking"}
    assert claim_guard.claims("You'll receive a WhatsApp confirmation shortly.") == {"whatsapp"}
    assert claim_guard.claims("A máa fi ìránṣẹ́ WhatsApp rán sí yín.") == {"whatsapp"}


def test_ordinary_lines_are_not_claims():
    for text in ("I haven't booked it yet.", "Once I have booked it, you'll get a confirmation.",
                 "Shall I book it for Tuesday?", "I have confirmed your phone number.",
                 "Please tap the paperclip below the chat.", "We can't send WhatsApp messages from this chat."):
        assert claim_guard.claims(text) == set(), text


def test_actions_done_and_strip():
    done = claim_guard.actions_done([{"tool": "book_appointment", "result": {"status": "accepted"}},
                                     {"tool": "send_whatsapp_confirmation", "result": {"status": "error"}}])
    assert done == {"booking", "details"}
    text = "Your appointment is confirmed for Tuesday. You'll receive a WhatsApp confirmation shortly. Anything else?"
    assert claim_guard.unbacked(text, done) == {"whatsapp"}
    assert claim_guard.strip_claims(text, {"whatsapp"}) == "Your appointment is confirmed for Tuesday. Anything else?"


class _LLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    async def chat_with_tools(self, messages, tools):
        self.seen.append([dict(m) for m in messages])
        return NS(content=self.replies.pop(0), tool_calls=None)

    async def complete(self, messages):
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0) if self.replies else ""


class _Tools:
    def __init__(self, save_status="ok"):
        self.saved = []
        self.save_status = save_status

    def schemas(self):
        return []

    async def dispatch(self, name, arguments):
        return {"status": "ok"}

    async def save_caller_details(self, name, phone, email=None):
        self.saved.append((name, phone, email))
        return {"status": self.save_status}


def _service(llm):
    svc = ChatService.__new__(ChatService)
    svc._llm = llm
    svc._tool_runner = AsyncToolRunner(timeout_s=5, ack_grace_ms=0)
    svc.document_jobs = None
    return svc


def _session(**kw):
    s = SessionState(conversation_id="c1", site_slug="keystone-pensions", session_secret="x")
    for k, v in kw.items():
        setattr(s, k, v)
    return s


@pytest.mark.asyncio()
async def test_details_claim_saves_the_details_for_real():
    tools = _Tools()
    session = _session(caller_name="Musa Ibrahim", claimed_phone="08035554105")
    reply, trace = await _service(_LLM([]))._finish_reply(
        session, tools, [], "I have recorded your details. An advisor will call you.", [])
    assert tools.saved == [("Musa Ibrahim", "08035554105", None)]
    assert reply.startswith("I have recorded your details")
    assert trace[-1]["tool"] == "save_caller_details" and "details" in session.done_actions


@pytest.mark.asyncio()
async def test_booking_claim_without_a_booking_is_asked_again_then_removed():
    llm = _LLM(["Great, your appointment is booked for Tuesday."])  # the re-ask still claims it
    history = [{"role": "user", "content": "book me in"}]
    reply, _ = await _service(llm)._finish_reply(
        _session(), _Tools(), history, "Mo ti ṣètò ìpàdé náà fún Tuesday.", [])
    assert reply == claim_guard.FALLBACK["booking"]
    assert "CHECK BEFORE SENDING" in llm.seen[0][-1]["content"]
    assert history == [{"role": "user", "content": "book me in"}]  # the draft and the note are not kept


@pytest.mark.asyncio()
async def test_booking_claim_after_a_real_booking_is_kept_and_whatsapp_promise_dropped():
    trace = [{"tool": "book_appointment", "result": {"status": "accepted"}}]
    reply, _ = await _service(_LLM([]))._finish_reply(
        _session(), _Tools(), [], "You're booked for Tuesday at 11:00 am. A WhatsApp confirmation is on its way.", trace)
    assert reply == "You're booked for Tuesday at 11:00 am."


@pytest.mark.asyncio()
async def test_empty_reply_after_tools_gets_a_reply():
    reply, _ = await _service(_LLM(["Tuesday at 10:30 is free. Shall I book it?"]))._finish_reply(
        _session(), _Tools(), [], "", [{"tool": "get_availability", "result": {"slots": []}}])
    assert reply == "Tuesday at 10:30 is free. Shall I book it?"
    reply, _ = await _service(_LLM([""]))._finish_reply(_session(), _Tools(), [], "", [])
    assert reply == claim_guard.EMPTY_REPLY_FALLBACK


def test_adopt_jobs_attaches_files_shared_before_the_first_message():
    jobs = {"j1": {"status": "done", "kind": "pay_stub", "tenant_id": "t1", "session_id": None,
                   "validation_verdict": "validated", "created_at": 1.0},
            "j2": {"status": "processing", "kind": "pay_stub", "tenant_id": "t2", "session_id": None},
            "j3": {"status": "processing", "kind": "pay_stub", "tenant_id": "t1", "session_id": "other"}}
    session = _session()
    assert adopt_jobs(jobs, session, "t1", ["j1", "j2", "j3", "missing"]) == 1
    assert session.shared_documents[0]["validation_verdict"] == "validated"
    assert jobs["j1"]["session_id"] == "c1"
    assert adopt_jobs(jobs, session, "t1", ["j1"]) == 1 and len(session.shared_documents) == 1


def test_form_phone_counts_as_confirmed_in_a_typed_chat():
    from app import visitor as visitor_mod

    s = _session()
    s.text_chat = True
    visitor_mod.apply(s, visitor_mod.Visitor(name="Adaeze Okafor", phone="0803 555 4101"))
    assert s.require_confirmed_phone("08035554101") == "08035554101"  # no second round
    assert s.require_confirmed_phone("+234 803 555 4101") == "08035554101"
    call = _session()
    visitor_mod.apply(call, visitor_mod.Visitor(name="Ade", phone="0803 555 4101"))  # a call still reads back
    import pytest as _pytest
    from app.session_state import PhoneConfirmationRequired
    with _pytest.raises(PhoneConfirmationRequired):
        call.require_confirmed_phone("08035554101")
