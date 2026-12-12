"""The PANEL's agent block: which model answers, how it thinks, its name.

Three settings that change the agent rather than the console's looks:

* **MODEL** — the models this install has set up
  (:mod:`curie_cli.bench_ui.model_catalog`). Selecting one moves the
  conversation on the bench onto it in place — the next turn is answered by
  the new model — and writes it down as ``/model --global`` does, so new
  conversations, the CLI, the TUI and the gateway start on it too.
* **THINKING** — ``agent.reasoning_effort`` (OFF / LOW / HIGH / XHIGH) and
  ``agent.preserve_thinking``. Both are Curie's own keys, read by every
  surface; here they also go straight onto the live agent, from its next
  request. How they reach a self-hosted thinking model is
  :mod:`agent.thinking_template`'s business.
* **NAME** — ``ui.name``, what the console calls the agent
  (:mod:`curie_cli.bench_ui.naming`). Display only.

A mixin beside the chatter's and Loop Detect's, for the same reason: one
feature with its own state, reporting through the console's notice line and
the PANEL pane. Every change another window (or ``curie config set``, or
``curie model``) writes is adopted here too — see :meth:`_agent_adopt`.

The sentences the PANEL shows are module functions, so what the block says
can be read and tested without a running console.
"""

from __future__ import annotations

import copy
from typing import Any, List, Optional, Tuple

from curie_cli.bench_ui import naming
from curie_cli.bench_ui.model_catalog import (
    SOURCE_LABELS,
    ModelChoice,
    configured_models,
    in_force,
    model_target,
    remember,
)
from curie_cli.bench_ui.settings import (
    KEY_NAME,
    KEY_PRESERVE_THINKING,
    KEY_REASONING_EFFORT,
    KEY_REASONING_OVERRIDES,
    REASONING_LEVELS,
    reasoning_level,
    reasoning_write_key,
    write_model_target,
)

#: Each level's button label, by the spelling config holds it in.
LEVEL_LABELS = dict(REASONING_LEVELS)


# ── What the block says ──────────────────────────────────────────────────


def level_words(level: str) -> str:
    """How the readout names a level: ``OFF``, ``HIGH``, ``MEDIUM``…"""
    if not level:
        return "NOT SET"
    return LEVEL_LABELS.get(level, level.upper())


def reasoning_readout(level: str, override_key: str = "") -> str:
    """The line beside the four buttons: what is in force, and where from."""
    if not level:
        text = "not set — the provider's own default"
    elif level == "none":
        text = "OFF — the model answers without thinking"
    else:
        text = f"{level_words(level)} — thinking on, at that effort"
        if level not in LEVEL_LABELS:
            text += " (set elsewhere; a button sets one of the four)"
    if override_key:
        text += f"  · this model's own entry, agent.reasoning_overrides[{override_key!r}]"
    return text


def thinking_note(
    level: str,
    preserve: bool,
    template_route: bool,
    override_key: str = "",
) -> List[str]:
    """The THINKING block's explanation, for the route the agent is on."""
    lines: List[str] = []
    if template_route:
        lines.append(
            "This model reads its thinking switches from its chat template: "
            "OFF sends enable_thinking: false (and reasoning_effort: none); a "
            "level sends enable_thinking: true and the level as "
            "reasoning_effort. Qwen's template has only on and off, so LOW, "
            "HIGH and XHIGH all turn its thinking on; servers and models that "
            "grade thinking use the level."
        )
    else:
        lines.append(
            "Sent as this provider's own reasoning setting; a level it does "
            "not offer is taken to the nearest one below it that it does."
        )
    if preserve and template_route:
        lines.append(
            "PRESERVE on — each turn's thinking goes back to the model with "
            "it (as reasoning_content) and the template is asked to keep it "
            "(preserve_thinking: true), so the model can build on its earlier "
            "reasoning. Thinking then counts toward the context, and is "
            "compacted with everything else."
        )
    elif preserve:
        lines.append(
            "PRESERVE is on, but this route does not take chat-template "
            "switches, so it changes nothing here. It applies to a custom "
            "endpoint on this machine or the local network serving Qwen3, "
            "GLM or Gemma 4, or to any custom provider whose extra_body "
            "carries chat_template_kwargs."
        )
    else:
        lines.append(
            "PRESERVE off — the template's default: only the current turn's "
            "thinking is in the model's context. Earlier thinking is still "
            "kept in the logbook and in the THINKING folds; the model just "
            "is not sent it."
        )
    where = (
        f"agent.reasoning_overrides[{override_key!r}]" if override_key
        else "agent.reasoning_effort"
    )
    lines.append(
        f"Saved to config.yaml as {where} and agent.preserve_thinking — the "
        "CLI, the TUI, the gateway and scheduled runs read the same keys. "
        "Both take effect from the next request, with no new conversation; "
        "switching PRESERVE changes what the earlier turns carry, so a local "
        "server re-reads the conversation once."
    )
    return lines


