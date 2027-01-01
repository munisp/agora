"""Dates the customer typed, worked out by code instead of the model (2027-01-01 e2e findings).

A Yorùbá chat asked for "ọjọ́ Ìṣẹ́gun, 5 January" (Tuesday 5 January) and the receptionist booked Saturday 2 January:
the weekday name did not survive translation and the model then guessed a date from the wrong weekday. Two fixes:

- english_weekdays(): Yorùbá, Hausa and Igbo weekday names become English ones BEFORE the message is translated;
- date_note(): a short note appended to the customer's message naming the weekday of every explicit date in it
  ("5 January 2027 is a Tuesday"), flagging a weekday that does not match, and the clock times asked for.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december"]

#: weekday names without tone marks or dots under letters (see _plain) -> English
_NATIVE = {
    # Yorùbá (with and without "ọjọ́")
    "aje": "Monday", "isegun": "Tuesday", "iru": "Wednesday", "ojoru": "Wednesday", "ojobo": "Thursday",
    "eti": "Friday", "abameta": "Saturday", "aiku": "Sunday", "ojo aiku": "Sunday", "ojo isegun": "Tuesday",
    "ojo aje": "Monday", "ojo eti": "Friday", "ojo abameta": "Saturday",
    # Hausa
    "litinin": "Monday", "talata": "Tuesday", "laraba": "Wednesday", "alhamis": "Thursday", "juma'a": "Friday",
    "jumma'a": "Friday", "asabar": "Saturday", "lahadi": "Sunday",
    # Igbo
    "monde": "Monday", "tuzde": "Tuesday", "wenezde": "Wednesday", "tozde": "Thursday", "fraide": "Friday",
    "satode": "Saturday", "sonde": "Sunday",
}
#: names too short or too common to replace in a message with no Yorùbá letters at all
_SHORT = {"aje", "eti", "iru", "aiku", "monde", "sonde"}
_NATIVE_RE = re.compile(r"\b(" + "|".join(sorted((re.escape(k) for k in _NATIVE), key=len, reverse=True)) + r")\b")


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn").replace("\u2019", "'")


def english_weekdays(text: str) -> str:
    """The message with Yorùbá/Hausa/Igbo weekday names replaced by English ones; unchanged when it has none.

    Matching ignores tone marks and dots under letters, so "ọjọ́ Ìṣẹ́gun" and "ojo isegun" both become "Tuesday"."""
    if not text:
        return text
    # the text without marks, and for each of its letters the position of the character it came from
    plain_chars, where = [], []
    for i, ch in enumerate(text):
        for base in unicodedata.normalize("NFD", ch):
            if unicodedata.category(base) != "Mn":
                plain_chars.append(base.replace("\u2019", "'"))
                where.append(i)
    lowered = "".join(plain_chars).lower()
    ascii_only = all(ord(c) < 128 for c in text)
    out, last = [], 0
    for m in _NATIVE_RE.finditer(lowered):
        if ascii_only and m.group(1) in _SHORT:
            continue  # "eti", "aje"... in a plain-ASCII message are too likely to be something else
        start, end = where[m.start()], where[m.end() - 1] + 1
        # keep the marks that belong to the last replaced letter
        while end < len(text) and unicodedata.category(text[end]) == "Mn":
            end += 1
        out.append(text[last:start])
        out.append(_NATIVE[m.group(1)])
        last = end
    if not out:
        return text
    out.append(text[last:])
    return "".join(out)


_DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + "|".join(_MONTHS) + r"|" +
                        "|".join(m[:3] for m in _MONTHS) + r")\b\.?(?:,?\s+(\d{4}))?", re.I)
_MONTH_DAY = re.compile(r"\b(" + "|".join(_MONTHS) + r"|" + "|".join(m[:3] for m in _MONTHS) +
                        r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", re.I)
_WEEKDAY_RE = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")\b", re.I)
_TIME_RE = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)|\b(\d{1,2})[:.](\d{2})\b", re.I)


def _month_index(name: str) -> int:
    name = name.lower().rstrip(".")
    for i, m in enumerate(_MONTHS):
        if name == m or name == m[:3]:
            return i + 1
    raise ValueError(name)


def _dates(text: str, today: date) -> list[date]:
    found: list[date] = []
    for m in _DAY_MONTH.finditer(text):
        day, month, year = int(m.group(1)), _month_index(m.group(2)), m.group(3)
        found.append(_resolve(day, month, year, today))
    for m in _MONTH_DAY.finditer(text):
        day, month, year = int(m.group(2)), _month_index(m.group(1)), m.group(3)
        found.append(_resolve(day, month, year, today))
    out: list[date] = []
    for d in found:
        if d and d not in out:
            out.append(d)
    return out


def _resolve(day: int, month: int, year: str | None, today: date):
    try:
        if year:
            return date(int(year), month, day)
        d = date(today.year, month, day)
        return d if d >= today else date(today.year + 1, month, day)
    except ValueError:
        return None


def _times(text: str) -> list[str]:
    out = []
    for m in _TIME_RE.finditer(text):
        if m.group(3):
            hour, minute = int(m.group(1)), int(m.group(2) or 0)
            pm = m.group(3).lower().startswith("p")
            if hour > 12 or minute > 59:
                continue
            hour = (hour % 12) + (12 if pm else 0)
        else:
            hour, minute = int(m.group(4)), int(m.group(5))
            if hour > 23 or minute > 59:
                continue
        t = f"{hour:02d}:{minute:02d}"
        if t not in out:
            out.append(t)
    return out


def _fmt(d: date) -> str:
    return f"{_WEEKDAYS[d.weekday()]} {d.day} {_MONTHS[d.month - 1].title()} {d.year}"


def date_note(texts: list[str], tz_name: str | None, now: datetime | None = None) -> str:
    """A note for the model about the explicit dates and clock times in the customer's message ("" when none).

    ``texts`` are the forms of one message (the original and its English translation): a date or time found in
    either counts, so a translation that lost "5 January" does not lose the date."""
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:  # noqa: BLE001 - unknown zone name
        tz = ZoneInfo("UTC")
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    dates: list[date] = []
    weekdays: list[str] = []
    times: list[str] = []
    for text in texts:
        if not text:
            continue
        for d in _dates(text, today):
            if d not in dates:
                dates.append(d)
        for w in _WEEKDAY_RE.findall(text):
            if w.title() not in weekdays:
                weekdays.append(w.title())
        for t in _times(text):
            if t not in times:
                times.append(t)
    if not dates and not times:
        return ""
    parts = []
    if dates:
        parts.append("the date" + ("s" if len(dates) > 1 else "") + " in it: " + "; ".join(_fmt(d) for d in dates))
        named = {_WEEKDAYS[d.weekday()] for d in dates}
        wrong = [w for w in weekdays if w not in named]
        if wrong and len(dates) == 1:
            parts.append(f"they also wrote {', '.join(wrong)}, which does not match: {_fmt(dates[0])} is a "
                         f"{_WEEKDAYS[dates[0].weekday()]}. Use the date they wrote, or ask which they meant")
        past = [d for d in dates if d < today]
        if past:
            parts.append("in the past: " + ", ".join(_fmt(d) for d in past) + ". Ask them to choose a new date")
    if times:
        parts.append("the time" + ("s" if len(times) > 1 else "") + " asked for: " + ", ".join(times)
                     + ". Book exactly that time; if it is not free, say so and offer the nearest free times")
    return "[Worked out by the system, not written by the customer: " + ". ".join(p[0].upper() + p[1:] for p in parts) + ".]"
