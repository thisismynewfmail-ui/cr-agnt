"""PANEL → SCHEDULE VIEW: a scheduled task's run, live, in the chat window.

On, a scheduled task starting moves the console to BENCH and shows that run
as it happens — its prompt, each step's thinking and tool calls, its reply —
and a newer run takes the window over from an older one. Off, runs carry on
in the background and the window never moves.

It is a view: the bench's agent stays on the reader's own conversation, which
comes back the moment the reader acts on the bench. Driven against the real
execution ledger and session store, and — once — with the real scheduler
running a task in another process, the way the gateway does.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

pytest.importorskip("textual")

from cron.executions import (  # noqa: E402
    create_execution,
    finish_execution,
    mark_execution_running,
)
from curie_cli.bench_ui import schedule  # noqa: E402
from curie_cli.bench_ui.app import BenchConsole  # noqa: E402
from curie_cli.bench_ui.panes import BenchPane, Fold, ToggleSwitch  # noqa: E402
from curie_cli.bench_ui.schedule_follow import (  # noqa: E402
    LiveRun,
    RunFollower,
    is_live,
    live_runs,
    prompt_as_written,
    run_session,
    signature,
)
from curie_cli.bench_ui.schedule_view import schedule_view_note  # noqa: E402
from curie_cli.bench_ui.settings import KEY_SCHEDULE_VIEW, read_settings, write_setting  # noqa: E402

from tests.curie_cli.bench_ui.test_console import _StubBridge, _transcript_text  # noqa: E402

OWN_SESSION = "bench_own_conversation"


def _run(coro):
    return asyncio.run(coro)


async def _settle(pilot, times: int = 4) -> None:
    for _ in range(times):
        await pilot.pause()


async def _until(pilot, condition, timeout: float = 30.0, tick=None,
                 what: str = "the console") -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        if tick is not None:
            tick()
        await pilot.pause(0.05)


def _write_config(text: str) -> None:
    with open(os.path.join(os.environ["CURIE_HOME"], "config.yaml"), "w") as fh:
        fh.write(text)


def _db():
    from curie_state import SessionDB

    return SessionDB()


def _make_task(name: str, prompt: str = "check the morning things"):
    task, problem = schedule.create_task(
        name=name,
        prompt=prompt,
        spec=schedule.ScheduleSpec(mode=schedule.MODE_EVERY, every_value=1, every_unit="h"),
        deliver="local",
    )
    assert task is not None, problem
    return task


class _Run:
    """A run written the way the scheduler and its agent write one."""

    _serial = 0

    def __init__(self, task):
        self.task = task
        attempt = create_execution(task.id, source="builtin")
        mark_execution_running(attempt["id"])
        self.execution_id = attempt["id"]
        _Run._serial += 1
        # One session per run, named like the scheduler names them; the
        # serial keeps two runs in one second apart.
        stamp = (datetime.now() + timedelta(seconds=_Run._serial)).strftime("%Y%m%d_%H%M%S")
        self.session_id = f"cron_{task.id}_{stamp}"
        _db().create_session(session_id=self.session_id, source="cron", model="m")

    def say(self, role: str, content=None, **fields) -> None:
        _db().append_message(self.session_id, role, content, **fields)

    def finish(self) -> None:
        finish_execution(self.execution_id, success=True)


class _OwnBridge(_StubBridge):
    """The reader's own conversation, stored, and nothing running."""

    def ensure_agent(self) -> bool:
        self._agent = SimpleNamespace(session_id=OWN_SESSION)
        return True


def _store_own_conversation() -> None:
    db = _db()
    db.create_session(session_id=OWN_SESSION, source="cli", model="m")
    db.append_message(OWN_SESSION, "user", "my own question")
    db.append_message(OWN_SESSION, "assistant", "my own answer", reasoning="my own thinking")


def _entries(app) -> list:
    return [kind for kind, _t, _w in app.query_one(BenchPane)._entries]


@pytest.fixture(autouse=True)
def _own_cwd(tmp_path, monkeypatch):
    """Each test already has its own CURIE_HOME (the suite's conftest), and
    keeps it: the conftest also points the session store's default path
    there, so moving CURIE_HOME elsewhere would split the console (reading
    that store) from a scheduler subprocess (writing under CURIE_HOME)."""
    monkeypatch.chdir(tmp_path)
    yield tmp_path


# ── The pieces ───────────────────────────────────────────────────────────


