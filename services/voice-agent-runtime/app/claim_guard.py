"""Checks a receptionist reply against what really happened (2027-01-01 e2e findings).

The model said "I have recorded your details" with no tool call, "Mo ti ṣètò..." ("I have arranged it") before it had
booked anything, and promised WhatsApp confirmations that were never sent. A reply may only say an action is done when
a tool returned success for it, in this turn or earlier in the same conversation.

Pure functions only: chat.py decides what to do about an unbacked claim (run the real tool, ask the model again, or
take the sentence out).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

#: action -> {tool name: statuses that mean it really happened}
BACKING_TOOLS: dict[str, dict[str, set[str]]] = {
    "booking": {
        "book_appointment": {"accepted", "ok", "booked", "confirmed"},
        "reschedule_appointment": {"accepted", "ok"},
    },
    # A booking saves the person's details too (booking-service upserts the contact).
    "details": {
        "save_caller_details": {"ok"},
        "book_appointment": {"accepted", "ok", "booked", "confirmed"},
    },
    "whatsapp": {
        "send_whatsapp_confirmation": {"sent"},
        "send_document_upload_link": {"sent"},
    },
}


def _plain(text: str) -> str:
    """Lower case without accents or tone marks (Yorùbá "Mo ti ṣètò" -> "mo ti seto"), curly quotes made straight."""
    text = (text or "").replace("\u2019", "'").replace("\u2018", "'")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn").lower()


_WE = r"\b(?:i|we)(?:'ve| have|'ve now| have now| have just|'ve just| have successfully|'ve successfully)?\s+"
_NOUN_BOOKING = r"(?:appointment|booking|consultation|session|meeting|visit|slot|reservation|ipade)"

CLAIM_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "booking": [
        re.compile(_WE + r"(?:gone ahead and\s+)?(?:booked|scheduled|reserved|arranged|secured)\s+(?:you|your|it|that|the|a|an|this)\b"),
        re.compile(_WE + r"confirmed\s+(?:your|the)\s+" + _NOUN_BOOKING),
        re.compile(_WE + r"(?:set up|locked in|put you down for)\b"),
        re.compile(r"\b(?:your|the)\s+" + _NOUN_BOOKING + r"\s+(?:is|has been|was)\s+(?:now\s+|successfully\s+|all\s+)?(?:booked|confirmed|scheduled|set|reserved|locked in)\b"),
        re.compile(r"\byou(?:'re| are)\s+(?:now\s+|all\s+)?(?:booked|scheduled|confirmed)\b"),
        re.compile(r"\b(?:booking|appointment) confirmed\b"),
        # Pidgin and Yorùbá (accents removed by _plain)
        re.compile(r"\b(?:i|we) don (?:book|arrange|fix)\b"),
        re.compile(r"\bmo ti (?:seto|se eto|fi ipade|foruko)"),
        re.compile(r"\bipade (?:yin|re) ti (?:wole|fese mule|di mimule)"),
    ],
    "details": [
        re.compile(_WE + r"(?:recorded|saved|noted(?: down)?|captured|stored|registered|logged|updated|added|taken down|kept)\s+"
                   r"(?:all\s+)?(?:of\s+)?(?:your|the|these|those)\s+(?:contact\s+|personal\s+)?"
                   r"(?:details|information|info|contact|number|phone|email|e-mail|name|record)"),
        re.compile(r"\byour\s+(?:contact\s+|personal\s+)?(?:details|information|info)\s+(?:have|has)\s+been\s+"
                   r"(?:recorded|saved|captured|stored|noted|updated|added|registered)"),
        re.compile(r"\bmo ti (?:ko|gba|fi) (?:awon )?(?:alaye|ekunrere)"),
        re.compile(r"\bmo ti (?:ko|gba) alaye"),
    ],
}

_WHATSAPP_PROMISE = re.compile(
    r"\b(?:sent|send|sending|on (?:its|the) way|receive|get|shortly|soon|will be|you'll|you will|i'll|i will|"
    r"we'll|we will|a fi|ma fi|maa fi|ran si|yoo|yio|go send)\b"
)
_NEGATION = re.compile(r"\b(?:not|never|can't|cannot|won't|unable|isn't|no)\b")
#: a sentence that talks about the future or a condition ("once I have booked it") is not a claim
_CONDITIONAL = re.compile(r"\b(?:once|when|after|as soon as|before|if|until|shall|should|would you like|can i|may i)\b")

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT.split(text or "") if s.strip()]


def _sentence_claims(sentence: str) -> set[str]:
    plain = _plain(sentence)
    found: set[str] = set()
    if plain.rstrip().endswith("?"):
        return found
    for action, patterns in CLAIM_PATTERNS.items():
        for pat in patterns:
            m = pat.search(plain)
            if m and not _CONDITIONAL.search(plain[: m.start()]) and not re.search(r"\bnot\b|n't|\byet to\b", plain[max(0, m.start() - 12): m.end()]):
                found.add(action)
                break
    if "whatsapp" in plain and _WHATSAPP_PROMISE.search(plain) and not _NEGATION.search(plain):
        found.add("whatsapp")
    return found


def claims(text: str) -> set[str]:
    """The actions a reply says have happened (or, for WhatsApp, are promised)."""
    out: set[str] = set()
    for s in sentences(text):
        out |= _sentence_claims(s)
    return out


def actions_done(trace: Iterable[dict[str, Any]] | None) -> set[str]:
    """The actions a turn's tool trace proves happened."""
    done: set[str] = set()
    for entry in trace or []:
        result = entry.get("result")
        status = str(result.get("status") or "").lower() if isinstance(result, dict) else ""
        for action, tools in BACKING_TOOLS.items():
            if status and status in tools.get(str(entry.get("tool") or ""), set()):
                done.add(action)
    return done


def unbacked(text: str, done: set[str]) -> set[str]:
    """Claims in the reply that no successful tool call backs."""
    return claims(text) - set(done)


def strip_claims(text: str, actions: set[str]) -> str:
    """The reply without the sentences that make the given unbacked claims."""
    kept = [s for s in sentences(text) if not (_sentence_claims(s) & actions)]
    return " ".join(s.strip() for s in kept).strip()


_WHAT = {
    "booking": ("booked the appointment", "book_appointment"),
    "details": ("saved their details", "save_caller_details"),
    "whatsapp": ("sent (or would send) a WhatsApp message", "send_whatsapp_confirmation"),
}


def correction_message(actions: set[str]) -> str:
    """A system note asking the model to redo a reply that claimed something no tool did."""
    parts = [f"you {_WHAT[a][0]}, but {_WHAT[a][1]} has not succeeded in this conversation, so it has NOT happened"
             for a in sorted(actions) if a in _WHAT]
    return (
        "CHECK BEFORE SENDING (not from the customer): your draft reply said " + "; and ".join(parts) + ". "
        "Write the reply again. If the customer has already agreed and you have what the tool needs, call the tool "
        "now and answer from its result. Otherwise say plainly that it is not done yet and ask for what is still "
        "missing. Never say something is booked, saved or sent unless a tool result in this conversation says so."
    )


FALLBACK = {
    "booking": "I haven't booked that yet. Shall I go ahead and book it for you?",
    "details": "I haven't saved your details yet. Shall I save them now?",
}

#: Said when a turn ends with no reply at all (the model returned nothing after its tool calls).
EMPTY_REPLY_FALLBACK = "Sorry, I lost my train of thought for a moment. Could you say that again, please?"
