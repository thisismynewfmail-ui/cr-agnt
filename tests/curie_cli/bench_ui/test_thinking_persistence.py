"""Saved thinking comes back with the conversation, however it is reached.

A turn's thinking is stored with it (``reasoning`` / ``reasoning_content`` in
the session store), so a conversation picked in the logbook, switched back
to, or reopened after the console was closed must bring it back twice over:

* **to the model** — with PRESERVE on, every earlier turn's thinking goes
  back on the next request, exactly as it would have in the live session;
* **to the reader** — each reply's THINKING fold is redrawn above it, with
  the tool calls of that step, where the live turn drew it.

And a new chat starts with PRESERVE in force from its first turn on. Driven
end to end: a real bridge, a recording server whose model thinks, the real
session store, and — for the restart — a second process.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

pytest.importorskip("textual")

from curie_cli.bench_ui.agent_bridge import AgentBridge  # noqa: E402
from curie_cli.bench_ui.app import BenchConsole  # noqa: E402
from curie_cli.bench_ui.panes import (  # noqa: E402
    BenchPane,
    Fold,
    _Retired,
    called_tools,
    stored_thinking,
)

from tests.agent.test_thinking_template import _ThinkingServer  # noqa: E402
from tests.curie_cli.bench_ui.test_console import _StubBridge  # noqa: E402

THOUGHT = re.compile(r"thought number \d+")


def _run(coro):
    return asyncio.run(coro)


async def _settle(pilot, times: int = 4) -> None:
    for _ in range(times):
        await pilot.pause()


async def _until(pilot, condition, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the console")
        await pilot.pause(0.05)


def _folds(app) -> list:
    """Every block of workings in the transcript, as ``(lines, tools)``."""
    pane = app.query_one(BenchPane)
    out = []
    for kind, _text, widget in pane._entries:
        if kind != "fold":
            continue
        if isinstance(widget, (Fold, _Retired)):
            out.append((list(widget._lines if isinstance(widget, Fold) else widget.lines),
                        list(widget._tools if isinstance(widget, Fold) else widget.tools)))
    return out


def _shown_thoughts(app) -> list:
    return [text for lines, _tools in _folds(app) for kind, text in lines if kind == "reasoning"]


def _main_requests() -> list:
    return [r for r in _ThinkingServer.log if r.get("tools")]


def _replayed(request) -> list:
    return [m.get("reasoning_content") for m in request["messages"] if m["role"] == "assistant"]


# ── Reading a stored turn ────────────────────────────────────────────────


def test_a_stored_turn_s_thinking_is_read_from_either_field_and_never_a_pad():
    assert stored_thinking({"role": "assistant", "reasoning": "weighed it"}) == "weighed it"
    assert stored_thinking({"reasoning": "", "reasoning_content": "from the wire"}) == "from the wire"
    assert stored_thinking({"reasoning_content": " "}) == ""
    assert stored_thinking({"content": "no thinking"}) == ""
    assert stored_thinking(None) == ""


def test_a_stored_turn_s_tool_calls_are_read_by_name():
    calls = [
        {"id": "1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        {"id": "2", "name": "terminal"},
        {"id": "3", "function": {"arguments": "{}"}},
        "junk",
    ]
    assert called_tools({"tool_calls": calls}) == ["read_file", "terminal"]
    assert called_tools({"tool_calls": None}) == []


# ── Redrawing it ─────────────────────────────────────────────────────────


HISTORY = [
    {"role": "user", "content": "find the bug"},
    # A step that is only thinking and a tool call — no words of its own.
    {"role": "assistant", "content": "", "reasoning": "first I should read the file",
     "tool_calls": [{"id": "a", "type": "function",
                     "function": {"name": "read_file", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "a", "content": "def f(): return 1/0"},
    {"role": "assistant", "content": "It divides by zero.",
     "reasoning": "the file divides by zero"},
    {"role": "assistant", "content": "[compaction summary]", "display_kind": "summary",
     "reasoning": "never shown"},
    {"role": "user", "content": "thanks"},
    {"role": "assistant", "content": "You're welcome.", "reasoning_content": " "},
]


@pytest.mark.parametrize("workings_open", [False, True])
def test_a_reloaded_conversation_shows_its_thinking_where_the_live_one_did(workings_open):
    with open(os.path.join(os.environ["CURIE_HOME"], "config.yaml"), "w") as fh:
        fh.write(f"ui:\n  workings_open: {str(workings_open).lower()}\n")

    async def scenario():
        app = BenchConsole(bridge=_StubBridge())
        async with app.run_test(size=(140, 60)) as pilot:
            await _settle(pilot)
            app.query_one(BenchPane).clear_transcript()
            app._replay(HISTORY)
            await _settle(pilot)
            pane = app.query_one(BenchPane)
            kinds = [kind for kind, _t, _w in pane._entries]
            # The two steps of the first answer share one block, above it.
            assert kinds == ["user", "fold", "reply", "user", "reply"]
            [(lines, tools)] = _folds(app)
            assert tools == ["read_file"]
            assert lines == [
                ("reasoning", "first I should read the file"),
                ("tool", "read_file"),
                ("reasoning", "the file divides by zero"),
            ]
            fold = next(w for k, _t, w in pane._entries if k == "fold")
            assert fold.collapsed is (not workings_open)
            assert not fold._live, "a redrawn block is finished, not streaming"
            # A pad is not thinking; a compaction marker is not conversation.
            assert "never shown" not in json.dumps(_folds(app))

    _run(scenario())


def test_a_conversation_ending_on_a_tool_call_closes_its_block():
    async def scenario():
        app = BenchConsole(bridge=_StubBridge())
        async with app.run_test(size=(140, 60)) as pilot:
            await _settle(pilot)
            app.query_one(BenchPane).clear_transcript()
            app._replay(HISTORY[:2])
            await _settle(pilot)
            pane = app.query_one(BenchPane)
            assert pane._fold is None and not pane.in_workings
            assert _shown_thoughts(app) == ["first I should read the file"]

    _run(scenario())


# ── End to end ───────────────────────────────────────────────────────────


@pytest.fixture
def thinking_home(tmp_path, monkeypatch):
    _ThinkingServer.log = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ThinkingServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    monkeypatch.chdir(tmp_path)
    with open(os.path.join(os.environ["CURIE_HOME"], "config.yaml"), "w") as fh:
        fh.write(
            "model:\n"
            "  provider: custom\n"
            f"  base_url: http://127.0.0.1:{port}/v1\n"
            "  default: qwen3.6-35b-a3b\n"
            "  context_length: 131072\n"
            "agent:\n"
            "  preserve_thinking: true\n"
            "  reasoning_effort: high\n"
        )
    yield port
    server.shutdown()


async def _turn(app, pilot, message: str) -> None:
    before = len(_main_requests())
    app.show_pane("bench")
    app._send(message)
    await _until(pilot, lambda: len(_main_requests()) > before and not app.bridge.busy)
    await _until(pilot, lambda: app._turn_started_at is None)
    await _settle(pilot)


async def _open(app, pilot, sid: str) -> None:
    app._open_session(sid)
    await _until(pilot, lambda: app.bridge.session_id == sid and not app.bridge.busy)
    await _until(pilot, lambda: any(k == "reply" for k, _t, _w in app.query_one(BenchPane)._entries))
    await _settle(pilot)


def test_saved_thinking_survives_a_new_chat_a_switch_back_and_a_restart(thinking_home):
    state: dict = {}

    async def first_run():
        app = BenchConsole(bridge=AgentBridge())
        async with app.run_test(size=(150, 70)) as pilot:
            await _until(pilot, lambda: app.bridge._agent is not None)
            await _settle(pilot)
            await _turn(app, pilot, "first question")
            await _turn(app, pilot, "second question")
            state["sid"] = app.bridge.session_id
            live = _shown_thoughts(app)
            assert len(live) == 2 and all(THOUGHT.fullmatch(t) for t in live), live
            state["thoughts"] = live

            # A new chat: PRESERVE is in force there too, from its first turn.
            app._start_new_session()
            await _until(pilot, lambda: app.bridge.session_id not in (None, state["sid"]))
            await _settle(pilot)
            assert _folds(app) == []
            await _turn(app, pilot, "a fresh chat")
            await _turn(app, pilot, "a fresh chat, again")
            fresh = _replayed(_main_requests()[-1])
            assert len(fresh) == 1 and THOUGHT.fullmatch(fresh[0]), fresh

            # Switching back: the thinking is shown, and sent.
            await _open(app, pilot, state["sid"])
            assert _shown_thoughts(app) == state["thoughts"]
            await _turn(app, pilot, "back in the first chat")
            assert _replayed(_main_requests()[-1]) == state["thoughts"]
            state["thoughts"] = _shown_thoughts(app)
            assert len(state["thoughts"]) == 3

    async def after_restart():
        # A new console and a new agent: nothing carried over in memory.
        app = BenchConsole(bridge=AgentBridge())
        async with app.run_test(size=(150, 70)) as pilot:
            await _until(pilot, lambda: app.bridge._agent is not None)
            await _settle(pilot)
            await _open(app, pilot, state["sid"])
            assert _shown_thoughts(app) == state["thoughts"]
            await _turn(app, pilot, "after the restart")
            assert _replayed(_main_requests()[-1]) == state["thoughts"]

    _run(first_run())
    _run(after_restart())


def test_a_second_process_reads_the_thinking_back(thinking_home):
    """The restart, as a restart: another interpreter opens the conversation."""

    async def scenario():
        app = BenchConsole(bridge=AgentBridge())
        async with app.run_test(size=(150, 70)) as pilot:
            await _until(pilot, lambda: app.bridge._agent is not None)
            await _settle(pilot)
            await _turn(app, pilot, "first question")
            await _turn(app, pilot, "second question")
            return app.bridge.session_id, _shown_thoughts(app)

    sid, thoughts = _run(scenario())
    script = textwrap.dedent(
        """
        import json, sys
        from curie_cli.bench_ui.agent_bridge import AgentBridge
        from curie_cli.bench_ui.panes import stored_thinking
        bridge = AgentBridge()
        shown = bridge.load_session(sys.argv[1])
        print(json.dumps({
            "model": [stored_thinking(m) for m in bridge._history if m.get("role") == "assistant"],
            "shown": [stored_thinking(m) for m in shown if m.get("role") == "assistant"],
            "preserve": bridge._agent.preserve_thinking,
        }))
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script, sid],
        capture_output=True, text=True, timeout=180,
        cwd=os.getcwd(), env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["model"] == thoughts
    assert result["shown"] == thoughts
    assert result["preserve"] is True
