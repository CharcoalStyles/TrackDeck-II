import asyncio

import pytest

from agent.runtime import SESSION_TIMEOUT_SECONDS, app_state, create_new_thread, resolve_thread, run_agent


@pytest.fixture(autouse=True)
def clean_app_state():
    app_state.default_thread_id = None
    app_state.default_last_activity = 0.0
    yield
    app_state.default_thread_id = None
    app_state.default_last_activity = 0.0


def _set_clock(monkeypatch, now: float):
    monkeypatch.setattr("agent.runtime.time.time", lambda: now)


def test_starts_a_new_thread_when_none_exists(monkeypatch):
    _set_clock(monkeypatch, 1000.0)
    assert resolve_thread() == app_state.default_thread_id


def test_continues_recent_thread_and_activity_extends_it(monkeypatch):
    _set_clock(monkeypatch, 1000.0)
    first = resolve_thread()
    _set_clock(monkeypatch, 1000.0 + SESSION_TIMEOUT_SECONDS - 1)
    assert resolve_thread() == first
    _set_clock(monkeypatch, 1000.0 + 2 * SESSION_TIMEOUT_SECONDS - 2)
    assert resolve_thread() == first


def test_starts_new_thread_after_session_timeout(monkeypatch):
    _set_clock(monkeypatch, 1000.0)
    first = resolve_thread()
    _set_clock(monkeypatch, 1000.0 + SESSION_TIMEOUT_SECONDS + 1)
    assert resolve_thread() != first


def test_new_chat_becomes_the_recent_thread(monkeypatch):
    _set_clock(monkeypatch, 1000.0)
    resolve_thread()
    new = create_new_thread()
    assert resolve_thread() == new


def test_blank_message_is_a_no_op(monkeypatch):
    class Graph:
        async def ainvoke(self, *a, **k):
            raise AssertionError("the model must not run for a blank message")

    monkeypatch.setattr(app_state, "graph", Graph())
    result = asyncio.run(run_agent("   "))
    assert result.reply == "Ready." and result.thread_id == app_state.default_thread_id
