"""
jobs/captures_due.py
--------------------
One push, at midday, for captures whose "by" day is today and that are still
unticked. They are also in the morning message (every open capture is) and
in the evening one.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from agent.settings import settings
from utils import day_context
from utils.notify import notify_error, send_gotify

logger = logging.getLogger(__name__)

DUE_PRIORITY = 7  # same as a reminder


async def nudge_due_captures() -> None:
    try:
        today = datetime.now(settings.zoneinfo()).date()
        open_ = await asyncio.to_thread(day_context.open_captures, today)
        due = [c["text"] for c in open_ if c["due"] == today.isoformat()]
        if not due:
            return
        await asyncio.to_thread(send_gotify, "Due today", "\n".join(f"- {t}" for t in due), DUE_PRIORITY)
        logger.info("Nudged about %d capture(s) due today.", len(due))
    except Exception as e:
        logger.error("Due-capture nudge failed: %s", e)
        notify_error("Due-capture nudge failed", e)