def test_only_runs_started_since_the_last_look_are_new():
    old, new, newer = (LiveRun(f"e{i}", "job", float(i)) for i in range(3))
    follower = RunFollower()
    follower.prime([old])
    assert follower.newest_new([old]) is None
    assert follower.newest_new([old, new, newer]) == newer
    assert follower.newest_new([old, new, newer]) is None


def test_the_task_s_own_prompt_is_what_is_shown_of_the_scheduler_s_request():
    wrapped = "[IMPORTANT: You are running as a scheduled cron job. ...]\n\ncheck the logs"
    assert prompt_as_written(wrapped, "check the logs") == "check the logs"
    assert prompt_as_written("something else entirely", "check the logs") == "something else entirely"
    assert prompt_as_written(wrapped, "") == wrapped


def test_a_message_that_changed_is_told_from_one_that_only_grew():
    message = {"role": "assistant", "content": "partial", "reasoning": "r"}
    assert signature(message) == signature(dict(message))
    assert signature(message) != signature({**message, "content": "rewritten"})
    assert signature(message) != signature({**message, "reasoning": ""})


def test_the_note_says_what_the_switch_does_either_way():
    on = " ".join(schedule_view_note(True))
    assert "live" in on and "newer run takes over" in on and "own conversation" in on
    assert "background" in " ".join(schedule_view_note(False))


def test_a_run_s_conversation_is_one_opened_at_or_after_its_claim():
    task = _make_task("Matching")
    existing = f"cron_{task.id}_20200101_000000"
    _db().create_session(session_id=existing, source="cron", model="m")
    # Claimed an hour from now: the conversation already there is a previous
    # run's, never this one's.
    assert run_session(LiveRun("later", task.id, time.time() + 3600)) == ""
    assert run_session(LiveRun("now", task.id, time.time() - 1)) == existing


def test_live_runs_and_their_conversations_come_from_the_ledger_and_the_store():
    task = _make_task("Ledger check")
    db = _db()
    assert live_runs() == []

    attempt = create_execution(task.id, source="builtin")
    [claimed] = live_runs()
    assert claimed.job_id == task.id and is_live(claimed)
    assert run_session(claimed) == ""
    mark_execution_running(attempt["id"])
    run_sid = f"cron_{task.id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    db.create_session(session_id=run_sid, source="cron", model="m")
    assert run_session(claimed) == run_sid
    finish_execution(attempt["id"], success=True)
    assert live_runs() == [] and not is_live(claimed)


# ── The console ──────────────────────────────────────────────────────────


def test_off_a_starting_run_leaves_the_window_alone():
    _write_config("ui:\n  schedule_view: false\n")
    _store_own_conversation()
    task = _make_task("Quiet task")

    async def scenario():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 50)) as pilot:
            await _settle(pilot)
            app.show_pane("panel")
            await _settle(pilot)
            run = _Run(task)
            run.say("user", "check the morning things")
            for _ in range(3):
                app._tick_schedule()
                await _settle(pilot, 2)
            assert app.active_pane == "panel"
            assert app._following is None
            assert "SCHEDULED TASK" not in _transcript_text(app)

    _run(scenario())


def test_on_a_starting_run_is_shown_live_step_by_step_and_its_end_is_marked():
    _write_config("ui:\n  schedule_view: true\n")
    _store_own_conversation()
    task = _make_task("Morning check")

    async def scenario():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 60)) as pilot:
            await _settle(pilot)
            app.show_pane("panel")
            await _settle(pilot)

            run = _Run(task)
            run.say("user", "[IMPORTANT: scheduler instructions]\n\ncheck the morning things")
            app._tick_schedule()
            await _settle(pilot)
            assert app.active_pane == "bench"
            text = _transcript_text(app)
            assert "SCHEDULED TASK — Morning check" in text
            assert "check the morning things" in text
            assert "scheduler instructions" not in text
            assert "my own question" not in text
            assert _entries(app) == ["head", "note", "auto"]

            # A step: thinking and a tool call, then its result.
            run.say("assistant", "", reasoning="look at the logs first",
                    tool_calls=[{"id": "1", "type": "function",
                                 "function": {"name": "read_file", "arguments": "{}"}}])
            run.say("tool", "log contents", tool_call_id="1")
            app._tick_schedule()
            await _settle(pilot)
            assert _entries(app) == ["head", "note", "auto", "fold"]
            fold = app.query_one(Fold)
            assert fold._lines == [("reasoning", "look at the logs first"), ("tool", "read_file")]

            # The reply, then the end of the run.
            run.say("assistant", "All quiet this morning.", reasoning="nothing unusual")
            app._tick_schedule()
            await _settle(pilot)
            assert _entries(app) == ["head", "note", "auto", "fold", "reply"]
            assert app._following.live

            # Ctrl+C on the bench cannot reach the scheduler's run; it says
            # where its STOP is, and leaves the view up.
            await pilot.press("ctrl+c")
            await _settle(pilot)
            notice = str(app.query_one("#notice").render())
            assert "Morning check" in notice and "STOP" in notice
            assert app._following is not None and app._following.live

            run.finish()
            app._tick_schedule()
            await _settle(pilot)
            assert not app._following.live
            assert _entries(app)[-1] == "note"
            assert "finished" in _transcript_text(app)
            # Drawn once each, however many ticks pass.
            for _ in range(3):
                app._tick_schedule()
            await _settle(pilot)
            assert _entries(app) == ["head", "note", "auto", "fold", "reply", "note"]

    _run(scenario())


