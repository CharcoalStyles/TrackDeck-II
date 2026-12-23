"""
agent/runtime.py
-----------------
Shared application state and the core agent-invocation logic.

Factored out of main.py so both the /text route and the fire-and-forget
/voice pipeline can share the same session/threading rules and the same
run_agent() call, without voice.py needing to import from main.py
(which would be circular, since main.py mounts voice.py's router).

Thread resolution is by recency: continue the most recent thread if it was
used within SESSION_TIMEOUT_SECONDS, otherwise start a new one.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass

from fastapi import HTTPException

from langchain_core.messages.utils import count_tokens_approximately

from agent.graph import get_fixed_overhead_tokens, get_prompt_version
from agent.settings import settings
from agent.tools.jot import save_capture, saved_reply
from agent.writer import current_turn
from utils import event_log
from utils.event_log import log_event
from utils.llm_client import stringify_content
from utils.lmstudio_client import get_history_budget_tokens

from utils.notify import send_gotify, notify_error

logger = logging.getLogger(__name__)

# A new thread starts if more than this many seconds pass with no request.
SESSION_TIMEOUT_SECONDS = 5 * 60


class AppState:
    graph = None
    default_thread_id: str | None = None
    default_last_activity: float = 0.0


app_state = AppState()

_thread_locks: dict[str, asyncio.Lock] = {}


def get_thread_lock(thread_id: str) -> asyncio.Lock:
    if thread_id not in _thread_locks:
        _thread_locks[thread_id] = asyncio.Lock()
    return _thread_locks[thread_id]


def prune_thread_locks() -> int:
    """Drop lock entries that aren't currently held. thread_ids are unique
    per session and never reused, so once a thread is gone (swept nightly,
    per jobs/evening.py) its lock entry is pure garbage — this dict is
    otherwise never cleaned up and grows for the life of the process.
    Skips anything currently locked so an in-flight turn can't have its
    lock object pulled out from under it (a new get_thread_lock call for
    the same thread_id would hand out a second Lock that no longer
    mutually excludes the first)."""
    stale = [tid for tid, lock in _thread_locks.items() if not lock.locked()]
    for tid in stale:
        del _thread_locks[tid]
    return len(stale)


def create_new_thread() -> str:
    """Start a new thread and make it the one the next request continues.
    Also what the chat page's "New chat" button calls before any message is
    sent."""
    now = time.time()
    # int(now) alone can collide if two threads are created within the same
    # second; the random suffix guarantees uniqueness.
    app_state.default_thread_id = f"session_{int(now)}_{uuid.uuid4().hex[:6]}"
    app_state.default_last_activity = now
    return app_state.default_thread_id


def resolve_thread() -> str:
    """The thread a request without an explicit thread_id belongs to."""
    now = time.time()
    if app_state.default_thread_id is None or now - app_state.default_last_activity > SESSION_TIMEOUT_SECONDS:
        return create_new_thread()
    app_state.default_last_activity = now
    return app_state.default_thread_id


async def get_thread_messages(thread_id: str) -> list[dict]:
    """
    Reads a thread's conversation history directly from the checkpointer
    (there is no separate long-term memory store
    in v2). Filtered down to just
    human/assistant turns with real content — internal tool-call and
    tool-result messages are left out, since they wouldn't make sense
    rendered as chat bubbles.
    """
    if app_state.graph is None:
        raise HTTPException(status_code=503, detail="Agent not initialised")

    config = {"configurable": {"thread_id": thread_id}}
    snapshot = await app_state.graph.aget_state(config)
    messages = snapshot.values.get("messages", []) if snapshot else []

    history = []
    for m in messages:
        if getattr(m, "tool_calls", None):
            continue  # AI requested a tool call, not a reply to show
        content = stringify_content(getattr(m, "content", None))
        if isinstance(content, str):
            content = content.strip()
        if not content:
            continue  # empty/whitespace-only messages
        msg_type = getattr(m, "type", None)
        if msg_type == "human":
            history.append({"role": "user", "content": content})
        elif msg_type == "ai":
            history.append({"role": "assistant", "content": content})
        # msg_type == "tool" (tool results) intentionally skipped
    return history


async def get_thread_size(thread_id: str) -> dict:
    """Rough context-load readout for a thread — same approximate counter
    and budget source agent/graph.py's call_llm trims against
    (count_tokens_approximately, and LM Studio's live loaded_context_length
    or the max_history_tokens fallback — see utils/lmstudio_client.py), so
    this reports what trimming will actually act on rather than a
    separately-drifting estimate. budget_tokens has the same fixed system
    prompt + tool schema overhead subtracted that call_llm reserves (see
    agent/graph.py's get_fixed_overhead_tokens) — mode addendum/memory block
    aren't known here, so this slightly underestimates the real headroom,
    erring toward this reading going low too early rather than too late."""
    if app_state.graph is None:
        raise HTTPException(status_code=503, detail="Agent not initialised")

    config = {"configurable": {"thread_id": thread_id}}
    snapshot = await app_state.graph.aget_state(config)
    messages = snapshot.values.get("messages", []) if snapshot else []

    budget = await get_history_budget_tokens()
    return {
        "message_count": len(messages),
        "estimated_tokens": count_tokens_approximately(messages),
        "budget_tokens": max(budget - get_fixed_overhead_tokens(), 0),
    }


async def clear_thread(thread_id: str) -> None:
    """Wipes a thread's LangGraph checkpoint history so its next turn
    starts fresh — the manual counterpart to call_llm's automatic trimming,
    for when the user wants a deliberate reset rather than gradual
    truncation of old context."""
    if app_state.graph is None:
        raise HTTPException(status_code=503, detail="Agent not initialised")
    await app_state.graph.checkpointer.adelete_thread(thread_id)


@dataclass
class AgentResult:
    reply: str
    thread_id: str


STEP_RESULT_MAX_CHARS = 4000
_REPLY_BY = {"template": "template", "tool_model": "lfm", "fallback": "lfm", "writer": "gemma"}


def _truncate_step(step: dict) -> dict:
    result = step["result"]
    if isinstance(result, str) and len(result) > STEP_RESULT_MAX_CHARS:
        result = result[:STEP_RESULT_MAX_CHARS] + "…[truncated]"
    return {**step, "result": result}


def _reply_by(route: str | None, fallback_capture: bool) -> str:
    """Who wrote the final reply: template, lfm (the tool model), gemma (the
    writer) or fallback (the canned capture reply). A writer that failed
    leaves the tool model's draft, so that counts as lfm."""
    if fallback_capture:
        return "fallback"
    return _REPLY_BY.get(route or "", "lfm")


async def run_agent(
    text: str,
    thread_id: str | None = None,
    one_shot: bool = False,
    mode: str | None = None,
    source: str = "text",
) -> AgentResult:
    """
    Runs one turn through the agent graph and returns the reply, along
    with which thread it landed in.

    If thread_id isn't given, the recency rule picks it (resolve_thread).
    Passing it explicitly (the chat page, or a fixed thread like
    "day_planning:<date>") uses that thread as-is.

    mode switches the system prompt into a different active behavior —
    see agent/graph.py's MODE_TOOL_NAMES/DAY_PLANNING_ADDENDUM.

    source names the channel ("voice", "text", "job") for the event log. A
    voice or one-shot turn has no follow-up to ask for, so when the model
    chooses no tool at all the user's words are saved as a capture instead.
    """
    if app_state.graph is None:
        raise HTTPException(status_code=503, detail="Agent not initialised")

    if thread_id is None:
        thread_id = resolve_thread()

    if not text.strip():
        # e.g. an accidental double button-press: skip the LLM call and the push.
        return AgentResult(reply="Ready.", thread_id=thread_id)

    config = {"configurable": {
        "thread_id": thread_id, "one_shot": one_shot, "mode": mode,
        "user_text": text, "source": source,
    }}

    interaction = event_log.begin_interaction()
    try:
        async with get_thread_lock(thread_id):
            result = await app_state.graph.ainvoke(
                {"messages": [{"role": "user", "content": text}]},
                config=config,
            )
            for msg in result["messages"]:
                if hasattr(msg, "tool_calls") and msg.tool_calls:
                    for tool_call in msg.tool_calls:
                        logger.info("Tool called: %s(%s)", tool_call["name"], tool_call["args"])
                elif msg.type == "tool":
                    logger.debug("Tool output: %s", msg.content)

        reply = next(
            (stringify_content(m.content) for m in reversed(result["messages"]) if m.content),
            "Done.",
        )

        turn = current_turn(result["messages"])
        fallback_capture = (one_shot or source == "voice") and mode is None and not turn.tool_calls
        if fallback_capture:
            try:
                reply = saved_reply(save_capture(text, source=source, via="fallback"))
            except sqlite3.Error as e:
                logger.error("Fallback capture failed: %s", e)
                notify_error("Could not save a voice capture", e)
        log_event(
            "interaction", interaction_id=interaction.id, source=source, thread_id=thread_id,
            one_shot=one_shot, mode=mode, timezone=settings.timezone, user_text=text,
            tools=[_truncate_step(step) for step in turn.steps],
            reply=reply, reply_by=_reply_by(interaction.reply_route, fallback_capture),
            fallback_capture=fallback_capture,
            models={"tool": settings.lmstudio_chat_model, "writer": settings.lmstudio_writer_model or None},
            prompt_version=get_prompt_version(), artifacts=interaction.artifacts,
        )
    finally:
        event_log.end_interaction()

    summary = f"User: {text}\nAssistant: {reply}"
    # Priority 3 keeps this in Android's low-importance channel (silent,
    # shows in the shade) rather than the default channel (sound +
    # heads-up) — see the notes on Gotify priority tiers. Errors from
    # utils.notify.notify_error stay at priority 8, which is the tier
    # meant to interrupt you.
    await asyncio.to_thread(send_gotify, "Assistant", summary, priority=3)

    return AgentResult(reply=reply, thread_id=thread_id)
