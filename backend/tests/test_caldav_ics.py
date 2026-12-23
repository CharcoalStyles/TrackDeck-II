from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent.settings import settings
from utils import caldav_client
from utils.caldav_client import parse_ics

VEVENT = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:abc-123
DTSTART:20260913T050000Z
DTEND:20260913T053000Z
SUMMARY:Kitchen dishes
{extra}END:VEVENT
END:VCALENDAR"""


@pytest.fixture(autouse=True)
def canberra(monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")


def ics(*events):
    body = "".join(f"BEGIN:VEVENT\n{e.strip()}\nEND:VEVENT\n" for e in events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\n{body}END:VCALENDAR"


def test_parse_ics_defaults_generated_to_false():
    event = parse_ics(VEVENT.format(extra=""))
    assert event["generated"] is False


def test_parse_ics_reads_generated_block_marker():
    event = parse_ics(VEVENT.format(extra="X-GENERATED-BLOCK:TRUE\n"))
    assert event["generated"] is True


@pytest.mark.parametrize("start, expected", [
    ("DTSTART:20270115T080000Z", "20270115T080000Z"),
    ("DTSTART;TZID=Australia/Sydney:20270115T190000", "20270115T080000Z"),
    ("DTSTART;TZID=Australia/Perth:20270115T160000", "20270115T080000Z"),
    ("DTSTART;TZID=AUS Eastern Standard Time:20270115T190000", "20270115T080000Z"),  # Outlook
    ("DTSTART:20270115T190000", "20270115T080000Z"),  # no zone: local time
    ("DTSTART;TZID=Nowhere/Known:20270115T190000", "20270115T080000Z"),
])
def test_every_way_of_writing_a_start_time_is_understood(start, expected):
    assert parse_ics(ics(f"UID:a\nSUMMARY:Film\n{start}\nDURATION:PT2H"))["start"] == expected


def test_all_day_event_and_text_escapes():
    event = parse_ics(ics("UID:a\nSUMMARY:Pack\\, then go\nDTSTART;VALUE=DATE:20270126"))
    assert (event["all_day"], event["start"], event["end"]) == (True, "20270126", "20270127")
    assert event["summary"] == "Pack, then go"


def test_own_reminders_become_minutes_before_the_start():
    alarm = "BEGIN:VALARM\nACTION:DISPLAY\nTRIGGER{}\nEND:VALARM\n"
    event = parse_ics(VEVENT.format(extra="".join(alarm.format(t) for t in (
        ":-PT30M", ":-P1W", ";RELATED=END:-PT40M", ";VALUE=DATE-TIME:20260913T040000Z", ":PT5M",
    ))))
    assert event["alarm_minutes"] == [10080, 60, 30, 10]


@pytest.fixture
def server(monkeypatch):
    """Answers the CalDAV range query with whatever resources the test sets."""
    seen = SimpleNamespace(resources=[], body="")

    def request(method, url, data=None, **kwargs):
        seen.body = data
        rows = "".join(
            f"<d:response><d:href>/{i}.ics</d:href><c:calendar-data><![CDATA[{r}]]></c:calendar-data></d:response>"
            for i, r in enumerate(seen.resources))
        xml = f'<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{rows}</d:multistatus>'
        return SimpleNamespace(status_code=207, content=xml.encode(), text=xml)

    monkeypatch.setattr(caldav_client.requests, "request", request)
    return seen


def starts(start, end):
    result = caldav_client.get_events_in_range(start, end)
    assert result["success"]
    return sorted(e["start"] for e in result["events"])


def test_repeating_event_keeps_local_time_across_daylight_saving_and_honours_changes(server):
    series = ("UID:s\nSUMMARY:Swim\nDTSTART;TZID=Australia/Sydney:20270320T090000\nDURATION:PT1H\n"
              "RRULE:FREQ=WEEKLY\nEXDATE;TZID=Australia/Sydney:20270327T090000")
    moved = ("UID:s\nSUMMARY:Swim\nRECURRENCE-ID;TZID=Australia/Sydney:20270403T090000\n"
             "DTSTART;TZID=Australia/Sydney:20270403T110000\nDURATION:PT1H")
    server.resources = [ics(series, moved)]
    # 9am is 22:00Z before the clocks change on 4 April 2027, and 23:00Z after.
    assert starts("20270319T000000Z", "20270417T130000Z") == [
        "20270319T220000Z", "20270403T000000Z", "20270409T230000Z", "20270416T230000Z"]
    events = caldav_client.get_events_in_range("20270319T000000Z", "20270417T130000Z")["events"]
    assert all(e["rrule"] == "FREQ=WEEKLY" for e in events)


def test_range_is_exact_for_all_day_and_zoneless_events(server):
    server.resources = [
        ics("UID:a\nSUMMARY:Yesterday\nDTSTART;VALUE=DATE:20270125"),
        ics("UID:b\nSUMMARY:Today\nDTSTART;VALUE=DATE:20270126"),
        ics("UID:c\nSUMMARY:Early\nDTSTART:20270126T070000\nDURATION:PT1H"),
        ics("UID:d\nSUMMARY:Tomorrow\nDTSTART:20270127T070000\nDURATION:PT1H"),
    ]
    # 26 January in Canberra
    assert starts("20270125T130000Z", "20270126T130000Z") == ["20270125T200000Z", "20270126"]
    assert 'start="20270124T130000Z" end="20270127T130000Z"' in server.body


def test_cancelled_events_are_left_out_and_a_broken_one_hides_nothing(server):
    server.resources = [
        ics("UID:a\nSUMMARY:Off\nSTATUS:CANCELLED\nDTSTART:20270126T000000Z\nDURATION:PT1H"),
        "not a calendar",
        ics("UID:b\nSUMMARY:On\nDTSTART:20270126T010000Z\nDURATION:PT1H"),
    ]
    assert starts("20270126T000000Z", "20270127T000000Z") == ["20270126T010000Z"]


def test_event_bounds_of_an_all_day_event_are_local_midnights():
    start, end = caldav_client.event_bounds({"all_day": True, "start": "20270126", "end": "20270127"})
    assert start.astimezone(timezone.utc) == datetime(2027, 1, 25, 13, tzinfo=timezone.utc)
    assert (end - start).days == 1


def test_saving_an_event_writes_its_reminders_and_reports_the_change(monkeypatch):
    put, changes = {}, []
    monkeypatch.setattr(caldav_client.requests, "put", lambda url, data, **k: (
        put.update(body=data), SimpleNamespace(status_code=201))[1])
    monkeypatch.setattr(caldav_client, "on_change", lambda: changes.append(1))
    caldav_client.create_or_update_event("u", "Film", "20270115T080000Z", "20270115T100000Z", alarm_minutes=[1440, 30])
    assert parse_ics(put["body"])["alarm_minutes"] == [1440, 30] and changes == [1]
