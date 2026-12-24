"""Emails -> the events they state exactly (utils/mail_parse.py)."""
import json
from datetime import datetime, timezone
from email.message import EmailMessage

import pytest

from agent.settings import settings
from utils import mail_parse
from utils.caldav_client import parse_ics

INVITE = """BEGIN:VCALENDAR
METHOD:{method}
PRODID:-//Outlook//EN
VERSION:2.0
BEGIN:VTIMEZONE
TZID:AUS Eastern Standard Time
BEGIN:STANDARD
DTSTART:16010101T030000
TZOFFSETFROM:+1100
TZOFFSETTO:+1000
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=4
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:16010101T020000
TZOFFSETFROM:+1000
TZOFFSETTO:+1100
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=10
END:DAYLIGHT
END:VTIMEZONE
BEGIN:VEVENT
UID:040000/008200E0@outlook
SEQUENCE:{sequence}
ORGANIZER;CN=Sam:mailto:sam@example.com
ATTENDEE;RSVP=TRUE:mailto:me@example.com
SUMMARY:Planning
LOCATION:Room 2
DTSTART;TZID=AUS Eastern Standard Time:{start}
DTEND;TZID=AUS Eastern Standard Time:20270306T110000
{extra}END:VEVENT
END:VCALENDAR
"""


def invite(method="REQUEST", sequence=0, start="20270306T100000", extra=""):
    return INVITE.format(method=method, sequence=sequence, start=start, extra=extra).replace("\n", "\r\n")


def mail(text="Hello", html=None, ics=None, **headers):
    message = EmailMessage()
    for name, value in {"From": "Box Office <tickets@example.com>", "To": "me@example.com", "Subject": "Hi",
                        "Date": "Thu, 24 Dec 2026 09:00:00 +1100", "Message-ID": "<1@example.com>", **headers}.items():
        message[name.replace("_", "-")] = value
    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")
    if ics:
        message.add_attachment(ics.encode(), maintype="text", subtype="calendar", filename="invite.ics")
    return message.as_bytes()


def found(**kwargs):
    return mail_parse.exact_events(mail_parse.parse_email(mail(**kwargs)))


def ld(data):
    return f'<html><script type="application/ld+json">{json.dumps(data)}</script><p>Hi</p></html>'


