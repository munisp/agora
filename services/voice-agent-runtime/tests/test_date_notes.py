"""2027-01-01 e2e: "ọjọ́ Ìṣẹ́gun, 5 January" (Tuesday 5 January) was booked as Saturday 2 January."""
from datetime import datetime, timezone

from app.date_notes import date_note, english_weekdays

NOW = datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc)


def test_native_weekday_names_become_english():
    assert english_weekdays("ní ọjọ́ Ìṣẹ́gun, 5 January") == "ní Tuesday, 5 January"
    assert english_weekdays("ranar Talata 5 ga Janairu") == "ranar Tuesday 5 ga Janairu"
    assert english_weekdays("Please book me on Tuesday") == "Please book me on Tuesday"
    assert english_weekdays("I ate eti today") == "I ate eti today"  # short names only count with Yorùbá letters


def test_note_names_the_weekday_and_flags_a_mismatch():
    note = date_note(["Saturday 5 January at 11am please"], "Africa/Lagos", now=NOW)
    assert "Tuesday 5 January 2027" in note
    assert "They also wrote Saturday, which does not match" in note
    assert "11:00" in note and "Book exactly that time" in note


def test_note_reads_dates_from_the_original_when_the_translation_lost_them():
    note = date_note(["Ẹ ṣètò fún mi ní Tuesday, 5 January, ní agogo 11:00", "Please book me on Saturday"],
                     "Africa/Lagos", now=NOW)
    assert "Tuesday 5 January 2027" in note and "11:00" in note


def test_no_dates_no_note():
    assert date_note(["What are your office hours?"], "Africa/Lagos", now=NOW) == ""
    assert "January 2027" in date_note(["January 6th"], "Africa/Lagos", now=NOW)
