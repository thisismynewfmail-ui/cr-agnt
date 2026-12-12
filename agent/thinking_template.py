"""Chat-template thinking switches for self-hosted models.

An open-weights thinking model served by vLLM, SGLang or llama.cpp does not
take its thinking controls as request fields. They are variables of the
model's own chat template, passed in the request body under
``chat_template_kwargs``:

* ``enable_thinking`` — whether the model thinks at all. Qwen3 and its
  successors, GLM-4.5 and later, and Gemma 4 read it. A top-level
  ``reasoning_effort: "none"`` (which the custom provider profile already
  sends for "thinking off") is not something their templates read, so
  without this the model kept thinking however the effort was set.
* ``preserve_thinking`` — Qwen3.6's switch for keeping the thinking of
  earlier turns in the prompt instead of dropping everything before the
  latest user message. It only has something to keep when that thinking is
  sent back on the assistant messages as ``reasoning_content``, which is the
  other half of :func:`replays_reasoning`'s job (see
  ``message_sanitization.apply_reasoning_content_policy``).

Both go only where they are understood. ``chat_template_kwargs`` is an
unknown field to a hosted API, and strict ones (Mistral, Groq, Cerebras)
reject an unknown field with HTTP 400/422 — as does a local proxy such as
LiteLLM forwarding to one. So a route qualifies only when it is a custom
OpenAI-compatible endpoint (the ``custom`` provider profile) speaking chat
completions, and either

* the provider's own ``extra_body`` already carries ``chat_template_kwargs``
  — the user has told us the server takes them — or
* the endpoint is on this machine or the local network
  (:func:`agent.model_metadata.is_local_endpoint`) *and* the model is from a
  family whose templates read these switches (:data:`TEMPLATE_FAMILIES`).

Everything here is a pure function of its arguments, so the agent, the
compaction estimator and the bench console's PANEL all reach the same answer
from the same facts.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

#: Model-name fragments of the families whose chat templates read
#: ``enable_thinking`` (and, from Qwen3.6, ``preserve_thinking``). Matched
#: against the lowercased model id, so ``Qwen/Qwen3.6-35B-A3B``,
#: ``qwen3.6-35b-a3b`` and ``qwen3-30b-a3b-q4_k_m.gguf`` all qualify. A
#: template that does not use a variable ignores it, so a near miss inside a
#: family costs nothing; a model outside these is opted in by putting
#: ``chat_template_kwargs`` in its provider's ``extra_body``.
TEMPLATE_FAMILIES: tuple[str, ...] = (
    "qwen3",
    "qwen-3",
    "qwq",
    "glm",
    "gemma-4",
    "gemma4",
)

#: The template variables this module owns. Anything else in a configured
#: ``chat_template_kwargs`` is the user's and is passed through untouched.
ENABLE_THINKING = "enable_thinking"
PRESERVE_THINKING = "preserve_thinking"


def model_reads_thinking_switches(model: Any) -> bool:
    """Whether ``model`` is from a family whose template reads the switches."""
    name = str(model or "").strip().lower().replace("_", "-").replace(" ", "-")
    return bool(name) and any(fragment in name for fragment in TEMPLATE_FAMILIES)


def configured_template_kwargs(request_overrides: Any) -> Optional[dict]:
    """The ``chat_template_kwargs`` the provider's ``extra_body`` sets, if any.

    ``None`` when the provider sets none — distinct from ``{}``, which is a
    user saying "this server takes template kwargs" without setting one.
    """
    if not isinstance(request_overrides, Mapping):
        return None
    extra = request_overrides.get("extra_body")
    if not isinstance(extra, Mapping):
        return None
    kwargs = extra.get("chat_template_kwargs")
    return dict(kwargs) if isinstance(kwargs, Mapping) else None


def _is_custom_profile(provider: Any) -> bool:
    name = str(provider or "").strip().lower()
    if not name:
        return False
    if name == "custom" or name.startswith("custom:"):
        return True
    try:
        from providers import get_provider_profile

        profile = get_provider_profile(name)
    except Exception:
        return False
    return getattr(profile, "name", "") == "custom"


def chat_template_route(
    *,
    provider: Any,
    model: Any,
    base_url: Any,
    api_mode: Any = "",
    request_overrides: Any = None,
) -> bool:
    """Whether this route takes chat-template thinking switches.

    See the module docstring for the rule and why it is this narrow.
    """
    mode = str(api_mode or "").strip().lower()
    if mode and mode != "chat_completions":
        return False
    if not _is_custom_profile(provider):
        return False
    if configured_template_kwargs(request_overrides) is not None:
        return True
    try:
        from agent.model_metadata import is_local_endpoint

        local = is_local_endpoint(str(base_url or ""))
    except Exception:
        local = False
    return local and model_reads_thinking_switches(model)


def thinking_switches(reasoning_config: Any, preserve_thinking: bool) -> dict:
    """The template variables a request carries, from the settings in force.

    ``enable_thinking`` follows ``agent.reasoning_effort`` only when it says
    something: ``none`` (or disabled) turns thinking off, any level turns it
    on, and an unset effort sends nothing so the server's own default — or
    the provider's configured ``chat_template_kwargs`` — stands.
    ``preserve_thinking`` is sent only while it is on: off is the template's
    own default, and a request that does not need the field does not carry
    it.
    """
    out: dict = {}
    if isinstance(reasoning_config, Mapping):
        effort = str(reasoning_config.get("effort") or "").strip().lower()
        if reasoning_config.get("enabled") is False or effort == "none":
            out[ENABLE_THINKING] = False
        elif effort:
            out[ENABLE_THINKING] = True
    if preserve_thinking:
        out[PRESERVE_THINKING] = True
    return out


# ── The agent's view ─────────────────────────────────────────────────────
#
# Read off the agent with getattr, so a test double or a half-built agent
# answers "no" rather than raising, the way every other per-route predicate
# on the agent does.


def agent_template_route(agent: Any) -> bool:
    """:func:`chat_template_route` for the agent's active route, cached.

    Cached on the agent and keyed by everything the answer depends on, so a
    model switch, a fallback activation or a change of the provider's
    ``extra_body`` is a different key rather than a stale answer. It is asked
    once per message when a request is built, and the URL parse behind it is
    not worth repeating a thousand times for one request.
    """
    overrides = getattr(agent, "request_overrides", None)
    key = (
        getattr(agent, "provider", None),
        getattr(agent, "model", None),
        getattr(agent, "base_url", None),
        getattr(agent, "api_mode", None),
        configured_template_kwargs(overrides) is not None,
    )
    cached = getattr(agent, "_thinking_template_route_cache", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
        return bool(cached[1])
    result = chat_template_route(
        provider=key[0],
        model=key[1],
        base_url=key[2],
        api_mode=key[3],
        request_overrides=overrides,
    )
    try:
        agent._thinking_template_route_cache = (key, result)
    except Exception:
        pass
    return result


def agent_replays_reasoning(agent: Any) -> bool:
    """Whether the agent sends past thinking back on this route.

    ``agent.preserve_thinking`` on, and a route whose template can keep it.
    On any other route the setting does nothing at all — the messages go out
    exactly as they did before it existed.
    """
    if getattr(agent, "preserve_thinking", False) is not True:
        return False
    return agent_template_route(agent)


def agent_thinking_switches(agent: Any, reasoning_config: Any) -> dict:
    """The template variables the agent's next request carries, or ``{}``.

    ``reasoning_config`` is the one the request is being built with — the
    agent's own, or the one-shot "thinking off" a truncated reply asks for —
    so the template and the request's ``reasoning_effort`` always agree.
    """
    if not agent_template_route(agent):
        return {}
    return thinking_switches(
        reasoning_config, getattr(agent, "preserve_thinking", False) is True
    )


def apply_thinking_switches(api_kwargs: dict, switches: Mapping) -> dict:
    """Merge ``switches`` into the request's ``extra_body.chat_template_kwargs``.

    A merge, key by key, never a replacement: a configured
    ``chat_template_kwargs`` keeps every variable this module does not own,
    and the one it does own takes the value the settings in force give it —
    the PANEL's reasoning switch has to win over a stale ``enable_thinking``
    written into the provider block, or the switch would do nothing. The
    request's other ``extra_body`` fields are untouched. Mutates and returns
    ``api_kwargs``; a no-op when there is nothing to send.
    """
    if not switches or not isinstance(api_kwargs, dict):
        return api_kwargs
    extra = api_kwargs.get("extra_body")
    extra = dict(extra) if isinstance(extra, Mapping) else {}
    current = extra.get("chat_template_kwargs")
    merged = dict(current) if isinstance(current, Mapping) else {}
    merged.update(switches)
    extra["chat_template_kwargs"] = merged
    api_kwargs["extra_body"] = extra
    return api_kwargs


__all__ = [
    "ENABLE_THINKING",
    "PRESERVE_THINKING",
    "TEMPLATE_FAMILIES",
    "agent_replays_reasoning",
    "agent_template_route",
    "agent_thinking_switches",
    "apply_thinking_switches",
    "chat_template_route",
    "configured_template_kwargs",
    "model_reads_thinking_switches",
    "thinking_switches",
]