def test_a_newer_run_takes_the_window_over():
    _write_config("ui:\n  schedule_view: true\n")
    first, second = _make_task("First task"), _make_task("Second task")

    async def scenario():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 50)) as pilot:
            await _settle(pilot)
            one = _Run(first)
            one.say("user", "first prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following.name == "First task"
            two = _Run(second)
            two.say("user", "second prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following.name == "Second task"
            text = _transcript_text(app)
            assert "second prompt" in text and "first prompt" not in text
            # The older one still running does not take it back.
            one.say("assistant", "first reply")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following.name == "Second task"
            assert "first reply" not in _transcript_text(app)

    _run(scenario())


def test_a_run_starting_mid_reply_waits_for_the_reply_and_must_still_be_live():
    _write_config("ui:\n  schedule_view: true\n")
    task, quick = _make_task("Waits"), _make_task("Too quick")

    async def scenario():
        bridge = _OwnBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 50)) as pilot:
            await _settle(pilot)
            release = threading.Event()
            bridge._worker = threading.Thread(target=release.wait, args=(10,), daemon=True)
            bridge._worker.start()

            run = _Run(task)
            run.say("user", "a prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is None and app._follow_pending is not None

            release.set()
            bridge._worker.join()
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is not None and app._following.name == "Waits"

            # One that starts and finishes while the reader's reply runs is
            # not live by the time the window is free: it is not shown.
            app._end_following(restore=True)
            release.clear()
            bridge._worker = threading.Thread(target=release.wait, args=(10,), daemon=True)
            bridge._worker.start()
            brief = _Run(quick)
            app._tick_schedule()
            brief.finish()
            release.set()
            bridge._worker.join()
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is None

    _run(scenario())


def test_typing_puts_the_reader_s_conversation_back_and_sends_it_there():
    _write_config("ui:\n  schedule_view: true\n")
    _store_own_conversation()
    task = _make_task("Interrupted")

    async def scenario():
        bridge = _OwnBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 50)) as pilot:
            await _settle(pilot)
            run = _Run(task)
            run.say("user", "the task's prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is not None

            composer = app.query_one("#composer")
            composer.text = "a question of my own"
            app._submit_turn()
            await _until(pilot, lambda: "acknowledged." in _transcript_text(app))
            assert app._following is None
            assert bridge.submitted == ["a question of my own"]
            text = _transcript_text(app)
            assert "my own question" in text and "my own answer" in text
            assert "the task's prompt" not in text
            # The view stays down: the run is not put back over the reply.
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is None

    _run(scenario())


def test_turning_it_off_puts_the_reader_s_conversation_back():
    _write_config("ui:\n  schedule_view: true\n")
    _store_own_conversation()
    task = _make_task("Switched off")

    async def scenario():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 70)) as pilot:
            await _settle(pilot)
            run = _Run(task)
            run.say("user", "the task's prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is not None

            app.show_pane("panel")
            await _settle(pilot)
            switch = app.query_one("#switch-view-schedule", ToggleSwitch)
            assert switch.is_on
            switch.scroll_visible(animate=False)
            await _settle(pilot)
            await pilot.click("#switch-view-schedule")
            await _settle(pilot)
            assert not switch.is_on
            assert read_settings().schedule_view is False
            assert app._following is None
            text = _transcript_text(app)
            assert "my own question" in text and "the task's prompt" not in text

            # Off, a new run is left to the background.
            _Run(_make_task("Next one")).say("user", "next prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is None and app.active_pane == "panel"

    _run(scenario())


def test_switched_on_with_a_run_going_it_shows_that_run_but_never_at_start_up():
    task = _make_task("Already going")
    _write_config("ui:\n  schedule_view: true\n")
    run = _Run(task)
    run.say("user", "long job")

    async def opened_with_it_on():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 70)) as pilot:
            await _settle(pilot)
            app._tick_schedule()
            await _settle(pilot)
            # Opening the console is not a run starting.
            assert app._following is None

    async def thrown_on_while_it_runs():
        _write_config("ui:\n  schedule_view: false\n")
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 70)) as pilot:
            await _settle(pilot)
            app.run_keyline_action("view-schedule")
            await _settle(pilot)
            assert app._following is not None and app._following.name == "Already going"
            assert app.active_pane == "bench"

    _run(opened_with_it_on())
    _run(thrown_on_while_it_runs())


