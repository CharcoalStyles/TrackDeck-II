"""The fixture files are what the vault code wrote before notes moved to app.db."""
from datetime import date, datetime, timezone

import pytest

from agent.settings import settings
from import_vault import import_vault
from utils import captures_store, checkins_store, day_context, plans_store, reviews

FILES = {
    "Daily Notes/2026-12-22.md": (
        "---\ntype: daily-notes\ndate: 2026-12-22\n---\n\n# Daily Notes — Tuesday 22 December 2026\n\n"
        "- [x] 09:05 buy oat milk ^a1b2c3d4\n"
        "- [ ] 14:40 pick up nappies by Friday 📅 2026-12-25 ^e5f6a7b8\n"
        "a line typed by hand\n"
    ),
    "Check-ins/2026-12-22.md": (
        "---\ntype: check-ins\ndate: 2026-12-22\n---\n\n# Check-ins — Tuesday 22 December 2026\n\n"
        "## 09:41 · answered\n<!-- ci:known-1 -->\n**Prompt:** Name a win?\n\n> Fixed the bug\n> ## not a heading\n>\n> and lunch\n\n"
        "## 14:10 · skipped\n<!-- ci:known-2 -->\n**Prompt:** How is your energy?\n\n*No answer (skipped).*\n\n"
        "## 16:20 · answered\n<!-- ci:lost-3 -->\n**Prompt:** What helped?\n\n> A walk\n"
    ),
    "Reviews/Weekly/2026-W51.md": (
        "---\ntype: review-weekly\nperiod: 2026-W51\ngenerated: 2026-12-20T08:00:00Z\n---\n\n"
        "# Weekly review — 2026-W51\n\nA quiet week.\n\nNothing slipped.\n"
    ),
    "Reviews/Daily/2026-12-22.md": "---\ntype: review-daily\n---\n\n# Daily commentary\n\nBedtime tonight: 21:20.\n",
    "Reviews/Daily/2026-12-22.sync-conflict-20261222-1.md": "# x\n\nConflict copy.\n",
    "planning-2026-12-22.md": (
        "---\nid: abcd1234\ntitle: Planning — 2026-12-22\ntags:\n- planning-session\n---\n\n"
        "## Tasks\n- [ ] Tidy-up — Est: 30 mins\n- [ ] Vacuum — Est: 15 mins — after Tidy-up\n\n"
        "## Fixed Blocks\n- [ ] Work — 09:00 to 17:00\n\n"
        "## Generated Schedule & Sprints\n- [ ] Block: 17:00–17:20 Tidy-up (1/2)\n- [ ] Break: 17:20–17:30\n\n"
        "**Couldn't fit today:** Vacuum\n\n"
        "## End of Day Reflection\n- **Energy & Mood (1-10)**: 7\n- **What worked well**: Sprints\nand music\n"
        "- **What had friction**: \n- **Adjustments for next time**: \n"
    ),
}


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "UTC")
    root = tmp_path / "vault"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    checkins_store.init_db()
    fired = int(datetime(2026, 12, 22, 9, 41, 30, tzinfo=timezone.utc).timestamp())
    checkins_store.create_checkin("known-1", "medium", "Name a win?", fired)
    checkins_store.mark_fired("known-1", fired)
    checkins_store.mark_resolved("known-1", "answered", fired + 60)
    return root


def test_everything_is_brought_over_and_the_folder_is_untouched(vault, capsys):
    counts = import_vault(vault)
    assert counts == {"captures": 2, "check-in answers": 2, "day plans": 1, "reviews": 2}
    assert "a line typed by hand" in capsys.readouterr().out
    assert captures_store.read_captures("2026-12-22") == [
        {"id": "a1b2c3d4", "time": "09:05", "text": "buy oat milk", "done": True, "due": None},
        {"id": "e5f6a7b8", "time": "14:40", "text": "pick up nappies by Friday", "done": False, "due": "2026-12-25"},
    ]
    assert day_context.checkin_answers(date(2026, 12, 22)) == [
        {"time": "09:41", "prompt": "Name a win?", "answer": "Fixed the bug\n## not a heading\n\nand lunch"},
        {"time": "16:20", "prompt": "What helped?", "answer": "A walk"},
    ]
    assert checkins_store.get_checkin("known-1")["category"] == "medium"
    assert reviews.list_reviews("weekly") == [
        {"period": "2026-W51", "title": "Weekly review — 2026-W51", "body": "A quiet week.\n\nNothing slipped."}
    ]
    assert reviews.read_review_body("daily", "2026-12-22") == "Bedtime tonight: 21:20."
    assert plans_store.list_tasks("2026-12-22") == [
        {"task": "Tidy-up", "minutes": 30, "after": None},
        {"task": "Vacuum", "minutes": 15, "after": "Tidy-up"},
    ]
    assert plans_store.list_fixed_blocks("2026-12-22") == [("Work", "09:00", "17:00")]
    plan = plans_store.get_plan("2026-12-22")
    assert plan["schedule"] == "17:00–17:20 Tidy-up (1/2)\n17:20–17:30 Break\n\nCouldn't fit today: Vacuum"
    assert plan["energy_rating"] == "7" and plan["what_worked_well"] == "Sprints\nand music"
    assert plan["what_had_friction"] is None
    assert {str(p.relative_to(vault)): p.read_text() for p in vault.rglob("*.md")} == FILES


def test_running_it_again_adds_nothing_and_keeps_later_changes(vault):
    import_vault(vault)
    captures_store.update_capture("2026-12-22", "e5f6a7b8", done=True)
    reviews.write_review("weekly", "2026-W51", "t", "Rewritten.")
    assert set(import_vault(vault).values()) == {0}
    assert captures_store.open_captures("2026-12-31") == []
    assert reviews.read_review_body("weekly", "2026-W51") == "Rewritten."
