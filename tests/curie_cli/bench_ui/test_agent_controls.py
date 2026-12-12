"""PANEL → MODEL, THINKING and NAME.

* NAME (``ui.name``) re-letters everything that names the agent — the reply's
  speaker label and gutter, the copied chat, the title plate in both skins,
  the app's title — and nothing else.
* THINKING writes ``agent.reasoning_effort`` (OFF / LOW / HIGH / XHIGH) and
  ``agent.preserve_thinking``, the keys every surface reads, and puts both on
  the live agent from its next request. A model with its own
  ``agent.reasoning_overrides`` entry is set there, or the button would do
  nothing for it.
* MODEL lists the models this install has set up and moves the conversation
  onto the one selected — end to end here, against two recording servers.
* All of it follows a change written by another window.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

pytest.importorskip("textual")

from curie_cli.bench_ui import dos, naming  # noqa: E402
from curie_cli.bench_ui.agent_bridge import AgentBridge  # noqa: E402
from curie_cli.bench_ui.agent_controls import (  # noqa: E402
    reasoning_readout,
    thinking_note,
)
from curie_cli.bench_ui.app import BenchConsole  # noqa: E402
from curie_cli.bench_ui.model_catalog import (  # noqa: E402
    RECENT_LIMIT,
    ModelChoice,
    configured_models,
    in_force,
    read_recent,
    remember,
    switch_request,
)
from curie_cli.bench_ui.panes import BenchPane, Entry, PanelButton, ToggleSwitch  # noqa: E402
from curie_cli.bench_ui.settings import (  # noqa: E402
    KEY_NAME,
    KEY_PRESERVE_THINKING,
    KEY_REASONING_EFFORT,
    REASONING_LEVELS,
    read_settings,
    reasoning_level,
    reasoning_write_key,
    write_setting,
)

from tests.curie_cli.bench_ui.test_console import (  # noqa: E402
    _StubBridge,
    _flatten,
    _transcript_text,
)


def _run(coro):
    return asyncio.run(coro)


async def _settle(pilot, times: int = 4) -> None:
    for _ in range(times):
        await pilot.pause()


async def _until(pilot, condition, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the console")
        await pilot.pause(0.05)


def _config_path() -> str:
    return os.path.join(os.environ["CURIE_HOME"], "config.yaml")


def _write_config(text: str) -> None:
    with open(_config_path(), "w") as fh:
        fh.write(text)


def _raw_config() -> dict:
    import yaml

    with open(_config_path()) as fh:
        return yaml.safe_load(fh) or {}


def _plate_text(app) -> str:
    """The title plate's text, in either skin: a Rich panel on the bench,
    a line of text on the phosphor."""
    visual = app.query_one("#masthead").visual
    renderable = getattr(visual, "_renderable", None)
    if renderable is not None:
        return _flatten(renderable)
    return str(getattr(visual, "plain", visual))


class _ThinkingBridge(_StubBridge):
    """A stub bridge whose agent has the attributes THINKING sets."""

    def ensure_agent(self) -> bool:
        if self._agent is None:
            self._agent = SimpleNamespace(
                model="qwen3.6-35b-a3b",
                provider="custom",
                requested_provider="custom",
                base_url="http://127.0.0.1:8080/v1",
                api_mode="chat_completions",
                request_overrides={},
                reasoning_config=None,
                preserve_thinking=False,
            )
        return True


# ── NAME ─────────────────────────────────────────────────────────────────


def test_the_shipped_name_draws_exactly_what_the_console_always_drew():
    assert naming.masthead_titles("") == dos.MASTHEAD_TITLES
    assert naming.preview_sample("") == dos.PREVIEW_SAMPLE
    assert naming.plate_title(None) == "CURIE AGENT — BENCH TERMINAL"
    assert naming.app_title("") == "Curie Agent"
    assert naming.with_name(Entry.MARKS, "") is Entry.MARKS
    assert naming.with_name(dos.ENTRY_MARKS, "Curie") is dos.ENTRY_MARKS
    assert naming.gutter_width("") == naming.GUTTER_MIN


@pytest.mark.parametrize(
    "typed,expected",
    [
        ("Jarvis", "Jarvis"),
        ("  Ada   Lovelace  ", "Ada Lovelace"),
        ("Bad\nName\x1b", "Bad Name"),
        ("", naming.DEFAULT_NAME),
        ("   ", naming.DEFAULT_NAME),
        (None, naming.DEFAULT_NAME),
        (42, naming.DEFAULT_NAME),
        ("x" * 40, "x" * naming.MAX_NAME),
    ],
)
def test_a_name_is_made_safe_to_draw(typed, expected):
    assert naming.normalise_name(typed) == expected


def test_a_longer_name_widens_the_gutter_within_bounds():
    assert naming.gutter_width("Jarvis") == len("▮ JARVIS") + 1
    assert naming.gutter_width("A name far too long for the gutter") == naming.GUTTER_MAX
    reply = naming.with_name(Entry.MARKS, "Jarvis")["reply"]
    assert reply == ("▮ JARVIS", "▮", "accent")
    assert naming.with_name(dos.ENTRY_MARKS, "Jarvis")["reply"][0] == "■ JARVIS"


@pytest.mark.parametrize("mode", ["bench", "dos"])
def test_naming_the_agent_relabels_everything_that_says_curie(mode):
    _write_config("ui:\n  name: ''\n")

    async def scenario():
        app = BenchConsole(bridge=_StubBridge(reply="hello there"))
        async with app.run_test(size=(140, 60)) as pilot:
            await _settle(pilot)
            if mode == "dos":
                app.run_keyline_action("dos-mode")
                await _settle(pilot)
            app._send("first")
            await _until(pilot, lambda: "hello there" in _transcript_text(app))
            assert "CURIE" in _transcript_text(app)

            app.show_pane("panel")
            await _settle(pilot)
            field = app.query_one("#name-input")
            field.value = "Jarvis"
            field.focus()
            await pilot.press("enter")
            await _settle(pilot)

            assert read_settings().name == "Jarvis"
            assert _raw_config()["ui"]["name"] == "Jarvis"
            assert app.speaker_name == "Jarvis"
            assert app.title == "Jarvis Agent"
            # The reply already on screen, and the copied chat.
            text = _transcript_text(app)
            assert "JARVIS" in text and "CURIE" not in text
            pane = app.query_one(BenchPane)
            assert "JARVIS: hello there" in pane.transcript_text()
            # The gutter widened for the longer label, every entry alike.
            widths = {
                widget._gutter.styles.width.value
                for _k, _t, widget in pane._entries
                if isinstance(widget, Entry) and widget._gutter.styles.width
            }
            assert widths == {float(naming.gutter_width("Jarvis"))}
            # The title plate.
            await _settle(pilot)
            assert "JARVIS AGENT" in _plate_text(app)

            # A reply written after the rename is signed with it too.
            app.show_pane("bench")
            app._send("second")
            await _until(pilot, lambda: _transcript_text(app).count("JARVIS") >= 2)

            app.show_pane("panel")
            await _settle(pilot)
            app.run_keyline_action("name-reset")
            await _settle(pilot)
            assert app.speaker_name == naming.DEFAULT_NAME
            assert _raw_config()["ui"]["name"] == ""
            assert "JARVIS" not in _transcript_text(app)
            assert app.title == "Curie Agent"

    _run(scenario())


# ── THINKING ─────────────────────────────────────────────────────────────


def test_the_four_levels_are_spelled_the_way_every_reader_parses_them():
    from curie_constants import parse_reasoning_effort

    assert [label for _level, label in REASONING_LEVELS] == ["OFF", "LOW", "HIGH", "XHIGH"]
    assert parse_reasoning_effort("none") == {"enabled": False}
    for level, _label in REASONING_LEVELS[1:]:
        assert parse_reasoning_effort(level) == {"enabled": True, "effort": level}


def test_the_level_shown_is_the_one_the_agent_resolves():
    cfg = {
        "model": {"default": "qwen3.6-35b-a3b"},
        "agent": {"reasoning_effort": "low", "reasoning_overrides": {"qwen3-6-35b-a3b": "none"}},
    }
    # The per-model override (spelled with dashes) wins, as it does for the agent.
    assert reasoning_level(cfg) == "none"
    assert reasoning_write_key(cfg, "qwen3.6-35b-a3b") == "qwen3-6-35b-a3b"
    assert reasoning_level(cfg, "other-model") == "low"
    assert reasoning_write_key(cfg, "other-model") == ""
    assert reasoning_level({}) == ""
    assert reasoning_level({"agent": {"reasoning_effort": False}}) == "none"


def test_the_override_lookup_agrees_with_the_resolver():
    from curie_constants import (
        matching_reasoning_override_key,
        parse_reasoning_effort,
        resolve_per_model_reasoning_effort,
    )

    overrides = {"anthropic/claude-opus-4.5": "high", "qwen3-6": "bogus", "qwen3.6": "low"}
    for model in ("claude-opus-4-5", "claude-opus-4.5", "qwen3.6", "unknown"):
        key = matching_reasoning_override_key(model, overrides)
        expected = resolve_per_model_reasoning_effort(model, overrides)
        assert (parse_reasoning_effort(overrides[key]) if key else None) == expected


def test_preserved_thinking_is_read_exactly_as_the_agent_reads_it():
    from agent.agent_init import _read_preserve_thinking_from_config

    cases = (("true", True), ("false", False), ("'yes'", False), ("1", False))
    for index, (stored, expected) in enumerate(cases):
        # Each file a different size, so no cache keyed on mtime and size
        # can hand back the previous one.
        _write_config(f"agent:\n  preserve_thinking: {stored}\n" + "#" * (index + 1) + "\n")
        assert read_settings().preserve_thinking is expected
        assert _read_preserve_thinking_from_config() is expected


def test_the_note_says_how_the_switches_reach_this_route():
    on_template = " ".join(thinking_note("none", True, True))
    assert "enable_thinking: false" in on_template
    assert "preserve_thinking: true" in on_template
    elsewhere = " ".join(thinking_note("high", True, False))
    assert "changes nothing here" in elsewhere
    assert "agent.reasoning_overrides['m']" in " ".join(thinking_note("low", False, True, "m"))
    assert reasoning_readout("").startswith("not set")
    assert reasoning_readout("none").startswith("OFF")
    assert "set elsewhere" in reasoning_readout("medium")


def test_each_effort_button_writes_the_key_and_reaches_the_live_agent():
    _write_config("agent:\n  reasoning_effort: ''\n")

    async def scenario():
        bridge = _ThinkingBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 70)) as pilot:
            await _until(pilot, lambda: bridge._agent is not None)
            await _settle(pilot)
            app.show_pane("panel")
            await _settle(pilot)
            for level, _label in REASONING_LEVELS:
                button = app.query_one(f"#reasoning-{level}", PanelButton)
                button.scroll_visible(animate=False)
                await _settle(pilot)
                await pilot.click(f"#reasoning-{level}")
                await _settle(pilot)
                assert _raw_config()["agent"]["reasoning_effort"] == level
                assert button.chosen and button.has_class("-chosen")
                others = [
                    app.query_one(f"#reasoning-{other}", PanelButton)
                    for other, _l in REASONING_LEVELS if other != level
                ]
                assert not any(b.chosen for b in others)
                expected = {"enabled": False} if level == "none" else {"enabled": True, "effort": level}
                assert bridge._agent.reasoning_config == expected

    _run(scenario())


def test_a_model_with_its_own_override_is_set_there():
    _write_config(
        "model:\n  default: qwen3.6-35b-a3b\n"
        "agent:\n  reasoning_effort: low\n  reasoning_overrides:\n    qwen3.6-35b-a3b: high\n"
    )

    async def scenario():
        bridge = _ThinkingBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 70)) as pilot:
            await _until(pilot, lambda: bridge._agent is not None)
            await _settle(pilot)
            app.run_keyline_action("reasoning-none")
            await _settle(pilot)
            agent_cfg = _raw_config()["agent"]
            assert agent_cfg["reasoning_overrides"] == {"qwen3.6-35b-a3b": "none"}
            assert agent_cfg["reasoning_effort"] == "low"
            assert bridge._agent.reasoning_config == {"enabled": False}
            assert app._reasoning_level == "none"

    _run(scenario())


def test_preserve_switch_flips_the_setting_and_the_agent_both_ways():
    _write_config("agent:\n  preserve_thinking: false\n")

    async def scenario():
        bridge = _ThinkingBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 70)) as pilot:
            await _until(pilot, lambda: bridge._agent is not None)
            await _settle(pilot)
            app.show_pane("panel")
            await _settle(pilot)
            switch = app.query_one("#switch-preserve-thinking", ToggleSwitch)
            assert switch.is_on is False
            switch.scroll_visible(animate=False)
            await _settle(pilot)
            await pilot.click("#switch-preserve-thinking")
            await _settle(pilot)
            assert switch.is_on
            assert _raw_config()["agent"]["preserve_thinking"] is True
            assert bridge._agent.preserve_thinking is True
            await pilot.click("#switch-preserve-thinking")
            await _settle(pilot)
            assert not switch.is_on
            assert _raw_config()["agent"]["preserve_thinking"] is False
            assert bridge._agent.preserve_thinking is False

    _run(scenario())


def test_a_live_change_survives_the_agent_coming_back_from_a_fallback():
    bridge = AgentBridge()
    bridge._agent = SimpleNamespace(
        model="qwen3.6", reasoning_config=None, preserve_thinking=False,
        _primary_runtime={"model": "qwen3.6", "reasoning_config": {"enabled": True, "effort": "low"}},
    )
    bridge.apply_thinking({"agent": {"reasoning_effort": "none"}}, True)
    assert bridge._agent.reasoning_config == {"enabled": False}
    assert bridge._agent._primary_runtime["reasoning_config"] == {"enabled": False}
    assert bridge._agent.preserve_thinking is True


# ── Another window ───────────────────────────────────────────────────────


def test_name_and_thinking_chosen_elsewhere_reach_this_console():
    _write_config("agent:\n  preserve_thinking: false\n")

    async def scenario():
        bridge = _ThinkingBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: bridge._agent is not None)
            await _settle(pilot)
            app._sync.prime()
            write_setting(KEY_NAME, "Jarvis")
            write_setting(KEY_PRESERVE_THINKING, True)
            write_setting(KEY_REASONING_EFFORT, "xhigh")
            app._poll_shared_stores()
            await _settle(pilot)
            assert app.speaker_name == "Jarvis"
            assert app._preserve_thinking is True
            assert app._reasoning_level == "xhigh"
            assert bridge._agent.preserve_thinking is True
            assert bridge._agent.reasoning_config == {"enabled": True, "effort": "xhigh"}
            notice = str(app.query_one("#notice").render())
            assert "another Jarvis window" in notice

    _run(scenario())


# ── MODEL: the list ──────────────────────────────────────────────────────


CATALOG_CONFIG = {
    "model": {
        "provider": "custom",
        "base_url": "http://127.0.0.1:9001/v1",
        "default": "qwen3.6-35b-a3b",
        "aliases": {"quick": "openrouter/fast-model", "localqwen": {"model": "qwen3:4b", "provider": "custom"}},
    },
    "providers": {
        "boxb": {"api": "http://127.0.0.1:9002/v1", "default_model": "gemma-4-31b-it",
                 "models": {"gemma-4-31b-it": {}, "qwen3-30b-a3b": {}}},
        "off": {"api": "http://127.0.0.1:9003/v1", "default_model": "hidden", "enabled": False},
    },
    "custom_providers": [{"name": "legacy", "base_url": "http://127.0.0.1:9004/v1", "model": "old-model"}],
    "model_aliases": {"theta": {"model": "theta-1", "provider": "custom", "base_url": "https://theta.example/v1"}},
    "fallback_providers": [{"provider": "openrouter", "model": "backup-model"}],
    "ui": {"recent_models": [
        {"provider": "custom", "model": "qwen3.6-35b-a3b", "base_url": "http://127.0.0.1:9001/v1"},
        {"provider": "custom", "model": "was-here", "base_url": "http://127.0.0.1:9009/v1"},
        {"bogus": True},
    ]},
}


def test_the_list_is_every_configured_model_once_in_force_first():
    rows = configured_models(CATALOG_CONFIG)
    listed = [(r.source, r.provider, r.model) for r in rows]
    assert listed[0] == ("current", "custom", "qwen3.6-35b-a3b")
    assert ("provider", "boxb", "gemma-4-31b-it") in listed
    assert ("provider", "boxb", "qwen3-30b-a3b") in listed
    assert ("provider", "legacy", "old-model") in listed
    assert ("alias", "custom", "theta-1") in listed
    assert ("alias", "openrouter", "fast-model") in listed
    assert ("alias", "custom", "qwen3:4b") in listed
    assert ("fallback", "openrouter", "backup-model") in listed
    assert ("recent", "custom", "was-here") in listed
    # A disabled provider is not offered; the in-force model is not repeated
    # by the recent list.
    assert not any(model == "hidden" for _s, _p, model in listed)
    assert sum(1 for _s, _p, model in listed if model == "qwen3.6-35b-a3b") == 1


def test_the_row_in_force_is_found_by_the_name_config_gives_the_provider():
    rows = configured_models(CATALOG_CONFIG)
    index = in_force(rows, "custom", "qwen3-30b-a3b", "http://127.0.0.1:9002/v1", "boxb")
    assert rows[index].provider == "boxb" and rows[index].model == "qwen3-30b-a3b"
    assert in_force(rows, "custom", "nothing-like-it", "", "") == -1


def test_recent_picks_are_kept_newest_first_without_repeats():
    picked = []
    for index in range(RECENT_LIMIT + 3):
        picked = remember(picked, ModelChoice("custom", f"m{index}", "http://h/v1"))
    assert len(picked) == RECENT_LIMIT
    assert picked[0]["model"] == f"m{RECENT_LIMIT + 2}"
    picked = remember(picked, ModelChoice("custom", "m5", "http://h/v1"))
    assert picked[0]["model"] == "m5"
    assert [p["model"] for p in picked].count("m5") == 1
    assert read_recent([{"provider": "x"}, "junk", {"provider": "p", "model": "m"}]) == (
        {"provider": "p", "model": "m"},
    )
    assert all("api_key" not in entry for entry in picked)


def test_each_kind_of_row_is_reached_the_way_its_source_says():
    rows = {(r.source, r.model): r for r in configured_models(CATALOG_CONFIG)}
    current = switch_request(rows[("current", "qwen3.6-35b-a3b")])
    assert (current.requested, current.base_url, current.persist_base_url) == (
        "custom", "", "http://127.0.0.1:9001/v1")
    named = switch_request(rows[("provider", "gemma-4-31b-it")])
    assert (named.requested, named.base_url, named.persist_base_url) == ("boxb", "", "")
    recent = switch_request(rows[("recent", "was-here")])
    assert (recent.requested, recent.base_url) == ("custom", "http://127.0.0.1:9009/v1")
    alias = switch_request(rows[("alias", "theta-1")])
    assert alias.alias == "theta" and not alias.requested


# ── MODEL: end to end ────────────────────────────────────────────────────


def _server(name: str, models: tuple):
    seen: list = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def _json(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            self._json({"data": [{"id": m} for m in models]})

        def do_POST(self):  # noqa: N802
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            seen.append(request)
            prompt = max(50, len(json.dumps(request)) // 3)
            usage = {"prompt_tokens": prompt, "completion_tokens": 5, "total_tokens": prompt + 5}
            answer = f"answer from {name}"
            if request.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in (
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": answer}}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
                ):
                    chunk.update({"id": "c", "object": "chat.completion.chunk", "model": request.get("model")})
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self._json({"id": "c", "object": "chat.completion", "model": request.get("model"),
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": answer}}],
                        "usage": usage})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


@pytest.fixture
def two_servers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, seen_a = _server("A", ("qwen3.6-35b-a3b",))
    b, seen_b = _server("B", ("gemma-4-31b-it",))
    port_a, port_b = a.server_address[1], b.server_address[1]
    _write_config(
        "# kept: a comment the model writer must not lose\n"
        "model:\n"
        "  provider: custom\n"
        f"  base_url: http://127.0.0.1:{port_a}/v1\n"
        "  default: qwen3.6-35b-a3b\n"
        "  context_length: 131072\n"
        "providers:\n"
        "  boxb:\n"
        f"    api: http://127.0.0.1:{port_b}/v1\n"
        "    default_model: gemma-4-31b-it\n"
        "    context_length: 131072\n"
    )
    yield SimpleNamespace(port_a=port_a, port_b=port_b, seen_a=seen_a, seen_b=seen_b)
    a.shutdown()
    b.shutdown()


def _main(seen):
    return [r for r in seen if r.get("tools")]


def test_selecting_a_model_moves_the_conversation_onto_it_and_back(two_servers):
    async def scenario():
        app = BenchConsole(bridge=AgentBridge())
        async with app.run_test(size=(150, 70)) as pilot:
            await _until(pilot, lambda: app.bridge._agent is not None, timeout=120)
            await _settle(pilot)
            app._send("first on A")
            await _until(pilot, lambda: "answer from A" in _transcript_text(app), timeout=120)
            await _until(pilot, lambda: not app.bridge.busy)
            before_a = len(_main(two_servers.seen_a))

            app.show_pane("panel")
            await _settle(pilot)
            rows = app._model_rows
            target = next(i for i, r in enumerate(rows) if r.provider == "boxb")
            app._model_row_chosen(target)
            await _until(pilot, lambda: not app._model_switching, timeout=120)
            await _settle(pilot)

            agent = app.bridge._agent
            assert agent.model == "gemma-4-31b-it"
            assert agent.base_url == f"http://127.0.0.1:{two_servers.port_b}/v1"
            assert agent.requested_provider == "boxb"
            config = _raw_config()
            assert config["model"]["default"] == "gemma-4-31b-it"
            assert config["model"]["provider"] == "boxb"
            assert config["model"].get("base_url") in (None, "")
            # The model left is a click away: remembered with its URL.
            recent = config["ui"]["recent_models"]
            assert {"provider": "custom", "model": "qwen3.6-35b-a3b",
                    "base_url": f"http://127.0.0.1:{two_servers.port_a}/v1"} in recent
            with open(_config_path()) as fh:
                assert "# kept: a comment" in fh.read()

            # The next turn goes to B, carrying the conversation so far.
            app.show_pane("bench")
            app._send("second, now on B")
            await _until(pilot, lambda: "answer from B" in _transcript_text(app), timeout=120)
            await _until(pilot, lambda: not app.bridge.busy)
            on_b = _main(two_servers.seen_b)[-1]
            assert on_b["model"] == "gemma-4-31b-it"
            contents = [m.get("content") for m in on_b["messages"]]
            assert "first on A" in json.dumps(contents) and "answer from A" in json.dumps(contents)
            assert len(_main(two_servers.seen_a)) == before_a

            # And back, through the remembered row.
            app.show_pane("panel")
            await _settle(pilot)
            back = next(
                i for i, r in enumerate(app._model_rows)
                if r.model == "qwen3.6-35b-a3b"
            )
            app._model_row_chosen(back)
            await _until(pilot, lambda: not app._model_switching, timeout=120)
            assert app.bridge._agent.base_url == f"http://127.0.0.1:{two_servers.port_a}/v1"
            assert _raw_config()["model"]["base_url"] == f"http://127.0.0.1:{two_servers.port_a}/v1"
            app.show_pane("bench")
            app._send("third, back on A")
            await _until(pilot, lambda: _transcript_text(app).count("answer from A") >= 2, timeout=120)
            assert len(_main(two_servers.seen_a)) > before_a

    _run(scenario())


def test_a_model_change_waits_for_the_running_turn():
    async def scenario():
        bridge = _ThinkingBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: bridge._agent is not None)
            await _settle(pilot)
            bridge._worker = threading.Thread(target=time.sleep, args=(1.0,), daemon=True)
            bridge._worker.start()
            app._model_rows = [ModelChoice("boxb", "gemma-4-31b-it", source="provider")]
            app._model_row_chosen(0)
            await _settle(pilot)
            assert app._model_switching == ""
            assert "A turn is running" in str(app.query_one("#notice").render())
            bridge._worker.join()

    _run(scenario())


def test_a_model_chosen_in_another_window_is_followed_not_rewritten(two_servers):
    async def scenario():
        app = BenchConsole(bridge=AgentBridge())
        async with app.run_test(size=(150, 70)) as pilot:
            await _until(pilot, lambda: app.bridge._agent is not None, timeout=120)
            await _settle(pilot)
            app._sync.prime()
            write_setting("model.default", "gemma-4-31b-it")
            write_setting("model.provider", "boxb")
            write_setting("model.base_url", None)
            app._poll_shared_stores()
            await _until(pilot, lambda: app.bridge.model == "gemma-4-31b-it", timeout=120)
            await _until(pilot, lambda: not app._model_switching, timeout=60)
            assert app.bridge._agent.base_url == f"http://127.0.0.1:{two_servers.port_b}/v1"
            # Followed, not written back: nothing added to this console's picks.
            assert not (_raw_config().get("ui") or {}).get("recent_models")

    _run(scenario())



class _SlowSwitchBridge(_ThinkingBridge):
    """A bridge whose model swap waits until the test lets it finish."""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()

    def switch_model(self, choice):
        from curie_cli.bench_ui.agent_bridge import ModelSwitch

        self._switching = True
        try:
            self.release.wait(10)
            self._agent.model = choice.model
            return ModelSwitch(True, model=choice.model, provider=choice.provider)
        finally:
            self._switching = False


def test_nothing_uses_the_agent_while_a_swap_is_moving_it():
    _write_config("model:\n  provider: custom\n  default: qwen3.6-35b-a3b\n")

    async def scenario():
        bridge = _SlowSwitchBridge()
        app = BenchConsole(bridge=bridge)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: bridge._agent is not None)
            await _settle(pilot)
            app._model_rows = [ModelChoice("boxb", "gemma-4-31b-it", source="provider")]
            app._model_row_chosen(0)
            await _settle(pilot)
            assert app._model_switching

            composer = app.query_one("#composer")
            composer.text = "a question typed mid-swap"
            app._submit_turn()
            await _settle(pilot)
            assert bridge.submitted == []
            assert composer.text == "a question typed mid-swap"
            assert "Changing the model" in str(app.query_one("#notice").render())

            bridge.release.set()
            await _until(pilot, lambda: not app._model_switching)
            app._submit_turn()
            await _until(pilot, lambda: bridge.submitted == ["a question typed mid-swap"])
            assert _raw_config()["model"]["default"] == "gemma-4-31b-it"

    _run(scenario())


def test_the_bridge_refuses_a_turn_during_a_swap():
    bridge = AgentBridge()
    bridge._switching = True
    assert bridge.submit("hello") is False
