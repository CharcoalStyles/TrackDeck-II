import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from utils.planning import (
    compute_schedule_blocks,
    format_reflection_digest,
    format_schedule,
    reflection_is_filled,
)

TZ = ZoneInfo("Australia/Canberra")


def _dt(hour, minute=0):
    return datetime(2026, 9, 13, hour, minute, tzinfo=TZ)


def test_compute_schedule_blocks_fits_tasks_around_a_calendar_event():
    tasks = [("Kitchen", 25), ("Laundry", 30)]
    occupied = [(_dt(12), _dt(13))]  # lunch, already on the calendar

    blocks, unscheduled = compute_schedule_blocks(tasks, occupied, _dt(7), _dt(21))

    assert unscheduled == []
    task_blocks = [b for b in blocks if b.kind == "task"]
    assert [b.label for b in task_blocks] == ["Kitchen", "Laundry"]
    for block in blocks:
        assert not (block.start < _dt(13) and block.end > _dt(12))


def test_compute_schedule_blocks_treats_a_fixed_block_interval_as_occupied():
    """A fixed block's interval is folded into `occupied` the same way a
    real calendar event is (agent/tools/planning.py's generate_schedule_blocks)
    — no task should ever be placed across it."""
    tasks = [("Deep work", 90)]
    fixed_block_occupied = [(_dt(10), _dt(11))]  # e.g. "Work — 10:00 to 11:00"

    blocks, unscheduled = compute_schedule_blocks(tasks, fixed_block_occupied, _dt(9), _dt(17))

    assert unscheduled == []
    for block in blocks:
        assert not (block.start < _dt(11) and block.end > _dt(10))


def test_compute_schedule_blocks_reports_unscheduled_when_no_room():
    tasks = [("Too big for the window", 600)]
    blocks, unscheduled = compute_schedule_blocks(tasks, [], _dt(7), _dt(8))
    assert blocks == []
    assert unscheduled == ["Too big for the window"]


def test_format_schedule_lists_blocks_then_what_did_not_fit():
    blocks, unscheduled = compute_schedule_blocks([("Kitchen", 25), ("Garage", 600)], [], _dt(7), _dt(8))
    assert format_schedule(blocks, unscheduled) == (
        "07:00–07:25 Kitchen\n07:25–07:35 Break\n\nCouldn't fit today: Garage"
    )


def test_reflection_is_filled():
    empty = {"energy_rating": None, "what_worked_well": None, "what_had_friction": None, "adjustments": None}
    assert reflection_is_filled(empty) is False
    assert reflection_is_filled({**empty, "energy_rating": "7"}) is True


def test_format_reflection_digest_empty():
    assert format_reflection_digest([]) == ""


def test_add_planning_task_concurrent_calls_dont_lose_tasks():
    """LangGraph runs same-turn tool calls concurrently (once per task, by
    design — see add_planning_task's docstring); every one must land."""
    from agent.tools.planning import add_planning_task
    from utils import plans_store

    plans_store.init_db()
    date_str = "2026-09-19"
    task_names = {f"Task {i}" for i in range(8)}
    threads = [
        threading.Thread(target=add_planning_task.func, args=(name, 10, date_str))
        for name in task_names
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {t["task"] for t in plans_store.list_tasks(date_str)} == task_names


def test_format_reflection_digest_formats_filled_fields_only():
    entries = [
        (
            "2026-09-11",
            {
                "energy_rating": "6",
                "what_worked_well": None,
                "what_had_friction": "Too many context switches",
                "adjustments": None,
            },
        ),
    ]
    digest = format_reflection_digest(entries)
    assert "Recent reflections to consider:" in digest
    assert "2026-09-11" in digest
    assert "Too many context switches" in digest
    assert "What worked well" not in digest