@pytest.fixture(autouse=True)
def canberra(monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")


def test_an_invitation_keeps_its_time_zone_and_drops_the_people():
    [event] = found(ics=invite())
    assert (event.title, event.location, event.origin) == ("Planning", "Room 2", "attachment")
    assert event.start == "20270305T230000Z"  # 10 AM in summer time
    assert "ATTENDEE" not in event.ics and "ORGANIZER" not in event.ics and "METHOD" not in event.ics
    assert "VTIMEZONE" in event.ics
    assert parse_ics(event.ics)["uid"] == event.uid
    assert "/" not in event.uid


def test_a_cancellation_and_a_reply():
    [event] = found(ics=invite(method="CANCEL", sequence=2))
    assert event.cancelled and event.sequence == 2
    assert event.key == found(ics=invite())[0].key
    assert found(ics=invite(method="REPLY")) == []


def test_a_change_to_one_occurrence_is_told_apart():
    [event] = found(ics=invite(extra="RECURRENCE-ID;TZID=AUS Eastern Standard Time:20270306T090000\n"))
    assert event.occurrence
    alone = mail_parse.standalone(event)
    assert "RECURRENCE-ID" not in alone.ics and alone.uid != event.uid and alone.uid in alone.ics


def test_a_broken_attachment_is_skipped():
    assert found(ics="BEGIN:VCALENDAR\nnonsense") == []


def test_a_film_ticket_as_json_ld():
    [event] = found(html=ld({
        "@context": "http://schema.org", "@type": "EventReservation", "reservationNumber": "E123",
        "reservationStatus": "http://schema.org/Confirmed",
        "reservationFor": {
            "@type": "ScreeningEvent", "name": "Metropolis", "startDate": "2027-03-06T19:00:00+11:00",
            "location": {"@type": "Place", "name": "Arc Cinema",
                         "address": {"@type": "PostalAddress", "streetAddress": "McCoy Circuit", "addressLocality": "Acton"}},
        },
    }))
    assert (event.title, event.start, event.end) == ("Metropolis", "20270306T080000Z", "20270306T100000Z")
    assert event.location == "Arc Cinema, McCoy Circuit, Acton"
    assert event.type == "show" and event.origin == "booking" and "E123" in event.ics


def test_flights_a_leg_each():
    def leg(number, origin, target, day):
        return {"@type": "FlightReservation", "reservationNumber": "ABC123", "reservationFor": {
            "@type": "Flight", "flightNumber": number, "airline": {"iataCode": "QF"},
            "departureAirport": {"name": origin, "iataCode": origin}, "departureTime": f"2027-03-{day}T08:00:00+11:00",
            "arrivalAirport": {"name": target, "iataCode": target}, "arrivalTime": f"2027-03-{day}T09:00:00+11:00"}}

    events = found(html=ld([leg("801", "CBR", "SYD", "10"), leg("802", "SYD", "CBR", "12")]))
    assert [e.title for e in events] == ["Flight QF801: CBR to SYD", "Flight QF802: SYD to CBR"]
    assert events[0].type == "travel" and events[0].key != events[1].key


def test_a_hotel_as_microdata():
    [event] = found(html="""
      <div itemscope itemtype="http://schema.org/LodgingReservation">
        <meta itemprop="reservationNumber" content="H9">
        <div itemprop="reservationFor" itemscope itemtype="http://schema.org/LodgingBusiness">
          <span itemprop="name">Hotel <b>Kurrajong</b></span><br>
          <div itemprop="address" itemscope itemtype="http://schema.org/PostalAddress">
            <span itemprop="streetAddress">8 National Circuit</span></div>
        </div>
        <time itemprop="checkinDate" datetime="2027-03-10T14:00:00">10 March</time>
        <link itemprop="reservationStatus" href="http://schema.org/ReservationCancelled"/>
      </div>""")
    assert event.title == "Check in at Hotel Kurrajong" and event.start == "20270310T030000Z"
    assert event.location == "Hotel Kurrajong, 8 National Circuit" and event.cancelled


def test_an_advertised_event_is_not_a_booking():
    event = {"@type": "MusicEvent", "name": "Some Band", "startDate": "2027-03-06"}
    [listing] = found(html=ld({"@graph": [event]}))
    assert listing.origin == "listing" and listing.all_day and (listing.start, listing.end) == ("20270306", "20270307")
    # With a real booking beside it, it is only decoration.
    booking = {"@type": "EventReservation", "reservationNumber": "1", "reservationFor": event}
    assert [e.origin for e in found(html=ld([event, booking]))] == ["booking"]


@pytest.mark.parametrize("bad", ["{not json", "[]", '{"@type": "EventReservation"}',
                                 '{"@type": "EventReservation", "reservationFor": {"name": "X", "startDate": "soon"}}',
                                 '{"@type": ["Event"], "name": {"a": 1}, "startDate": 5}', "null", '"text"'])
def test_bad_booking_data_is_skipped(bad):
    assert found(html=f'<script type="application/ld+json">{bad}</script>') == []


def test_reads_awkward_messages():
    message = mail_parse.parse_email(
        b"From: a@b.c\r\nContent-Type: text/plain; charset=made-up\r\nDate: nonsense\r\n\r\ncaf\xc3\xa9"
    )
    assert message.text == "café" and message.message_id.startswith("sha256:")
    assert abs((datetime.now(timezone.utc) - message.sent).total_seconds()) < 60


def test_html_is_read_when_the_plain_part_is_a_stub():
    message = mail_parse.parse_email(mail(
        text="View online", html="<style>x{}</style><h1>Your booking</h1><table><tr><td>Sat</td><td>7&nbsp;pm</td></tr></table>"
        "<p>We look forward to seeing you at the cinema</p>", List_Unsubscribe="<mailto:x@y.z>"))
    assert message.text.splitlines()[:2] == ["Your booking", "Sat 7 pm"] and message.bulk


def test_the_source_note_is_added_to_the_description():
    [event] = found(ics=invite(extra="DESCRIPTION:Bring notes\n"))
    note = parse_ics(mail_parse.add_source_note(event.ics, "Subj", "Sam", "https://x.y"))["description"]
    assert note == 'Bring notes\n\nFrom email: "Subj" from Sam\nhttps://x.y'