def model_readout(rows: List[ModelChoice], active: int, switching: str = "",
                  loaded: bool = True) -> str:
    """The line under the MODEL list."""
    if switching:
        return f"switching to {switching}…"
    if not loaded:
        return "the agent is still loading — pick a model once the BENCH lamp is lit"
    if not rows:
        return "no models configured — set one with `curie model`"
    if active < 0:
        return f"{len(rows)} configured · the agent is on a model not in this list"
    return f"{len(rows)} configured · in force: {rows[active].describe()}"


def model_note() -> List[str]:
    """The MODEL block's explanation."""
    return [
        "Select a model to move this conversation onto it: the next turn is "
        "answered by the new model, and new conversations start on it. "
        "Refused while a turn is running.",
        "Listed: the model in force, every model a named provider lists, "
        "aliases, the fallback chain, and models picked here before. Add "
        "more under providers: in config.yaml, or with `curie model`.",
        "Written to config.yaml as model.default and model.provider (and "
        "model.base_url for an endpoint that is only a URL) — what "
        "/model --global writes — so the CLI, the TUI and the gateway follow it.",
    ]


def name_note(name: str) -> List[str]:
    """The NAME block's explanation, with the name in force."""
    caps = naming.stencil(name)
    return [
        f"Replies are signed {caps}, the title plate reads "
        f"{naming.plate_title(name)}, and a copied chat calls it {caps}.",
        "Display only: the model is not told a new name, and the conversation "
        "it is having is not changed. Saved as ui.name; RESET puts back "
        f"{naming.DEFAULT_NAME}.",
    ]


def route_of(facts: dict) -> bool:
    """Whether the agent's live route takes chat-template thinking switches."""
    if not facts:
        return False
    try:
        from agent.thinking_template import chat_template_route

        return chat_template_route(
            provider=facts.get("provider"),
            model=facts.get("model"),
            base_url=facts.get("base_url"),
            api_mode=facts.get("api_mode"),
            request_overrides=facts.get("request_overrides"),
        )
    except Exception:
        return False


# ── The mixin ────────────────────────────────────────────────────────────


