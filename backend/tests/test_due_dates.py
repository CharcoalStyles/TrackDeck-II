from datetime import date

import pytest

from utils.due_dates import find_due, human

TUE = date(2026, 12, 22)
FRI = date(2026, 12, 25)


@pytest.mark.parametrize("text, today, due", [
    ("pick up nappies sometime before the end of the week", TUE, date(2026, 12, 27)),
    ("call the dentist by Friday", TUE, FRI),
    ("post the parcel before Friday", TUE, date(2026, 12, 24)),
    ("post the parcel before Friday", FRI, date(2026, 12, 31)),
    ("pay rego by tomorrow", TUE, date(2026, 12, 23)),
    ("return the books by the 28th", TUE, date(2026, 12, 28)),
    ("return the books by the 3rd", TUE, date(2027, 1, 3)),
    ("tidy the study sometime this week", TUE, date(2026, 12, 27)),
])
def test_deadlines(text, today, due):
    assert find_due(text, today) == due


@pytest.mark.parametrize("text", [
    "buy milk", "I saw Sam on Friday", "gig at Funtime Pony Saturday", "book by Terry Pratchett",
    "drop by 2nd street", "stand by me", "walk before breakfast",
])
def test_no_deadline(text):
    assert find_due(text, TUE) is None


def test_human():
    assert human(TUE, TUE) == "today"
    assert human(date(2026, 12, 23), TUE) == "tomorrow"
    assert human(date(2026, 12, 27), TUE) == "Sunday 27 December"
