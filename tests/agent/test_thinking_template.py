"""Chat-template thinking switches for self-hosted thinking models.

``agent.reasoning_effort`` and ``agent.preserve_thinking`` reach a Qwen3 /
GLM / Gemma 4 model served by vLLM, SGLang or llama.cpp as variables of its
chat template (``chat_template_kwargs``), and preserved thinking sends each
turn's thinking back as ``reasoning_content`` so the template has something
to keep. Everywhere else the request is exactly what it was.

The contracts here: which routes take the switches, what the switches are
for each setting, that replay sends real thinking and never a pad, that the
compaction estimators charge replayed thinking — and, end to end against a
recording server, what a real agent actually puts on the wire.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.message_sanitization import (
    apply_reasoning_content_policy,
    reapply_reasoning_echo,
    stale_thinking_reaches_wire,
)
from agent.thinking_template import (
    agent_replays_reasoning,
    agent_template_route,
    agent_thinking_switches,
    apply_thinking_switches,
    chat_template_route,
    configured_template_kwargs,
    model_reads_thinking_switches,
    thinking_switches,
)
from agent.turn_context import agent_replays_stale_thinking

LOCAL = "http://127.0.0.1:8080/v1"
CONFIGURED = {"extra_body": {"chat_template_kwargs": {}}}


# ── Which routes take them ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "provider,model,base_url,api_mode,overrides,expected",
    [
        # A self-hosted thinking model: the case the switches exist for.
        ("custom", "qwen3.6-35b-a3b", LOCAL, "chat_completions", None, True),
        ("custom", "Qwen/Qwen3.6-27B-FP8", "http://192.168.1.50:8000/v1", "", None, True),
        ("custom", "glm-4.6", "http://gpu-box:8000/v1", "", None, True),
        ("custom", "gemma-4-31b-it", "http://host.docker.internal:1234/v1", "", None, True),
        ("local", "qwen3-30b-a3b", LOCAL, "", None, True),
        ("custom:box", "qwq-32b", LOCAL, "", None, True),
        # A local proxy fronting a hosted model (LiteLLM → OpenAI) would pass
        # an unknown field on to an API that rejects it.
        ("custom", "gpt-4o", "http://localhost:4000/v1", "", None, False),
        # A hosted API reached as a custom endpoint: strict ones 422.
        ("custom", "qwen3.6-35b-a3b", "https://api.mistral.ai/v1", "", None, False),
        # Not a custom endpoint at all.
        ("openrouter", "qwen/qwen3.6-35b-a3b", "https://openrouter.ai/api/v1", "", None, False),
        ("lmstudio", "qwen3.6-35b-a3b", "http://127.0.0.1:1234/v1", "", None, False),
        # Not chat completions.
        ("custom", "qwen3.6-35b-a3b", LOCAL, "codex_responses", None, False),
        # Opted in by the provider's own extra_body, whatever the model/host.
        ("custom", "my-finetune", "https://vllm.example.com/v1", "", CONFIGURED, True),
    ],
)
def test_only_a_self_hosted_template_route_takes_the_switches(
    provider, model, base_url, api_mode, overrides, expected
):
    assert chat_template_route(
        provider=provider,
        model=model,
        base_url=base_url,
        api_mode=api_mode,
        request_overrides=overrides,
    ) is expected


def test_the_family_test_reads_the_model_id_however_it_is_spelled():
    for model in ("qwen3.6-35b-a3b", "Qwen/Qwen3-30B-A3B", "qwen3_30b_a3b-q4_k_m.gguf",
                  "QwQ-32B", "GLM-4.5-Air", "gemma-4-31b-it", "Gemma4-12B"):
        assert model_reads_thinking_switches(model), model
    for model in ("", None, "gpt-4o", "llama-3.3-70b", "qwen2.5-coder-32b", "mistral-small"):
        assert not model_reads_thinking_switches(model), model


def test_a_configured_empty_chat_template_kwargs_still_counts_as_opting_in():
    assert configured_template_kwargs(CONFIGURED) == {}
    assert configured_template_kwargs({"extra_body": {"top_k": 20}}) is None
    assert configured_template_kwargs(None) is None


# ── What they are ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "reasoning,preserve,expected",
    [
        ({"enabled": False}, False, {"enable_thinking": False}),
        ({"enabled": True, "effort": "none"}, False, {"enable_thinking": False}),
        ({"enabled": True, "effort": "low"}, False, {"enable_thinking": True}),
        ({"enabled": True, "effort": "high"}, False, {"enable_thinking": True}),
        ({"enabled": True, "effort": "xhigh"}, True,
         {"enable_thinking": True, "preserve_thinking": True}),
        # Unset effort says nothing: the server's (or the provider's) default
        # stands.
        (None, False, {}),
        ({}, False, {}),
        (None, True, {"preserve_thinking": True}),
    ],
)
def test_the_switches_follow_the_settings(reasoning, preserve, expected):
    assert thinking_switches(reasoning, preserve) == expected


def test_merging_keeps_the_rest_of_the_body_and_the_panel_wins_its_own_keys():
    kwargs = {
        "model": "m",
        "extra_body": {
            "top_k": 20,
            "chat_template_kwargs": {"enable_thinking": True, "custom_flag": 1},
        },
    }
    apply_thinking_switches(kwargs, {"enable_thinking": False, "preserve_thinking": True})
    assert kwargs["extra_body"]["top_k"] == 20
    assert kwargs["extra_body"]["chat_template_kwargs"] == {
        "enable_thinking": False,
        "custom_flag": 1,
        "preserve_thinking": True,
    }


def test_nothing_to_send_leaves_the_request_untouched():
    kwargs = {"model": "m"}
    assert apply_thinking_switches(kwargs, {}) == {"model": "m"}


# ── Replaying thinking ───────────────────────────────────────────────────


def _assistant(**fields):
    return {"role": "assistant", "content": "answer", **fields}


@pytest.mark.parametrize(
    "source,expected",
    [
        (_assistant(reasoning="worked it out", reasoning_content="worked it out"), "worked it out"),
        (_assistant(reasoning="only the internal key"), "only the internal key"),
        # A pad an echo-back provider wrote is not thinking.
        (_assistant(reasoning_content=" "), None),
        (_assistant(reasoning_content="", reasoning="from the stream"), "from the stream"),
        (_assistant(), None),
    ],
)
def test_preserved_thinking_replays_real_thinking_and_never_a_pad(source, expected):
    api_msg = dict(source)
    apply_reasoning_content_policy(source, api_msg, False, replay_reasoning=True)
    assert api_msg.get("reasoning_content") == expected


def test_without_replay_a_strict_route_still_gets_no_reasoning_field():
    source = _assistant(reasoning="secret", reasoning_content="secret")
    api_msg = dict(source)
    apply_reasoning_content_policy(source, api_msg, False)
    assert "reasoning_content" not in api_msg


def test_the_require_side_is_untouched_by_replay():
    source = _assistant(tool_calls=[{"id": "1"}])
    api_msg = dict(source)
    apply_reasoning_content_policy(source, api_msg, True, replay_reasoning=True)
    assert api_msg["reasoning_content"] == " "


def test_reconciling_before_a_request_keeps_replayed_thinking_and_drops_pads():
    messages = [
        {"role": "user", "content": "q"},
        _assistant(reasoning_content="kept"),
        _assistant(reasoning_content=" "),
    ]
    changed = reapply_reasoning_echo(messages, False, replay_reasoning=True)
    assert changed == 1
    assert messages[1]["reasoning_content"] == "kept"
    assert "reasoning_content" not in messages[2]
    # Without replay the strict side strips it, as it always has.
    reapply_reasoning_echo(messages, False)
    assert "reasoning_content" not in messages[1]


def test_replayed_thinking_is_charged_by_the_compaction_estimators():
    assert stale_thinking_reaches_wire(
        "chat_completions", "custom", "qwen3.6", LOCAL, replays_reasoning=True
    )
    assert not stale_thinking_reaches_wire("chat_completions", "custom", "qwen3.6", LOCAL)
    assert not stale_thinking_reaches_wire(
        "codex_responses", "custom", "qwen3.6", LOCAL, replays_reasoning=True
    )


# ── The agent's view ─────────────────────────────────────────────────────


def _agent(**fields):
    base = dict(provider="custom", model="qwen3.6-35b-a3b", base_url=LOCAL,
                api_mode="chat_completions", request_overrides={}, preserve_thinking=True)
    base.update(fields)
    return SimpleNamespace(**base)


def test_the_agent_replays_only_with_the_setting_on_and_a_route_that_takes_it():
    assert agent_replays_reasoning(_agent())
    assert not agent_replays_reasoning(_agent(preserve_thinking=False))
    assert not agent_replays_reasoning(_agent(base_url="https://api.mistral.ai/v1"))


def test_the_cached_route_follows_a_model_switch():
    agent = _agent()
    assert agent_template_route(agent)
    agent.model = "gpt-4o"
    assert not agent_template_route(agent)
    agent.request_overrides = CONFIGURED
    assert agent_template_route(agent)


def test_the_switches_go_only_where_the_route_takes_them():
    assert agent_thinking_switches(_agent(), {"enabled": False}) == {
        "enable_thinking": False,
        "preserve_thinking": True,
    }
    assert agent_thinking_switches(_agent(model="gpt-4o"), {"enabled": False}) == {}


def test_a_mock_agent_is_never_taken_for_one_that_replays():
    # MagicMock invents truthy attributes; the guards must not believe them.
    mock = MagicMock()
    assert agent_replays_reasoning(mock) is False
    assert agent_replays_stale_thinking(mock) is False


def test_the_reasoning_echo_opt_in_is_charged_too():
    agent = _agent(preserve_thinking=False)
    agent._reasoning_echo_opt_in = lambda: True
    assert agent_replays_stale_thinking(agent)


# ── End to end, against a recording server ───────────────────────────────


class _ThinkingServer(BaseHTTPRequestHandler):
    """An OpenAI-compatible server whose model thinks before it answers."""

    log: list = []

    def log_message(self, *_args):
        pass

    def _json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._json({"data": [{"id": "qwen3.6-35b-a3b"}, {"id": "local-model"}]})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        _ThinkingServer.log.append(request)
        count = len(_ThinkingServer.log)
        thinking, answer = f"thought number {count}", f"answer number {count}"
        # A realistic prompt count: a server reporting far fewer tokens than
        # it was sent reads as one that truncated the request.
        usage = {
            "prompt_tokens": max(50, len(json.dumps(request)) // 3),
            "completion_tokens": 8,
        }
        usage["total_tokens"] = usage["prompt_tokens"] + 8
        if request.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in (
                {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": thinking}}]},
                {"choices": [{"index": 0, "delta": {"content": answer}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
            ):
                chunk.update({"id": "c", "object": "chat.completion.chunk", "model": request.get("model")})
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self._json({
            "id": "c", "object": "chat.completion", "model": request.get("model"),
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": answer, "reasoning_content": thinking}}],
            "usage": usage,
        })


@pytest.fixture
def thinking_server(tmp_path, monkeypatch):
    _ThinkingServer.log = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ThinkingServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.chdir(tmp_path)
    yield server.server_address[1]
    server.shutdown()


def _two_turns(port, model, agent_cfg):
    """Configure the agent block, run two turns, return the main requests."""
    lines = ["agent:"] + [f"  {key}: {value}" for key, value in agent_cfg.items()]
    with open(os.path.join(os.environ["CURIE_HOME"], "config.yaml"), "w") as fh:
        fh.write(
            "model:\n"
            f"  default: {model}\n"
            "  provider: custom\n"
            f"  base_url: http://127.0.0.1:{port}/v1\n"
            "  context_length: 131072\n"
            + ("\n".join(lines) + "\n" if agent_cfg else "")
        )
    from curie_constants import resolve_reasoning_config
    from curie_cli.config import load_config
    from run_agent import AIAgent

    config = load_config()
    agent = AIAgent(
        api_key="local", base_url=f"http://127.0.0.1:{port}/v1",
        provider="custom", model=model, platform="cli",
        enabled_toolsets=["todo"], quiet_mode=True,
        skip_context_files=True, skip_memory=True, save_trajectories=False,
        reasoning_config=resolve_reasoning_config(config, model),
    )
    agent.suppress_status_output = True
    first = agent.run_conversation("first question", conversation_history=[])
    agent.run_conversation("second question", conversation_history=first["messages"])
    return [r for r in _ThinkingServer.log if r.get("tools")]


def test_preserved_thinking_and_thinking_off_reach_a_local_qwen(thinking_server):
    requests = _two_turns(
        thinking_server, "qwen3.6-35b-a3b",
        {"preserve_thinking": "true", "reasoning_effort": "none"},
    )
    assert len(requests) >= 2
    last = requests[-1]
    assert last["chat_template_kwargs"] == {"enable_thinking": False, "preserve_thinking": True}
    assert last.get("reasoning_effort") == "none"
    replayed = [m.get("reasoning_content") for m in last["messages"] if m["role"] == "assistant"]
    assert replayed and replayed[0].startswith("thought number"), replayed


def test_a_level_turns_the_template_thinking_on(thinking_server):
    requests = _two_turns(thinking_server, "qwen3.6-35b-a3b", {"reasoning_effort": "high"})
    last = requests[-1]
    assert last["chat_template_kwargs"] == {"enable_thinking": True}
    assert last.get("reasoning_effort") == "high"
    # Preserved thinking is off: nothing earlier is sent back.
    assert all("reasoning_content" not in m for m in last["messages"])


def test_with_both_unset_the_request_is_what_it_always_was(thinking_server):
    requests = _two_turns(thinking_server, "qwen3.6-35b-a3b", {})
    last = requests[-1]
    assert "chat_template_kwargs" not in last
    assert all("reasoning_content" not in m for m in last["messages"])


def test_a_model_outside_the_families_is_left_alone(thinking_server):
    requests = _two_turns(
        thinking_server, "local-model",
        {"preserve_thinking": "true", "reasoning_effort": "none"},
    )
    last = requests[-1]
    assert "chat_template_kwargs" not in last
    assert all("reasoning_content" not in m for m in last["messages"])
