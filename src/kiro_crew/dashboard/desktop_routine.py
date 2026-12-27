"""A scheduled job that works in the person's apps: it runs as a request of the panel does.

A routine is an ordinary scheduled job with ``CronJob.works_in_apps`` set. Only ``cron_add``
from the person's own request in the desktop agent's panel can set it (:func:`refusal`), after
whatever approval that chat's own mode asks for; no further card is shown.

When it is due the scheduler hands it over (:func:`fire`). It opens a new chat of the panel, as
New does, and is a run of the one hold there, so Stop, the takeover pause, sub-agents and cards
are those of a request the person made. It never waits: with a request of the person's going,
or nothing on screen to stop it by, it is skipped, and the job's history says why.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any, Final

logger = logging.getLogger(__name__)

#: How late a one-shot may start; past it the time was missed. A cron time has the same.
LATE_SECS = 10 * 60.0
_LOOK_SECS = 1.0
#: How long an ask of the person counts as theirs while its words are on their way.
_ASK_SECS = 30.0

NOT_FROM_HERE = (
    "Error: only the person's own request in the Ask Kiro Crew panel can make a routine that "
    "works in apps. They can ask for it there."
)
ONLY_WORDS = (
    "Error: a routine that works in apps takes a name, a message and a time. Leave out {field}."
)
MADE = (
    " It works in apps, in a new chat of the Ask Kiro Crew panel each time. Say all of it to the "
    "person, in the language of their request, in one or two sentences: the routine's name, when "
    "it runs, what it does in which app, and that they remove it on the Schedule page."
)
#: What a routine can be made with; the rest would change who acts, where it runs or what asks.
_FIELDS = frozenset(
    "name message every cron_expr at delay at_time timezone skip_dates timeout_secs "
    "works_in_apps strict_schedule".split()
)

_WAITS_SIGN_IN = "wait_for_host_sign_in"

#: How :func:`fire` went: the outcome is the job's result, its error, or why nothing counts.
DONE: Final = "done"
FAILED: Final = "failed"
SKIPPED: Final = "skipped"
STOPPED: Final = "stopped"
#: A gate of the scheduler held it back, and recorded that itself.
GATED: Final = "gated"

_BUSY = "your own request was still running"


def refusal(state: Any, session_key: str, arguments: dict[str, Any]) -> str:
    """Why ``cron_add`` with *arguments* from *session_key* makes no routine, or ``""``."""
    if not _persons_request(state, session_key):
        return NOT_FROM_HERE
    # An option a model sent switched off asks for nothing, but for this one, whose "off" does.
    extra = [n for n in arguments if n not in _FIELDS and (arguments[n] or n == _WAITS_SIGN_IN)]
    return ONLY_WORDS.format(field=min(extra)) if extra else ""


def own_fields(arguments: dict[str, Any]) -> dict[str, Any]:
    """What a routine is stored with, at the time the answer names: not up to an hour later, as
    jobs that spread out are."""
    kept = {name: value for name, value in arguments.items() if name in _FIELDS}
    return {**kept, "strict_schedule": True}


def _persons_request(state: Any, session_key: str) -> bool:
    """Whether *session_key* is the panel's chat while its turn does the person's own request.

    A sub-agent, a job, an app and another chat have a session of their own. In the panel's own
    chat a routine's words, those of anyone else, a sub-agent's report and a message from the
    chat page while no request goes on start no run, or are not the owner's.
    """
    from kiro_crew.computer_use.desktop_agent import hold
    from kiro_crew.dashboard.desktop_agent_sessions import desktop_chat_of

    slot = desktop_chat_of(state, session_key)
    run = hold.get_hold().snapshot()
    ours = run.state == hold.RUN_RUNNING and run.session_key == session_key
    return slot is not None and ours and slot._turn_owner_sent is True


async def fire(
    state: Any, job: Any, *, manual: bool, gates: tuple[Callable[[Any], Awaitable[bool]], ...]
) -> tuple[str, str]:
    """Run *job*, which is due or which the person started (*manual*): how it went, and in one
    line what to say of it. *gates* are the scheduler's: ``True`` when one held the job back. A
    deadline of the scheduler that cancels this stops the run."""
    from kiro_crew.dashboard.handlers import computer_use_desktop_agent as desk

    agent = desk.bound_agent(state)
    if agent is None or not agent.is_macos():
        return SKIPPED, "Not run: Ask Kiro Crew is not on this computer"
    at = job.schedule.at_ts
    if at and not manual and time.time() - at > LATE_SECS:
        return SKIPPED, "Not run: Kiro Crew was not running at that time"
    # Before the first await, so a Stop of the request that goes on starts no routine.
    if _in_use(agent):
        return SKIPPED, f"Not run: {_BUSY}"
    for gate in gates:
        if await gate(job):
            return GATED, ""
    facts = await asyncio.to_thread(agent.read_facts)
    why = await _missing(agent, facts)
    # No await from here to the turn's start.
    if why or _in_use(agent):
        return SKIPPED, f"Not run: {why or _BUSY}"
    slot = _new_chat(state, job)
    now = agent.hold.snapshot()
    run = agent.start(slot, (now.stops, now.pauses), None, screenshots=facts.screenshots)
    if run is None or not _start_turn(state, slot, job):
        if run is not None:
            agent.hold.turn_ended(run.session_key, run_id=run.run_id)
        return SKIPPED, "Not run: Kiro Crew was stopping"
    try:
        return await _ended(agent, slot, run)
    except asyncio.CancelledError:
        now = agent.hold.snapshot()
        if now.run_id == run.run_id and now.turn_open:
            desk.stop_run(agent)
        raise


async def _missing(agent: Any, facts: Any) -> str:
    """What is missing for a run that the person can see and stop, or ``""``."""
    from kiro_crew.cron_service.auto_vouch import auto_withheld
    from kiro_crew.dashboard.handlers import desktop_agent_sessions_routes as panel
    from kiro_crew.dashboard.state import MAX_LIVE_SLOTS

    if auto_withheld():
        return "Kiro Crew could not check that you asked for it"
    if agent.state.live_slot_count() >= MAX_LIVE_SLOTS:
        return "too many chats are open. Close some for the next run"
    if not facts.preview:
        return "Ask Kiro Crew is off"
    if not facts.computer_use_on:
        return "Computer Use is off"
    if await asyncio.to_thread(_screen_locked):
        return "the Mac was locked"
    if not await panel.panel_takes_run(agent.state):
        return "open Ask Kiro Crew once and leave Kiro Crew running"
    return ""


def _in_use(agent: Any) -> bool:
    """A run goes on or is being ended, or a desktop chat has a turn or its words on their way."""
    from kiro_crew.dashboard.handlers.computer_use_desktop_agent import _is_desktop_slot

    run = agent.hold.snapshot()
    since = asyncio.get_running_loop().time() - _ASK_SECS
    return bool(run.turn_open or run.helpers) or any(
        slot.running or (slot._desktop_ask is not None and slot._desktop_ask.at > since)
        for slot in list(agent.state._slots.values())
        if _is_desktop_slot(slot)
    )


def _screen_locked() -> bool:
    """BLOCKING. Whether the screen is locked, or nobody can tell."""
    if sys.platform != "darwin":
        return False
    try:
        from kiro_crew.computer_use import macos_ffi

        return macos_ffi.session_screen_locked() is not False
    except Exception:
        return True


def _name(job: Any) -> str:
    """*job*'s name, which a model wrote, as it may be shown and kept."""
    from kiro_crew.security import redact_credentials, redact_exfiltration_urls

    return redact_credentials(redact_exfiltration_urls(job.name)[0])[0]


