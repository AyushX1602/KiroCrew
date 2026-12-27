"""A scheduled job that works in apps: who may make one, and how a run of it goes.

The cron tool and the turn are stand-ins; the hold runs on fakes; the chats are real
slots.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import ANY, AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from chat_test_helpers import _make_state
from cron_gateway_integration_helpers import _make_gw_for_llm, _make_llm_job
from test_crew_api_schedule_cron_branch import _execute

from kiro_crew import member_memory_auth
from kiro_crew.computer_use.desktop_agent import hold as hold_mod
from kiro_crew.computer_use.desktop_agent.hold import Hold
from kiro_crew.config.loader import config_dir
from kiro_crew.cron import CronService
from kiro_crew.cron_service.execution import close_run
from kiro_crew.cron_service.model import ROUTINE_CHANGED_NOTE
from kiro_crew.dashboard import desktop_routine as routine
from kiro_crew.dashboard import mate_welcome
from kiro_crew.dashboard.desktop_run import Ask
from kiro_crew.dashboard.handlers import computer_use_desktop_agent as desk
from kiro_crew.dashboard.handlers import cron
from kiro_crew.dashboard.handlers import desktop_agent_sessions_routes as panel_routes
from kiro_crew.dashboard.state_parts.chat_slot import _ChatSlot
from kiro_crew.dashboard.state_parts.slot_directory import SlotOrigin
from kiro_crew.testing.wait import async_wait_until

JOB = SimpleNamespace(
    id="job1",
    name="Weekday summary",
    message="Write my summary in Notes.",
    schedule=SimpleNamespace(at_ts=None),
)
ARGS = {
    "name": "Weekday summary",
    "message": "Write my summary in Notes.",
    "cron_expr": "0 9 * * 1-5",
    "works_in_apps": True,
}


class _State:
    def __init__(self) -> None:
        self._slots: dict[str, _ChatSlot] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self.subagents = None

    def get_slot(self, name: str) -> Any:
        return self._slots.get(name)

    def get_or_create_slot(self, name: "str | None", *, origin: Any = None) -> _ChatSlot:
        name = name or f"chat-new-{len(self._slots)}"
        slot = self._slots.setdefault(name, _ChatSlot(name))
        slot._origin = origin
        return slot

    def live_slot_count(self) -> int:
        return len(self._slots)

    def push_slots_update(self) -> None:
        pass


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    hold = Hold(idle_reader=lambda _t: 3600.0, frontmost=lambda _p: True)
    monkeypatch.setattr(hold, "_start_poller_locked", lambda: None)
    monkeypatch.setattr(hold_mod, "_HOLD", hold)
    monkeypatch.setattr(routine, "_LOOK_SECS", 0.0)
    state = _State()
    agent = desk.DesktopAgent(state, is_macos=lambda: True, hold=hold)
    agent.read_facts = lambda: desk.Facts(computer_use_on=True, preview=True)
    state._desktop_agent = agent  # type: ignore[attr-defined]
    chat = state.get_or_create_slot("desk", origin=SlotOrigin.DESKTOP_AGENT)
    made = SimpleNamespace(state=state, agent=agent, hold=hold, chat=chat, turns=[], here=True)
    made.asked, made.holds_back, made.notices = [], False, []

    async def gate(job: Any) -> bool:
        made.asked.append(job)
        return made.holds_back

    made.gate = gate

    def dispatch(_state: Any, slot: Any, prompt: str, **_kw: Any) -> bool:
        made.turns.append((slot, prompt))
        slot._task = asyncio.get_running_loop().create_future()
        return True

    async def takes_run(_state: Any) -> bool:
        return made.here

    monkeypatch.setattr(mate_welcome, "dispatch_hidden_turn", dispatch)
    monkeypatch.setattr(
        "kiro_crew.dashboard.state.append_and_surface",
        lambda _state, _slot, *row, meta: made.notices.append((*row, meta)),
    )
    monkeypatch.setattr(panel_routes, "panel_takes_run", takes_run)
    monkeypatch.setattr(routine, "_screen_locked", lambda: False)
    yield made
    for slot in state._slots.values():
        slot._task = None
    hold.reset()


async def _running(world: SimpleNamespace) -> _ChatSlot:
    await async_wait_until(lambda: bool(world.turns), describe=lambda: "the routine's turn")
    return world.turns[0][0]


# ── making one ──


def _person_asks(world: SimpleNamespace) -> None:
    """The panel's chat does the person's own request."""
    world.hold.start_run("dashboard:desk")
    world.chat._turn_owner_sent = True


@pytest.mark.parametrize(
    "source",
    [
        "a sub-agent",
        "a job",
        "another chat",
        "an app",
        "a channel",
        "nobody named",
        "the panel's chat, no request going",
        "the panel's chat, its request paused",
        "the panel's chat, its request stopped",
        "the panel's chat, a request of its other chat",
        "the panel's chat, a report or someone else's words",
    ],
)
def test_only_the_persons_request_makes_one(world, source: str) -> None:
    keys = {
        "a sub-agent": "subagent:a1",
        "a job": "cron:job1",
        "another chat": "dashboard:chat-1",
        "an app": "dashboard:app-1",
        "a channel": "slack:C1:1.0",
        "nobody named": "",
    }
    key = keys.get(source, "dashboard:desk")
    # Everything but the source is as in the person's own request.
    world.hold.start_run(key)
    world.chat._turn_owner_sent = True
    assert routine.refusal(world.state, "dashboard:desk", dict(ARGS)) == (
        "" if key == "dashboard:desk" else routine.NOT_FROM_HERE
    )
    origins = {"an app": SlotOrigin.APP}
    if key.startswith("dashboard:") and source in keys:
        other = world.state.get_or_create_slot(
            key.removeprefix("dashboard:"), origin=origins.get(source, SlotOrigin.USER)
        )
        other._turn_owner_sent = True
    if source.endswith("no request going"):
        world.hold.turn_ended("dashboard:desk")
    elif source.endswith("paused"):
        world.hold.pause()
    elif source.endswith("stopped"):
        world.hold.stop()
    elif source.endswith("other chat"):
        world.hold.start_run("dashboard:desk-2")
    elif source.endswith("words"):
        world.chat._turn_owner_sent = False
    assert routine.refusal(world.state, key, dict(ARGS)) == routine.NOT_FROM_HERE


def test_it_takes_only_words_and_a_time(world) -> None:
    _person_asks(world)
    assert (
        routine.refusal(world.state, "dashboard:desk", {**ARGS, "agent": None, "silent": False})
        == ""
    )
    for extra in (
        {"command": "ls"},
        {"approval_mode": "auto"},
        {"wait_for_host_sign_in": False},
        {"channel": "C1"},
    ):
        said = routine.refusal(world.state, "dashboard:desk", {**ARGS, **extra})
        assert said.startswith("Error") and next(iter(extra)) in said


@pytest.fixture
def tool(tmp_path, monkeypatch) -> Any:
    """``cron_add`` as the gateway's route calls it, on a store of its own."""
    from kiro_crew import mcp_cron
    from kiro_crew.mcp_caller import CallerContext, current_caller, set_current_caller

    monkeypatch.setattr(mcp_cron, "config_dir", lambda: tmp_path)

    def call(args: dict[str, Any], *, checked: bool) -> str:
        before = current_caller()
        caller = CallerContext(session_key="dashboard:desk", from_gateway=True)
        set_current_caller(replace(caller, works_in_apps=checked))
        try:
            return mcp_cron._call_tool_locally("cron_add", args)
        finally:
            set_current_caller(before)

    return call


