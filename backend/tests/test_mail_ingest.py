"""Email in, calendar events and questions out (jobs/mail_ingest.py)."""
import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import openai
import pytest
import requests
from fastapi.testclient import TestClient

import main
from agent.settings import settings
from jobs import mail_ingest
from tests.test_mail_parse import invite, ld, mail
from utils import alarms_store, caldav_client, mail_extract, mail_sources, mail_store
from utils.mail_sources import ImapSource, MessageRef

AUTH = {"auth": "test-token"}
FILM = {"@type": "EventReservation", "reservationNumber": "E1", "reservationFor": {
    "@type": "ScreeningEvent", "name": "Metropolis", "startDate": "2027-03-06T19:00:00+11:00"}}
PROSE = "Lunch at ours on Saturday 9 January at 12:30pm, come along!"
ANSWER = {"title": "Lunch", "date": "2027-01-09", "start": "12:30", "end": None, "location": None,
          "quote": "Saturday 9 January at 12:30pm"}


class FakeSource:
    account, address = "personal", "me@example.com"

    def __init__(self):
        self.mails, self.down = [], False

    @contextmanager
    def session(self):
        if self.down:
            raise mail_sources.MailError("no route")
        yield self

    def list_new(self, cursor):
        for i in range(int(cursor or 0), len(self.mails)):
            yield MessageRef(id=str(i), cursor=str(i + 1))

    def get(self, ref):
        return self.mails[int(ref.id)]


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A calendar held in a dict, a mailbox in a list, and a scripted model."""
    monkeypatch.setenv("EVENT_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")
    monkeypatch.setattr(settings, "public_base_url", "https://td.example/")
    mail_store.init_db()
    alarms_store.init_db()
    w = type("World", (), {})()
    w.calendar, w.calendar_down, w.pushes, w.answers, w.asked = {}, False, [], [], []
    w.source = FakeSource()

    def guard():
        if w.calendar_down:
            raise requests.ConnectionError("down")

    def save(uid, ics):
        guard()
        w.calendar[uid] = ics

    def get(uid):
        guard()
        return w.calendar.get(uid)

    def between(start, end):
        guard()
        a, b = (datetime.strptime(t, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) for t in (start, end))
        return {"success": True, "events": [e for i in w.calendar.values() for e in caldav_client._events_in_resource(i, a, b)]}

    def delete(uid):
        guard()
        return {"success": True} if w.calendar.pop(uid, None) else {"success": False, "message": "Event did not exist."}

    class Model:
        def invoke(self, prompt):
            w.asked.append(prompt)
            answer = w.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return type("R", (), {"content": json.dumps({"note": "Because.", "events": answer})})()

    monkeypatch.setattr(caldav_client, "save_ics", save)
    monkeypatch.setattr(caldav_client, "get_ics", get)
    monkeypatch.setattr(caldav_client, "get_events_in_range", between)
    monkeypatch.setattr(caldav_client, "delete_event", delete)
    monkeypatch.setattr(mail_sources, "configured_sources", lambda: [w.source])
    monkeypatch.setattr(mail_extract, "get_writer_llm", lambda temperature: Model())
    monkeypatch.setattr(mail_ingest, "send_gotify", lambda *args: w.pushes.append(args))
    monkeypatch.setattr(mail_ingest, "notify_error", lambda *args: w.pushes.append(("ERROR", *args)))
    w.n = 0

    def receive(**kwargs):
        w.n += 1
        w.source.mails.append(mail(**{"Message-ID": f"<{w.n}@x>", **kwargs}))
        asyncio.run(mail_ingest.check_mail())

    w.receive = receive
    w.run = lambda: asyncio.run(mail_ingest.check_mail())
    w.events = lambda: [caldav_client.parse_ics(i) for i in w.calendar.values()]
    w.outcome = lambda: mail_store.db.connect().execute(
        "SELECT outcome FROM mail_seen ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    return w


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    from freezegun import freeze_time
    with freeze_time("2026-12-24 00:00:00"):
        yield


def test_a_booking_goes_straight_on_the_calendar_once(world):
    world.receive(html=ld(FILM), Subject="Your ticket")
    [event] = world.events()
    assert event["summary"] == "Metropolis" and event["uid"].startswith("mail-")
    assert 'From email: "Your ticket"' in event["description"]
    # The title says nothing, the booking data says it is a film.
    assert alarms_store.get_overrides()[event["uid"]]["type"] == "show"
    [push] = world.pushes
    assert push[0] == "On your calendar from email" and "Metropolis, Saturday 6 March 2027, 7:00 PM" in push[1]
    world.receive(html=ld(FILM), Subject="Reminder")
    assert len(world.events()) == 1 and len(world.pushes) == 1 and world.outcome() == "known"
    assert world.asked == []


def test_a_booking_already_added_by_hand_is_left_alone(world):
    world.calendar["mine"] = invite(start="20270306T191500").replace("SUMMARY:Planning", "SUMMARY:metropolis at the arc") \
        .replace("20270306T110000", "20270306T210000")
    world.receive(html=ld(FILM))
    assert list(world.calendar) == ["mine"] and world.outcome() == "known"


def test_an_invitation_is_moved_then_cancelled(world):
    world.receive(ics=invite())
    [uid] = world.calendar
    world.receive(ics=invite(sequence=1, start="20270306T103000"))
    assert [e["start"] for e in world.events()] == ["20270305T233000Z"] and world.outcome() == "updated"
    world.receive(ics=invite(sequence=0))  # an older copy arriving late
    assert [e["start"] for e in world.events()] == ["20270305T233000Z"]

    world.receive(ics=invite(method="CANCEL", sequence=2, start="20270306T103000"))
    assert uid in world.calendar  # asked, not done
    [question] = mail_ingest.waiting_for_answer()
    assert question["action"] == "cancel" and world.pushes[-1][0] == "Take this off your calendar?"
    world.receive(ics=invite(method="CANCEL", sequence=2, start="20270306T103000"))
    assert len(mail_ingest.waiting_for_answer()) == 1
    mail_ingest.approve(question["id"])
    assert world.calendar == {} and mail_ingest.morning_section() == ""


def test_an_event_the_user_deleted_stays_deleted(world):
    world.receive(ics=invite())
    world.calendar.clear()
    world.receive(ics=invite(sequence=1, start="20270306T103000"))
    assert world.calendar == {}


def test_one_occurrence_of_a_series(world):
    world.receive(ics=invite(extra="RRULE:FREQ=WEEKLY;COUNT=3\n"))
    moved = "RECURRENCE-ID;TZID=AUS Eastern Standard Time:20270313T100000\n"
    world.receive(ics=invite(sequence=1, start="20270313T103000", extra=moved).replace("20270306T110000", "20270313T113000"))
    span = ("20270301T000000Z", "20270401T000000Z")
    starts = lambda: sorted(e["start"] for e in caldav_client.get_events_in_range(*span)["events"])
    assert starts() == ["20270305T230000Z", "20270312T233000Z", "20270319T230000Z"]
    gone = "RECURRENCE-ID;TZID=AUS Eastern Standard Time:20270320T100000\n"
    world.receive(ics=invite("CANCEL", 2, "20270320T100000", gone).replace("20270306T110000", "20270320T110000"))
    [question] = mail_ingest.waiting_for_answer()
    mail_ingest.approve(question["id"])
    assert starts() == ["20270305T230000Z", "20270312T233000Z"]


def test_an_occurrence_of_an_unknown_series_stands_alone(world):
    extra = "RECURRENCE-ID;TZID=AUS Eastern Standard Time:20270306T100000\n"
    world.receive(ics=invite(extra=extra))
    [event] = world.events()
    assert event["start"] == "20270305T230000Z" and "RECURRENCE-ID" not in next(iter(world.calendar.values()))


def test_past_events_are_ignored(world):
    world.receive(ics=invite(start="20261201T100000").replace("20270306T110000", "20261201T110000"))
    assert world.calendar == {} and world.outcome() == "past"


def test_what_the_model_reads_waits_for_a_yes(world):
    world.answers.append([ANSWER])
    world.receive(text=PROSE)
    assert world.calendar == {}
    [question] = mail_ingest.waiting_for_answer()
    title, text, _, link = world.pushes[0]
    assert title == "Is this one of yours?" and "Lunch, Saturday 9 January 2027, 12:30 PM" in text
    assert link == f"https://td.example/static/mail-event.html?id={question['id']}"
    assert "waiting for your yes or no: Lunch" in mail_ingest.morning_section()
    mail_ingest.approve(question["id"])
    assert [e["summary"] for e in world.events()] == ["Lunch"]
    assert mail_ingest.morning_section() == "- Lunch, Saturday 9 January 2027, 12:30 PM"
    with pytest.raises(mail_ingest.AlreadyDecided):
        mail_ingest.approve(question["id"])


def test_a_dismissed_event_is_not_asked_about_again(world):
    world.answers += [[ANSWER], [ANSWER]]
    world.receive(text=PROSE)
    mail_ingest.dismiss(mail_ingest.waiting_for_answer()[0]["id"])
    world.receive(text=PROSE)
    assert mail_ingest.waiting_for_answer() == [] and len(world.pushes) == 1


def test_a_real_booking_settles_an_open_question(world):
    world.answers.append([{"title": "Metropolis screening", "date": "2027-03-06", "start": "19:00", "quote": "6 March"}])
    world.receive(text="Your booking: Metropolis screening, 6 March, 7pm")
    assert len(mail_ingest.waiting_for_answer()) == 1
    world.receive(html=ld(FILM))
    assert mail_ingest.waiting_for_answer() == [] and len(world.calendar) == 1


def test_an_advertised_event_is_asked_about(world):
    world.receive(html=ld(FILM["reservationFor"]))
    assert world.calendar == {} and len(mail_ingest.waiting_for_answer()) == 1 and world.asked == []


def _offline():
    return openai.APIConnectionError(request=httpx.Request("POST", "http://mini"))


def test_nothing_is_lost_while_lm_studio_is_off(world):
    world.answers += [_offline()] * 8
    world.receive(text=PROSE)
    for _ in range(7):
        world.run()
    assert mail_store.count_waiting() == 1
    world.answers = [[ANSWER]]
    world.run()
    assert mail_store.count_waiting() == 0 and len(mail_ingest.waiting_for_answer()) == 1


def test_an_email_the_model_cannot_read_is_given_up_on_and_shown(world):
    world.answers += ["not a list"] * mail_ingest.MODEL_ATTEMPTS
    world.receive(text=PROSE, Subject="Lunch?")
    for _ in range(mail_ingest.MODEL_ATTEMPTS):
        world.run()
    assert mail_store.count_waiting() == 0
    [mail_] = mail_store.list_seen(("failed",))
    assert mail_["subject"] == "Lunch?" and "UnreadableAnswer" in mail_["detail"]["error"]
    assert "not a list" in mail_["detail"]["answer"]


def test_nothing_is_lost_while_the_calendar_is_off(world):
    world.calendar_down = True
    world.receive(html=ld(FILM))
    assert mail_store.get_account("personal")["cursor"] is None
    assert "calendar did not answer" in mail_store.get_account("personal")["error"]
    world.calendar_down = False
    world.run()
    assert len(world.calendar) == 1 and mail_store.get_account("personal")["error"] is None


def test_a_mailbox_that_stays_down_is_reported_once(world):
    world.source.down = True
    for _ in range(mail_ingest.FAILURES_BEFORE_PUSH + 3):
        world.run()
    assert [p[0] for p in world.pushes] == ["ERROR"]


def test_a_strange_email_does_not_block_the_rest(world, monkeypatch):
    real = mail_ingest.mail_parse.parse_email
    monkeypatch.setattr(mail_ingest.mail_parse, "parse_email",
                        lambda raw: 1 / 0 if b"POISON" in raw else real(raw))
    world.source.mails.append(mail(text="POISON"))
    world.receive(html=ld(FILM))
    assert len(world.calendar) == 1


def test_sent_mail_is_skipped_but_mail_to_oneself_is_not(world):
    world.receive(html=ld(FILM), From="Me <me@example.com>", To="friend@example.com")
    assert world.calendar == {} and world.outcome() == "sent"
    world.receive(html=ld(FILM), From="Me <me@example.com>", To="me@example.com")
    assert len(world.calendar) == 1


def test_a_crowd_of_questions_is_one_push(world):
    world.receive(html=ld([{**FILM["reservationFor"], "name": name} for name in ("Alien", "Brazil", "Casablanca", "Dune")]))
    [push] = world.pushes
    assert push[0] == "4 events from email to check" and push[3] == "https://td.example/upcoming"


def test_the_log_says_what_happened_and_why(world, client):
    world.answers += [[ANSWER, {**ANSWER, "date": "2027-01-10"}], []]
    world.receive(html=ld(FILM), Subject="Ticket")
    world.receive(text=PROSE, Subject="Lunch")
    world.receive(text="Our next event might be Friday", Subject="Chat")
    world.receive(text="Hello", Subject="Hi")
    world.source.mails.append(None)
    world.run()
    assert client.get("/mail/log").status_code == 401
    log = client.get("/mail/log", headers=AUTH).json()
    assert log["counts"] == {"event": 1, "asked": 1, "known": 0, "nothing": 2, "waiting": 0, "failed": 1}
    by = {m["subject"]: m for m in log["mails"]}
    assert by["Ticket"]["found"][0]["why"] == "From the booking data in the email."
    lunch = by["Lunch"]
    assert lunch["outcome"] == "review" and lunch["found"][0]["quote"] == ANSWER["quote"]
    assert lunch["rejected"][0]["why"] == "The words it quoted don't mean that date."
    assert lunch["note"] == "Because." and "Lunch at ours" in lunch["body"] and '"events"' in lunch["answer"]
    assert by["Chat"]["outcome"] == "nothing" and by["Chat"]["note"] == "Because."
    assert by["Hi"]["why"] == "No words about a booking or an invitation."
    assert "25 MB" in by[""]["error"]
    only = client.get("/mail/log?group=asked", headers=AUTH).json()["mails"]
    assert [m["subject"] for m in only] == ["Lunch"]
    assert len(client.get("/mail/log?limit=2&offset=4", headers=AUTH).json()["mails"]) == 1


def test_problems_are_kept_and_marked_solved(world, client):
    problems = lambda: [(p["source"], p["times"], p["solved_at"] is not None)
                        for p in client.get("/mail", headers=AUTH).json()["problems"]]
    world.source.down = True
    world.run()
    world.run()
    assert problems() == [("Personal", 2, False)]
    world.source.down = False
    world.answers += [_offline(), [ANSWER]]
    world.receive(text=PROSE)
    assert problems() == [("Writer model", 1, False), ("Personal", 2, True)]
    world.run()
    assert all(solved for _, _, solved in problems())
    world.calendar_down = True
    world.receive(html=ld(FILM))
    assert problems()[0] == ("Calendar", 1, False)
    world.calendar_down = False
    world.run()
    assert all(solved for _, _, solved in problems())


def test_what_the_model_read_is_dropped_after_a_month(world):
    from freezegun import freeze_time
    world.answers.append([ANSWER])
    world.receive(text=PROSE)
    assert mail_store.list_seen()[0]["body"]
    with freeze_time("2027-02-01"):
        mail_store.prune()  # directly: freezegun lets worker threads see the real time
    assert mail_store.list_seen()[0]["body"] is None


# --- over http ---------------------------------------------------------------------

@pytest.fixture
def client(world, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "test-token")
    return TestClient(main.app)


def test_the_dashboard_can_correct_and_approve(world, client):
    world.answers.append([ANSWER])
    world.receive(text=PROSE)
    assert client.get("/mail/events").status_code == 401
    [event] = client.get("/mail/events", headers=AUTH).json()
    assert event["account"] == "Personal" and event["quote"] == ANSWER["quote"]
    url = f"/mail/events/{event['id']}/approve"
    assert client.post(url, headers=AUTH, json={"title": " "}).status_code == 422
    assert client.post(url, headers=AUTH, json={"start": "2020-01-01 10:00"}).status_code == 422
    world.calendar_down = True
    assert client.post(url, headers=AUTH, json={}).status_code == 502
    world.calendar_down = False
    fix = {"title": "Lunch at Sam's", "start": "2027-01-09 13:00", "location": "12 Example St"}
    assert client.post(url, headers=AUTH, json=fix).status_code == 200
    [saved] = world.events()
    assert (saved["summary"], saved["start"], saved["end"], saved["location"]) == (
        "Lunch at Sam's", "20270109T020000Z", "20270109T040000Z", "12 Example St")
    assert client.post(url, headers=AUTH, json={}).status_code == 409


def test_the_push_link_needs_only_the_id(world, client):
    world.answers.append([ANSWER])
    world.receive(text=PROSE)
    event_id = mail_ingest.waiting_for_answer()[0]["id"]
    assert client.get(f"/mail/link/{event_id}").json()["title"] == "Lunch"
    assert client.get("/mail/link/nope").status_code == 404
    assert client.post(f"/mail/link/{event_id}/dismiss").status_code == 200
    assert client.get(f"/mail/link/{event_id}").status_code == 409
    assert client.post(f"/mail/link/{event_id}/approve").status_code == 409
    assert world.calendar == {}


def test_status_never_shows_a_secret(world, client, monkeypatch):
    monkeypatch.setenv("GMAIL_ADDRESS", "a@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh")
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client")
    mail_store.set_token("outlook", "refresh-secret")
    answer = client.get("/mail", headers=AUTH)
    assert "secret" not in answer.text and "abcd" not in answer.text
    assert {a["id"]: a["signed_in"] for a in answer.json()["accounts"]} == {
        "personal": False, "gmail": True, "outlook": True}


# --- Outlook ------------------------------------------------------------------------

def test_outlook_sign_in_and_reading(world, monkeypatch):
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client")
    folders = {"junkemail": "J", "deleteditems": "D", "drafts": "R", "sentitems": "S"}
    asked, pending = [], [True]

    def answer(request):
        path, body = request.url.path, request.content.decode()
        asked.append(str(request.url))
        if path.endswith("/devicecode"):
            return httpx.Response(200, json={"user_code": "ABCD", "verification_uri": "https://microsoft.com/link",
                                             "interval": 5, "expires_in": 900, "device_code": "dev"})
        if path.endswith("/token"):
            if "device_code" in body and pending:
                pending.clear()
                return httpx.Response(400, json={"error": "authorization_pending"})
            if "dead" in body:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "acc", "refresh_token": "next"})
        assert request.headers["authorization"] == "Bearer acc"
        if "mailFolders" in path:
            return httpx.Response(200, json={"id": folders[path.rsplit("/", 1)[1]]})
        if path.endswith("/$value"):
            return httpx.Response(200, content=b"raw " + path.split("/")[-2].encode())
        item = lambda i, folder: {"id": i, "receivedDateTime": "2026-12-20T00:00:00Z", "internetMessageId": f"<{i}>",
                                  "parentFolderId": folder, "webLink": "https://outlook.live.com/x"}
        if "page2" in str(request.url):
            return httpx.Response(200, json={"value": [item("c", "inbox")]})
        return httpx.Response(200, json={"value": [item("a", "inbox"), item("b", "J")],
                                         "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/messages?page2"})

    transport = httpx.MockTransport(answer)
    real = httpx.Client
    monkeypatch.setattr(mail_sources.httpx, "Client", lambda **kw: real(transport=transport, **kw))
    monkeypatch.setattr(mail_sources.httpx, "post", lambda url, timeout, data: real(transport=transport).post(url, data=data))

    assert mail_sources.start_sign_in().user_code == "ABCD"
    assert mail_sources.finish_sign_in() is False
    assert mail_sources.finish_sign_in() is True
    source = mail_sources.GraphSource("client")
    with source.session():
        refs = list(source.list_new(None))
        assert [r.id for r in refs] == ["a", "c"] and source.get(refs[0]) == b"raw a"
        list(source.list_new("2026-12-20T00:00:00Z"))
    assert "2026-12-19T23%3A00%3A00Z" in asked[-2]
    assert mail_store.get_account("outlook")["token"] == "next"
    mail_store.set_token("outlook", "dead")
    with pytest.raises(mail_sources.SignInNeeded):
        with source.session():
            pass


def test_accounts_come_from_the_environment(world, monkeypatch):
    monkeypatch.undo()
    for name in ("PERSONAL_IMAP_USERNAME", "PERSONAL_IMAP_PASSWORD", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
        monkeypatch.setenv(name, "ab cd")
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "")
    monkeypatch.setattr(mail_store.db, "DB_PATH", ":memory:")
    personal, gmail = mail_sources.configured_sources()
    assert isinstance(personal, ImapSource) and personal._host == "mail.privateemail.com"
    assert gmail._password == "abcd" and gmail._folder == "\\All"