def test_navigation_replaces_the_view_and_the_switch_follows_another_window():
    _write_config("ui:\n  schedule_view: false\n")
    _store_own_conversation()
    task = _make_task("Navigated away")

    async def scenario():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 50)) as pilot:
            await _settle(pilot)
            app._sync.prime()
            write_setting(KEY_SCHEDULE_VIEW, True)
            app._poll_shared_stores()
            await _settle(pilot)
            assert app._schedule_view is True

            run = _Run(task)
            run.say("user", "the task's prompt")
            app._tick_schedule()
            await _settle(pilot)
            assert app._following is not None

            # Ctrl+B acts on the reader's conversation, so it comes back
            # first — and it is the reader's last exchange that is taken back.
            app.run_keyline_action("back")
            await _settle(pilot)
            assert app._following is None
            assert app.query_one("#composer").text == "my own question"
            assert "the task's prompt" not in _transcript_text(app)

            run.say("assistant", "a reply nobody is watching")
            app._tick_schedule()
            await _settle(pilot)
            assert "a reply nobody is watching" not in _transcript_text(app)

    _run(scenario())


# ── The real scheduler, in another process ───────────────────────────────


class _StreamingModel(BaseHTTPRequestHandler):
    """A model that thinks, slowly enough for a run to be watched."""

    def log_message(self, *_a):
        pass

    def do_GET(self):  # noqa: N802
        body = json.dumps({"data": [{"id": "qwen3.6-35b-a3b"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        time.sleep(1.5)
        prompt = max(50, len(json.dumps(request)) // 3)
        usage = {"prompt_tokens": prompt, "completion_tokens": 5, "total_tokens": prompt + 5}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "checking the morning"}}]},
            {"choices": [{"index": 0, "delta": {"content": "Everything is in order."}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
        ):
            chunk.update({"id": "c", "object": "chat.completion.chunk", "model": request.get("model")})
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")


def test_a_run_the_real_scheduler_starts_elsewhere_is_shown_here():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StreamingModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    _write_config(
        "model:\n  provider: custom\n"
        f"  base_url: http://127.0.0.1:{port}/v1\n"
        "  default: qwen3.6-35b-a3b\n  context_length: 131072\n"
        "ui:\n  schedule_view: true\n"
    )
    task = _make_task("Morning check")

    async def scenario():
        app = BenchConsole(bridge=_OwnBridge())
        async with app.run_test(size=(140, 60)) as pilot:
            await _settle(pilot)
            app.show_pane("panel")
            await _settle(pilot)
            assert not schedule.run_now(task.id)
            scheduler = subprocess.Popen(
                [sys.executable, "-c", "from cron.scheduler import tick; tick(verbose=False)"],
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            try:
                await _until(pilot, lambda: app._following is not None, timeout=60,
                             tick=app._tick_schedule, what="the run to be shown")
                assert app.active_pane == "bench"
                await _until(pilot, lambda: "Everything is in order." in _transcript_text(app),
                             timeout=90, tick=app._tick_schedule, what="the run's reply")
                await _until(pilot, lambda: not app._following.live, timeout=60,
                             tick=app._tick_schedule, what="the run's end")
            except AssertionError as exc:
                scheduler.kill()
                said = scheduler.communicate(timeout=30)[0]
                raise AssertionError(f"{exc}; the scheduler said:\n{said[-3000:]}") from exc
            finally:
                if scheduler.poll() is None:
                    scheduler.wait(timeout=120)
            text = _transcript_text(app)
            assert "SCHEDULED TASK — Morning check" in text
            assert "check the morning things" in text
            assert "finished" in text
            assert app.query_one(Fold)._lines[0] == ("reasoning", "checking the morning")

    try:
        _run(scenario())
    finally:
        server.shutdown()