def test_the_answer_names_the_routine_and_its_time_and_no_other_place(tool, tmp_path) -> None:
    answer = tool({**ARGS, "strict_schedule": True}, checked=True)
    [job] = CronService(tmp_path).list_jobs()
    assert job.works_in_apps is True and "Weekday summary" in answer and "9:00" in answer
    assert "chat tab" not in answer and "bell" not in answer


def test_a_caller_the_route_did_not_check_makes_none(tool, tmp_path) -> None:
    assert tool(dict(ARGS), checked=False) == routine.NOT_FROM_HERE
    assert tool({**ARGS, "works_in_apps": False}, checked=False).startswith("Added")
    [job] = CronService(tmp_path).list_jobs()
    assert job.works_in_apps is False


@pytest.mark.parametrize(
    ("edit", "stays"),
    [
        ({"name": "Summary"}, True),
        ({"message": "Write my summary in Notes.", "cron_expr": "0 9 * * 1-5"}, True),
        ({"message": "Empty the Trash."}, False),
        ({"cron_expr": "0 10 * * 1-5"}, False),
        ({"timezone": "Asia/Tokyo"}, False),
        ({"folder_id": "f1"}, True),
        ({"channel": "C0123456789"}, False),
        ({"agent_id": "someone"}, False),
        ({"timeout_secs": 60}, False),
        ({"strict_schedule": False}, False),
        ({"wait_for_host_sign_in": False}, False),
    ],
)
def test_other_words_or_another_time_are_not_what_the_person_asked_the_panel(
    tmp_path, edit: dict[str, Any], stays: bool
) -> None:
    crons = CronService(tmp_path)
    kwargs = {"cron_expr": "0 9 * * 1-5", "strict_schedule": True}
    job = crons.add_job("r", "Write my summary in Notes.", works_in_apps=True, **kwargs)
    crons.update_job(job.id, **edit)
    after = CronService(tmp_path).get_job(job.id)
    assert after.works_in_apps is stays and after.enabled is stays
    assert after.user_paused is not stays
    assert after.last_error == (None if stays else ROUTINE_CHANGED_NOTE)
    # Resumed, it is an ordinary job.
    crons.enable_job(job.id, True)
    resumed = CronService(tmp_path).get_job(job.id)
    assert resumed.enabled is True and resumed.works_in_apps is stays


