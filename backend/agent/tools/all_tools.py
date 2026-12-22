"""
agent/tools/all_tools.py
------------------------
The tool registry, imported by agent/graph.py: 17 tools (6 calendar,
4 reminder/timer, 2 planning, 3 weather, get_reflection_prompt, jot_note).
tests/test_tool_registry.py pins the names.
"""
from agent.tools.alerts import cancel_reminder, list_reminders, set_reminder, set_timer
from agent.tools.calendar import get_tools as get_calendar_tools
from agent.tools.checkin import get_reflection_prompt
from agent.tools.jot import jot_note
from agent.tools.planning import get_tools as get_planning_tools
from agent.tools.weather import get_tools as get_weather_tools


def get_tools():
    return [
        *get_calendar_tools(),
        *get_weather_tools(),
        *get_planning_tools(),
        set_reminder,
        set_timer,
        list_reminders,
        cancel_reminder,
        get_reflection_prompt,
        jot_note,
    ]
