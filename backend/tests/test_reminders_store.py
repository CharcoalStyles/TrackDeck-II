import utils.reminders_store as reminders_store
from utils import db


def test_old_calendar_reminders_are_cancelled_so_events_do_not_ring_twice():
    reminders_store.init_db()
    reminders_store.create_reminder("dentist", "Upcoming: Dentist", 1000, "evt-alarm")
    reminders_store.create_reminder("block", "Break time", 1000, "evt-block")
    with db.connect() as conn:
        conn.execute("UPDATE reminders SET alarm_derived = 1 WHERE id = 'dentist'")

    reminders_store.init_db()  # the next start, on the new version

    assert [r["id"] for r in reminders_store.list_pending()] == ["block"]


def test_a_reminder_that_just_fired_still_reaches_the_device():
    reminders_store.init_db()
    for id_, due in (("old", 100), ("just-now", 950), ("later", 2000), ("too-far", 9000)):
        reminders_store.create_reminder(id_, id_, due)
    reminders_store.mark_status("just-now", "fired")
    assert [r["id"] for r in reminders_store.list_for_device(1000, 5000, 600)] == ["just-now", "later"]