# ── running one ──


def test_one_that_would_open_a_chat_more_than_once_a_day_is_refused(tool) -> None:
    said = tool({**ARGS, "cron_expr": "0 * * * *"}, checked=True)
    assert said.startswith("Error") and "at most once a day" in said


def _fire(world: SimpleNamespace, job: Any = JOB, *, manual: bool = False) -> Any:
    return routine.fire(world.state, job, manual=manual, gates=(world.gate,))


async def _over(world: SimpleNamespace, slot: _ChatSlot, *rows: tuple[str, str]) -> None:
    for role, content in rows:
        slot.messages.append({"role": role, "content": content})
    slot._task = None
    world.hold.turn_ended(desk._session_key(slot))


@pytest.mark.asyncio
async def test_each_run_is_a_run_in_a_new_chat_of_the_panel(world) -> None:
    world.agent.slot_name = "desk"
    seen = []
    for said in ("Written.", "Written again."):
        fired = asyncio.create_task(_fire(world))
        slot = await _running(world)
        world.turns.clear()
        run = world.hold.snapshot()
        assert slot._origin == SlotOrigin.DESKTOP_AGENT and slot.title == JOB.name
        assert run.state == "running" and run.session_key == desk._session_key(slot)
        assert world.agent.current_slot() is slot
        await _over(world, slot, ("assistant", said))
        assert await fired == (routine.DONE, said)
        seen.append(slot)
    assert seen[0] is not seen[1] and world.chat not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "how"),
    [
        ([("error", "Not signed in.")], (routine.FAILED, "Not signed in.")),
        ([("assistant", "I start."), ("error", "Cut off.")], (routine.FAILED, "Cut off.")),
        ([("error", "Again."), ("assistant", "Written.")], (routine.DONE, "Written.")),
        ([], (routine.FAILED, "The routine ended with no answer")),
    ],
)
async def test_a_turn_that_failed_is_a_failure(world, rows: Any, how: tuple[str, str]) -> None:
    fired = asyncio.create_task(_fire(world))
    await _over(world, await _running(world), *rows)
    assert await fired == how


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("what", "why"),
    [
        ("preview", "Ask Kiro Crew is off"),
        ("computer use", "Computer Use is off"),
        ("locked", "the Mac was locked"),
        (
            "no panel",
            "open Ask Kiro Crew once and leave Kiro Crew running",
        ),
        ("a run", "your own request was still running"),
        ("a turn", "your own request was still running"),
        ("words on their way", "your own request was still running"),
        ("asks meanwhile", "your own request was still running"),
        ("chats", "too many chats are open. Close some for the next run"),
        ("unchecked", "Kiro Crew could not check that you asked for it"),
        ("missed", "Kiro Crew was not running at that time"),
    ],
)
async def test_it_does_not_start_and_says_why(world, monkeypatch, what: str, why: str) -> None:
    job = JOB
    if what == "preview":
        world.agent.read_facts = lambda: desk.Facts(computer_use_on=True)
    elif what == "computer use":
        world.agent.read_facts = lambda: desk.Facts(preview=True)
    elif what == "locked":
        monkeypatch.setattr(routine, "_screen_locked", lambda: True)
    elif what == "no panel":
        world.here = False
    elif what == "a run":
        world.hold.start_run("dashboard:desk")
    elif what == "a turn":
        world.chat._task = asyncio.get_running_loop().create_future()
    elif what == "words on their way":
        world.chat._desktop_ask = Ask(None, "desktop-1", (0, 0), asyncio.get_running_loop().time())
    elif what == "asks meanwhile":

        async def asks(_state: Any) -> bool:
            world.hold.start_run("dashboard:desk")
            return True

        monkeypatch.setattr(panel_routes, "panel_takes_run", asks)
    elif what == "chats":
        monkeypatch.setattr("kiro_crew.dashboard.state.MAX_LIVE_SLOTS", 1)
    elif what == "unchecked":
        monkeypatch.setattr("kiro_crew.cron_service.auto_vouch.auto_withheld", lambda: True)
    else:
        at = time.time() - routine.LATE_SECS - 1
        job = SimpleNamespace(**{**vars(JOB), "schedule": SimpleNamespace(at_ts=at)})
    assert await _fire(world, job) == (routine.SKIPPED, f"Not run: {why}")
    assert world.turns == []
    # A time that was missed, and a request that goes on, wait on nothing.
    assert world.asked == (
        [] if what in ("a run", "a turn", "words on their way", "missed") else [job]
    )


