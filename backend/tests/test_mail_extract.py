"""Events the model reads out of prose, and the checks on its answer."""
import json
from datetime import date, datetime, timezone

import pytest

from agent.settings import settings
from utils import mail_extract

SENT = date(2026, 12, 24)  # a Thursday
TEXT = "Hi Aaron,\nYour booking is confirmed for Metropolis at Arc Cinema.\nSaturday 6 March 2027, 7.00pm. See you there!"


@pytest.fixture(autouse=True)
def canberra(monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")


def raw(**changes):
    return {"title": "Metropolis", "date": "2027-03-06", "start": "19:00", "end": None, "location": "Arc Cinema",
            "quote": "Saturday 6 March 2027, 7.00pm", **changes}


def check(text=TEXT, **changes):
    return mail_extract.check_event(raw(**changes), "m1", "Your booking", text, SENT)


def test_a_backed_up_event_passes():
    event = check()
    assert (event.start, event.location, event.time_guessed) == ("20270306T080000Z", "Arc Cinema", False)
    assert "TENTATIVE" not in event.ics


@pytest.mark.parametrize("changes", [
    {"quote": "Sunday 7 March"},  # not in the email
    {"quote": "Your booking is confirmed"},  # in it, but no date
    {"date": "2027-03-07"},  # not the day quoted
    {"date": "2027-04-06"},
    {"date": "soon"}, {"date": None}, {"title": ""}, {"quote": ""}, {"quote": "..."},
])
def test_an_event_the_email_does_not_back_up_is_dropped(changes):
    with pytest.raises(mail_extract.NotBackedUp):
        check(**changes)


def test_details_the_email_does_not_have():
    event = check(start="18:30", location="Dendy")
    assert event.time_guessed and "STATUS:TENTATIVE" in event.ics and event.location == ""
    assert check(start=None).all_day


@pytest.mark.parametrize("quote,day,ok", [
    ("dinner tomorrow?", date(2026, 12, 25), True),
    ("dinner tomorrow?", date(2026, 12, 26), False),
    ("drinks tonight", SENT, True),
    ("on Saturday", date(2026, 12, 26), True),
    ("on Saturday", date(2027, 3, 6), False),
    ("Saturday 6 March", date(2026, 12, 26), False),
    ("6/3/27", date(2027, 3, 6), True),
    ("March 6th", date(2027, 3, 6), True),
    ("March 16th", date(2027, 3, 6), False),
    ("7 March at 6pm", date(2027, 3, 6), False),
    ("5 to 7 March", date(2027, 3, 5), True),
    ("2027-03-06", date(2027, 3, 6), True),
    ("6 March 2027 7pm", date(2027, 3, 7), False),
])
def test_what_a_quote_can_mean(quote, day, ok):
    assert mail_extract.quote_backs_date(quote, day, SENT) is ok


@pytest.mark.parametrize("text,clock,ok", [
    ("7pm", (19, 0), True), ("7:00 PM", (19, 0), True), ("7.30 p.m.", (19, 30), True), ("19:30", (19, 30), True),
    ("6:30 for 7:00", (19, 0), True), ("noon", (12, 0), True), ("17pm", (19, 0), False), ("7am", (19, 0), False),
    ("7:30am", (19, 30), False), ("at 9", (9, 0), False),
])
def test_times_as_written(text, clock, ok):
    assert mail_extract.time_is_written(text, datetime(2027, 3, 6, *clock)) is ok


def test_which_emails_reach_the_model():
    likely = lambda *args, bulk: mail_extract.looks_like_booking(*args, bulk).worth_reading
    assert likely("Your booking", TEXT, bulk=True)
    assert likely("BBQ", "Want to come over for lunch on Sunday?", bulk=False)
    assert not likely("Weekly news", "Our sale event ends Sunday 27 December", bulk=True)
    assert not likely("Invoice", "Amount due on 6 March", bulk=False)
    assert not likely("Your booking", "Thanks for choosing us", bulk=False)  # no date
    why = mail_extract.looks_like_booking("Your booking", "Thanks for choosing us", False).why
    assert why == 'It says "Your booking", but no date.'


def test_a_long_email_is_cut_around_its_dates():
    text = "\n".join(["filler line of text"] * 2000 + ["Doors", "Saturday 6 March", "7pm"] + ["more filler"] * 2000)
    cut = mail_extract.excerpt(text)
    assert len(cut) <= mail_extract.MAX_CHARS and "Doors\nSaturday 6 March\n7pm" in cut
    assert len(mail_extract.excerpt("x" * 50000)) <= mail_extract.MAX_CHARS


class FakeModel:
    def __init__(self, answer):
        self.answer = answer

    def invoke(self, prompt):
        self.prompt = prompt
        return type("R", (), {"content": self.answer})()


def test_read_events_finds_the_json_in_a_chatty_answer(monkeypatch):
    model = FakeModel("Thinking {hm}...\n```json\n" + json.dumps({"note": "A film.", "events": [raw(), raw(quote="made up")]}) + "\n```")
    monkeypatch.setattr(mail_extract, "get_writer_llm", lambda temperature: model)
    sent = datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc)
    reading = mail_extract.read_events("m1", "a@b.c", "Your booking", TEXT + " {braces}", sent)
    assert [e.title for e in reading.events] == ["Metropolis"] and reading.note == "A film."
    assert [r["why"] for r in reading.rejected] == ["The words it quoted are not in the email."]
    assert "Thursday 2026-12-24" in model.prompt  # the local day it was sent
    model.answer = "No events here."
    with pytest.raises(mail_extract.UnreadableAnswer):
        mail_extract.read_events("m1", "a@b.c", "Your booking", TEXT, sent)