class AgentControlsMixin:
    """MODEL, THINKING and NAME, for :class:`~curie_cli.bench_ui.app.BenchConsole`."""

    def _agent_controls_init(self, settings) -> None:
        #: What the console calls the agent (normalised ``ui.name``).
        self.speaker_name: str = settings.name
        #: ``agent.preserve_thinking``, as the console last set or adopted it.
        self._preserve_thinking: bool = settings.preserve_thinking
        #: The reasoning level in force for the bench's model, as one word.
        self._reasoning_level: str = settings.reasoning
        #: The configured model ``(provider, model, base_url)`` as config last
        #: said it — compared config to config, so a model the console was
        #: started on by environment is never "corrected" to the file.
        self._model_target_seen: tuple = tuple(settings.model_target)
        #: The MODEL list as last drawn, so a row index means a model.
        self._model_rows: List[ModelChoice] = []
        #: The model a swap is on its way to, while its worker runs.
        self._model_switching = ""
        #: A model another window chose while a turn was running here,
        #: adopted once the turn is over.
        self._model_adopt_pending: Optional[tuple] = None
        #: ``ui.recent_models`` as last read, so another window's picks
        #: redraw the list once and an unrelated write does not.
        self._recent_seen: tuple = tuple(settings.recent_models)

    # ── Dispatch ─────────────────────────────────────────────────────────

    def _agent_action(self, action: str) -> bool:
        """Every control in the agent block, by its keyline action."""
        if action == "model-reload":
            self._sync_model_panel()
            self._notify_panel("Model list re-read from config.yaml.")
        elif action.startswith("reasoning-"):
            self._set_reasoning(action[len("reasoning-"):])
        elif action == "preserve-thinking":
            self._toggle_preserve_thinking()
        elif action == "name-set":
            self._set_name_from_field()
        elif action == "name-reset":
            self._set_name("")
        else:
            return False
        return True

    # ── MODEL ────────────────────────────────────────────────────────────

    def _model_change_blocks(self, what: str) -> bool:
        """Refuse what would use or rebuild the agent while a swap is moving it.

        A turn started mid-swap would run on an agent whose client is being
        replaced under it; a new or reopened conversation would be built from
        the config before the swap has written the new model into it. Both
        are a second's wait, so they are asked to wait, not queued. Returns
        whether ``what`` was refused.
        """
        if not self._model_switching:
            return False
        self._notify_panel(
            f"Changing the model to {self._model_switching} — {what} once it is done."
        )
        return True

    def _model_row_chosen(self, index: int) -> None:
        """A row of the MODEL list was selected: move the agent onto it."""
        rows = self._model_rows
        if not 0 <= index < len(rows):
            return
        choice = rows[index]
        if self._model_switching:
            self._notify_panel(
                f"Already switching to {self._model_switching} — one at a time."
            )
            return
        if self.bridge.busy:
            self._notify_panel(
                "A turn is running — choose the model again once it is done "
                "(Ctrl+C stops it)."
            )
            return
        facts = self.bridge.route()
        if facts and in_force([choice], facts.get("provider"), facts.get("model"),
                              facts.get("base_url"), facts.get("requested_provider")) == 0:
            self._notify_panel(f"{choice.describe()} is already the model in force.")
            return
        self._start_model_switch(choice, adopted=False)

    def _start_model_switch(self, choice: ModelChoice, adopted: bool) -> None:
        self._model_switching = choice.describe()
        self._sync_model_panel()
        self.run_worker(
            lambda: self._model_switch_worker(choice, adopted),
            thread=True,
            exclusive=False,
        )

    def _model_switch_worker(self, choice: ModelChoice, adopted: bool) -> None:
        outcome = self.bridge.switch_model(choice)
        try:
            self.call_from_thread(self._model_switched, choice, outcome, adopted)
        except Exception:
            # The console closed while the swap was under way.
            pass

    def _model_switched(self, choice: ModelChoice, outcome, adopted: bool) -> None:
        """The swap is over: write it down, redraw, and say what happened."""
        self._model_switching = ""
        if not outcome.ok:
            self._sync_model_panel()
            self._notify_panel(
                f"Model not changed — {outcome.reason}.", seconds=10.0
            )
            return
        problem = warning = ""
        if not adopted:
            recent = self._recent_after(self._model_target_seen, outcome)
            problem, warning = write_model_target(
                outcome.provider, outcome.model, outcome.base_url, recent=recent
            )
        # This console's own write, or another's it has now followed: either
        # way not news to announce on the next poll.
        self._mark_settings_seen()
        # Spelled exactly as the settings reader spells what was written, so
        # the next comparison with the file sees no change that is not one.
        self._model_target_seen = model_target(
            {"model": {"provider": outcome.provider, "default": outcome.model,
                       "base_url": outcome.base_url}}
        )
        self._after_model_change()
        said = (
            f"Model: {outcome.model} on {outcome.label or outcome.provider}"
            + (
                " — chosen in another window; this conversation carries on with it."
                if adopted
                else " — this conversation carries on with it, and new ones start on it."
            )
        )
        if warning or outcome.warning:
            said += f"  {(outcome.warning + ' ' + warning).strip()}"
        if problem:
            said += f"  (not saved: {problem})"
        self._notify_panel(said, seconds=10.0)

    def _recent_after(self, leaving: tuple, outcome) -> list:
        """``ui.recent_models`` once the model just left and the one just
        reached are remembered — the one left first among the older picks,
        so it is a click away to come back to."""
        try:
            from curie_cli.bench_ui.settings import read_settings

            recent = list(read_settings().recent_models)
        except Exception:
            recent = []
        provider, model, base_url = (tuple(leaving) + ("", "", ""))[:3]
        if provider and model:
            recent = remember(
                recent, ModelChoice(provider=provider, model=model, base_url=base_url)
            )
        return remember(
            recent,
            ModelChoice(
                provider=outcome.provider, model=outcome.model, base_url=outcome.base_url
            ),
        )

    def _mark_settings_seen(self) -> None:
        try:
            self._sync.mine("settings")
        except Exception:
            pass

    def _after_model_change(self) -> None:
        """Everything that reads the model: gauge, plate, instruments, panel."""
        facts = self.bridge.describe()
        ceiling = facts.get("context_length")
        try:
            from curie_cli.bench_ui.instruments import DialGauge

            gauge = self._maybe("#gauge-context", DialGauge)
            if ceiling and gauge is not None:
                usage = self.bridge.context_usage()
                gauge.set_reading(usage[0] if usage else 0, ceiling)
        except Exception:
            pass
        try:
            from curie_cli.bench_ui.panes import InstrumentsPane

            pane = self._maybe("#pane-instruments", InstrumentsPane)
            if pane is not None:
                pane.reload()
        except Exception:
            pass
        self._reasoning_level = self._resolved_level()
        self.call_after_refresh(self.paint_masthead)
        self._sync_model_panel()
        self._sync_thinking_panel()

    def _sync_model_panel(self) -> None:
        """Re-read the configured models and redraw the MODEL block."""
        from curie_cli.bench_ui.panes import PanelPane

        try:
            from curie_cli.bench_ui.settings import read_config

            rows = configured_models(read_config())
        except Exception:
            rows = []
        self._model_rows = rows
        facts = self.bridge.route()
        active = (
            in_force(rows, facts.get("provider"), facts.get("model"),
                     facts.get("base_url"), facts.get("requested_provider"))
            if facts else -1
        )
        pane = self._maybe("#pane-panel", PanelPane)
        if pane is None:
            return
        pane.refresh_models(
            [
                (row.model, row.provider, SOURCE_LABELS.get(row.source, row.source), row.where)
                for row in rows
            ],
            active,
            model_readout(rows, active, self._model_switching, loaded=bool(facts)),
            model_note(),
        )

    def _adopt_model_target(self, target: tuple) -> None:
        """Follow a model another window (or ``curie model``) wrote down."""
        provider, model, base_url = (tuple(target) + ("", "", ""))[:3]
        if not model:
            return
        facts = self.bridge.route()
        if not facts:
            # No agent yet: it will be built from the config that says this.
            return
        choice = ModelChoice(
            provider=provider or "auto", model=model, base_url=base_url, source="current"
        )
        if in_force([choice], facts.get("provider"), facts.get("model"),
                    facts.get("base_url"), facts.get("requested_provider")) == 0:
            return
        if self.bridge.busy or self._model_switching:
            self._model_adopt_pending = tuple(target)
            return
        self._model_adopt_pending = None
        self._start_model_switch(choice, adopted=True)

    def _adopt_pending_model(self) -> None:
        """A model chosen elsewhere mid-turn, adopted once the turn is over."""
        pending = self._model_adopt_pending
        if pending is None or self.bridge.busy or self._model_switching:
            return
        self._model_adopt_pending = None
        self._adopt_model_target(pending)

    # ── THINKING ─────────────────────────────────────────────────────────

    def _bench_model(self) -> str:
        model = self.bridge.model
        if model:
            return model
        return str((tuple(self._model_target_seen) + ("", ""))[1] or "")

    def _resolved_level(self, config: Any = None) -> str:
        if config is None:
            from curie_cli.bench_ui.settings import read_config

            config = read_config()
        return reasoning_level(config, self._bench_model())

    def _set_reasoning(self, level: str) -> None:
        """OFF / LOW / HIGH / XHIGH: write it, put it on the agent, say so."""
        if level not in LEVEL_LABELS:
            return
        if level == self._reasoning_level:
            self._notify_panel(f"Reasoning effort is already {level_words(level)}.")
            return
        from curie_cli.config import load_config

        try:
            config = load_config()
        except Exception:
            config = {}
        config = config if isinstance(config, dict) else {}
        model = self._bench_model()
        key = reasoning_write_key(config, model)
        # The change, made to a copy of the config the agents are resolved
        # from — so they get it even when the file could not be written.
        updated = copy.deepcopy(config)
        agent_cfg = updated.setdefault("agent", {})
        if not isinstance(agent_cfg, dict):
            agent_cfg = updated["agent"] = {}
        if key:
            overrides = dict(agent_cfg.get("reasoning_overrides") or {})
            overrides[key] = level
            agent_cfg["reasoning_overrides"] = overrides
            problem = self._save_setting(KEY_REASONING_OVERRIDES, overrides)
        else:
            agent_cfg["reasoning_effort"] = level
            problem = self._save_setting(KEY_REASONING_EFFORT, level)
        for bridge in self._bridges():
            bridge.apply_thinking(updated, self._preserve_thinking)
        self._reasoning_level = reasoning_level(updated, model)
        self._sync_thinking_panel()
        where = f" for {model}" if key else ""
        self._notify_panel(
            f"Reasoning effort {level_words(level)}{where} — "
            + (
                "the model answers without thinking"
                if level == "none"
                else "the model thinks before it answers"
            )
            + ", from the next request."
            + (f"  (not saved: {problem})" if problem else ""),
            seconds=8.0,
        )

    def _toggle_preserve_thinking(self) -> None:
        """PRESERVE: keep earlier turns' thinking in the model's context."""
        self._preserve_thinking = not self._preserve_thinking
        problem = self._save_setting(KEY_PRESERVE_THINKING, self._preserve_thinking)
        self._push_thinking()
        self._sync_thinking_panel()
        route = route_of(self.bridge.route())
        if self._preserve_thinking:
            said = (
                "Preserved thinking on — each turn's thinking goes back to the "
                "model with it, from the next request."
                if route
                else "Preserved thinking on — it takes effect on a self-hosted "
                "thinking model (Qwen3, GLM, Gemma 4); this route does not take it."
            )
        else:
            said = (
                "Preserved thinking off — only the current turn's thinking is "
                "in the model's context; earlier thinking stays in the logbook."
            )
        self._notify_panel(said + (f"  (not saved: {problem})" if problem else ""))

    def _push_thinking(self, config: Any = None) -> None:
        if config is None:
            from curie_cli.bench_ui.settings import read_config

            config = read_config()
        for bridge in self._bridges():
            bridge.apply_thinking(config, self._preserve_thinking)

    def _sync_thinking_panel(self) -> None:
        from curie_cli.bench_ui.panes import PanelPane

        pane = self._maybe("#pane-panel", PanelPane)
        if pane is None:
            return
        try:
            from curie_cli.bench_ui.settings import read_config

            key = reasoning_write_key(read_config(), self._bench_model())
        except Exception:
            key = ""
        level = self._reasoning_level
        pane.refresh_thinking(
            level,
            self._preserve_thinking,
            reasoning_readout(level, key),
            thinking_note(level, self._preserve_thinking, route_of(self.bridge.route()), key),
        )

    # ── NAME ─────────────────────────────────────────────────────────────

    def _set_name_from_field(self) -> None:
        from textual.widgets import Input

        field = self._maybe("#name-input", Input)
        typed = field.value if field is not None else ""
        if not typed.strip():
            self._notify_panel(
                f"Type a name into the field first — RESET puts back {naming.DEFAULT_NAME}."
            )
            return
        if field is not None:
            field.value = ""
        self._set_name(typed)

    def _set_name(self, typed: str) -> None:
        name = naming.normalise_name(typed)
        if name == self.speaker_name:
            self._notify_panel(f"The console already calls the agent {name}.")
            self._sync_name_panel()
            return
        stored = "" if naming.is_default(name) else name
        problem = self._save_setting(KEY_NAME, stored)
        self._apply_name(name)
        self._notify_panel(
            f"The console now calls the agent {name}."
            + (" (the shipped name)" if not stored else "")
            + (f"  (not saved: {problem})" if problem else "")
        )

    def _apply_name(self, name: str) -> None:
        """Re-letter everything that says the agent's name."""
        self.speaker_name = naming.normalise_name(name)
        try:
            self.title = naming.app_title(self.speaker_name)
        except Exception:
            pass
        pane = self._bench()
        if pane is not None:
            pane.set_name(self.speaker_name)
        from curie_cli.bench_ui.panes import PanelPane

        panel = self._maybe("#pane-panel", PanelPane)
        if panel is not None:
            panel.refresh_name_samples()
        window = self._task_window() if hasattr(self, "_task_window") else None
        if window is not None:
            try:
                window.repaint_messages()
            except Exception:
                pass
        self.call_after_refresh(self.paint_masthead)
        self._sync_name_panel()

    def _sync_name_panel(self) -> None:
        from curie_cli.bench_ui.panes import PanelPane

        pane = self._maybe("#pane-panel", PanelPane)
        if pane is not None:
            pane.refresh_name(self.speaker_name, name_note(self.speaker_name))

    def _sync_agent_panel(self) -> None:
        self._sync_model_panel()
        self._sync_thinking_panel()
        self._sync_name_panel()

    # ── Another window ───────────────────────────────────────────────────

    def _agent_adopt(self, settings) -> List[str]:
        """Adopt agent-block settings saved elsewhere. Returns what moved."""
        moved: List[str] = []
        if settings.name != self.speaker_name:
            self._apply_name(settings.name)
            moved.append(f"name {settings.name}")
        thinking_moved = False
        if settings.preserve_thinking != self._preserve_thinking:
            self._preserve_thinking = settings.preserve_thinking
            thinking_moved = True
            moved.append(
                "preserved thinking on" if settings.preserve_thinking
                else "preserved thinking off"
            )
        level = self._resolved_level()
        if level != self._reasoning_level:
            self._reasoning_level = level
            thinking_moved = True
            moved.append(f"reasoning effort {level_words(level)}")
        if thinking_moved:
            self._push_thinking()
            self._sync_thinking_panel()
        target = tuple(settings.model_target)
        if target != tuple(self._model_target_seen):
            self._model_target_seen = target
            if target[1]:
                moved.append(f"model {target[1]}")
            self._adopt_model_target(target)
        if tuple(settings.recent_models) != self._recent_seen:
            self._recent_seen = tuple(settings.recent_models)
            self._sync_model_panel()
        return moved


__all__ = [
    "AgentControlsMixin",
    "LEVEL_LABELS",
    "level_words",
    "model_note",
    "model_readout",
    "name_note",
    "reasoning_readout",
    "route_of",
    "thinking_note",
]