@pytest.mark.asyncio
async def test_a_gate_of_the_scheduler_that_holds_it_back_starts_nothing(world) -> None:
    world.holds_back = True
    assert await _fire(world) == (routine.GATED, "")
    assert world.turns == []


@pytest.mark.asyncio
async def test_a_name_with_a_credential_is_kept_redacted_and_never_told_the_agent(world) -> None:
    key = "xoxb-" + "123456789012-123456789012-" + "abcdefghijklmnopqrstuvwx"
    job = SimpleNamespace(**{**vars(JOB), "name": f"Report {key}"})
    fired = asyncio.create_task(_fire(world, job))
    slot = await _running(world)
    assert key not in slot.title and key not in world.turns[0][1]
    [(role, text, _cls, meta)] = world.notices
    assert role == "notice" and text == f"Routine: {meta['routine']}" and key not in text
    assert slot._created_by == "cron:job1"
    await _over(world, slot, ("assistant", "Written."))
    await fired


@pytest.mark.asyncio
async def test_a_stop_with_the_next_request_right_behind_it_is_still_a_stop(world) -> None:
    fired = asyncio.create_task(_fire(world))
    slot = await _running(world)
    run = world.hold.stop(ending=True)
    slot._task = None
    world.hold.stop_done(run.run_id)
    world.hold.start_run("dashboard:desk")
    assert await fired == (routine.STOPPED, "Stopped by you")


@pytest.mark.asyncio
async def test_a_panel_that_does_not_answer_in_time_takes_no_run(monkeypatch) -> None:
    asked: list[Any] = []

    async def deliver(event: str, data: dict[str, Any]) -> int:
        asked.append((event, data["run"]))
        return 1

    monkeypatch.setattr(panel_routes, "OPEN_ANSWER_TIMEOUT_S", 0.01)  # flake-ok: no answer comes
    state = SimpleNamespace(deliver_ws_host_owners=deliver)
    assert await panel_routes.panel_takes_run(state) is False
    assert asked == [(panel_routes.OPEN_EVENT, True)]


@pytest.mark.asyncio
async def test_the_person_may_start_a_missed_one_by_hand(world) -> None:
    schedule = SimpleNamespace(at_ts=time.time() - routine.LATE_SECS - 1)
    job = SimpleNamespace(**{**vars(JOB), "schedule": schedule})
    fired = asyncio.create_task(_fire(world, job, manual=True))
    await _over(world, await _running(world), ("assistant", "Written."))
    assert (await fired)[0] == routine.DONE


@pytest.mark.asyncio
async def test_an_ask_whose_words_never_came_stops_no_routine(world) -> None:
    at = asyncio.get_running_loop().time() - routine._ASK_SECS - 1
    world.chat._desktop_ask = Ask(None, "desktop-1", (0, 0), at)
    fired = asyncio.create_task(_fire(world))
    await _over(world, await _running(world), ("assistant", "Written."))
    assert (await fired)[0] == routine.DONE