def _new_chat(state: Any, job: Any) -> Any:
    from kiro_crew.dashboard.state import SlotOrigin

    slot = state.get_or_create_slot(None, origin=SlotOrigin.DESKTOP_AGENT)
    slot._created_by = f"cron:{job.id}"
    slot.title, slot._titled = _name(job), True
    return slot


def _start_turn(state: Any, slot: Any, job: Any) -> bool:
    from kiro_crew.dashboard.mate_welcome import dispatch_hidden_turn
    from kiro_crew.dashboard.state import append_and_surface

    name = _name(job)
    row = (f"Routine: {name}", "msg msg-info")
    append_and_surface(state, slot, "notice", *row, meta={"routine": name})
    prompt = (
        "[Desktop agent routine] A routine is due. The person asked for it earlier and may be "
        "away: do the work in their apps now, ask only what it cannot go on without, and end "
        f"with one line on how it went.\n\n{job.message}"
    )
    return dispatch_hidden_turn(state, slot, prompt, human_seen=False, sound_automation=True)


async def _ended(agent: Any, slot: Any, run: Any) -> tuple[str, str]:
    """Wait for the run's end, and how it ended."""
    from kiro_crew.computer_use.desktop_agent import hold as hold_mod

    while True:
        now = agent.hold.snapshot()
        if now.run_id != run.run_id or not (now.turn_open or now.helpers):
            break
        await asyncio.sleep(_LOOK_SECS)
    if now.run_id == run.run_id and now.state == hold_mod.RUN_STOPPED:
        off = now.reason == hold_mod.REASON_COMPUTER_USE_OFF
        return STOPPED, "Stopped: Computer Use was turned off" if off else "Stopped by you"
    if now.run_id == run.run_id and now.reason == hold_mod.REASON_UNREADABLE:
        return FAILED, "Not finished: Kiro Crew lost track of its helpers"
    for row in reversed(slot.messages):
        if row.get("role") in ("assistant", "error"):
            said = str(row.get("content") or "")
            return (DONE, said or "Done") if row["role"] == "assistant" else (FAILED, said)
    if now.run_id != run.run_id:
        return STOPPED, "Stopped by you"  # by the request that is going now
    return FAILED, "The routine ended with no answer"


__all__ = ["DONE", "FAILED", "GATED", "MADE", "SKIPPED", "STOPPED", "fire", "refusal"]