@pytest.mark.asyncio
async def test_the_persons_stop_is_neither_a_success_nor_a_failure(world) -> None:
    fired = asyncio.create_task(_fire(world))
    slot = await _running(world)
    run = world.hold.stop(ending=True)
    slot._task = None
    world.hold.stop_done(run.run_id)
    assert await fired == (routine.STOPPED, "Stopped by you")


@pytest.mark.asyncio
async def test_the_schedulers_deadline_stops_the_run(world, monkeypatch) -> None:
    stopped: list[Any] = []
    monkeypatch.setattr(desk, "begin_stop", lambda _agent, run: stopped.append(run))
    fired = asyncio.create_task(_fire(world))
    await _running(world)
    fired.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fired
    assert [run.state for run in stopped] == ["stopped"]


# ── the scheduler's branch and the tool's route ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "row"),
    [
        (routine.DONE, "success"),
        (routine.SKIPPED, "skipped"),
        (routine.STOPPED, "stopped"),
        (routine.FAILED, "failure"),
    ],
)
async def test_the_scheduler_counts_only_what_ran(
    tmp_path, monkeypatch, how: str, row: str
) -> None:
    gw, job = _make_gw_for_llm(), _make_llm_job()
    job.works_in_apps, job.consecutive_failures, job.last_status = True, 2, "error"
    gw._alert_cron_failure = AsyncMock(return_value=True)
    fire = AsyncMock(return_value=(how, "What to say."))
    monkeypatch.setattr(routine, "fire", fire)
    await _execute(gw, job, tmp_path)
    fire.assert_awaited_once_with(gw.dashboard_state, job, manual=False, gates=ANY)
    gw.sessions.get_or_create.assert_not_awaited()
    ran = how in (routine.DONE, routine.FAILED)
    assert job.run_skipped is not ran
    _, status, _ = close_run(job, started_at=1.0, generation=1, being_cancelled=False)
    assert status == row
    assert job.last_status == ("ok" if how == routine.DONE else "error")
    if how == routine.DONE:
        assert job.consecutive_failures == 0
    elif not ran:
        assert job.consecutive_failures == 2 and job.last_result == "What to say."
    else:
        assert job.consecutive_failures == 3 and job.last_error == "What to say."
        gw._alert_cron_failure.assert_awaited_once_with(job, "What to say.")


@pytest.mark.asyncio
@pytest.mark.parametrize("asks", ["the person", "another chat"])
async def test_the_route_makes_one_for_the_person_only(tmp_path, monkeypatch, asks: str) -> None:
    async def store(_request: Any, _state: Any, _operation: str) -> Any:
        return "", None

    monkeypatch.setattr(cron, "resolve_lesson_memory_store", store)
    key = "dashboard:desk" if asks == "the person" else "dashboard:chat-1"
    monkeypatch.setattr(member_memory_auth, "memory_request_identity", lambda _r: (key, True))
    state = _make_state(tmp_path / "log")
    state.crons = CronService(base_dir=config_dir())
    persons = {"dashboard:desk"}
    monkeypatch.setattr(routine, "_persons_request", lambda _state, session: session in persons)

    @web.middleware
    async def internal(request: web.Request, handler: Any) -> Any:
        request["internal_auth"] = True
        return await handler(request)

    app = web.Application(middlewares=[internal])
    app["state"] = state
    app.router.add_post("/api/crons/tools", cron.api_cron_tools)
    async with TestClient(TestServer(app)) as client:
        made = await client.post(
            "/api/crons/tools",
            json={"name": "cron_add", "arguments": {**ARGS, "hide_in_chat": False}},
            headers={"X-Session-Key": key},
        )
        said = (await made.json())["result"]
    jobs = CronService(base_dir=config_dir()).list_jobs()
    if asks == "the person":
        assert said.startswith("Added job") and said.endswith(routine.MADE)
        assert [(job.works_in_apps, job.strict_schedule) for job in jobs] == [(True, True)]
        for words in (
            "language of their request",
            "routine's name",
            "when it runs",
            "what it does in which app",
            "remove it",
        ):
            assert words in said
    else:
        assert said == routine.NOT_FROM_HERE and jobs == []
