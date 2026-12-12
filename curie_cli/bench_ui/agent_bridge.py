"""Runs agent turns off the UI thread and reports progress back.

The agent loop is synchronous and long-running: it blocks on network I/O,
executes tools, and can take minutes. Calling it from Textual's event loop
would freeze the console — no repaints, no mouse, no way to interrupt. So a
turn runs on a worker thread and communicates through a queue of events the
app drains on its own clock.

The bridge owns exactly one thing: the boundary. It does not interpret the
agent's output, style it, or decide what the console shows.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class TurnEvent:
    """One thing that happened during a turn.

    ``kind`` is one of:

    ``delta``     a chunk of assistant text arrived (``text``)
    ``reasoning`` a chunk of reasoning/thinking arrived (``text``)
    ``wait``      the agent is waiting on the provider (``text`` says why)
    ``tool_gen``  the model has begun writing a call (``text`` is the tool
                  name); it has not run yet and may still be abandoned
    ``tool``      a tool call started running (``text`` is the tool name)
    ``tool_done`` a tool call finished (``text`` is the tool name)
    ``record``    something was written to the record — a session title, a
                  memory flush, a compression (``text`` says what)
    ``compacting`` the conversation is being compacted so the turn can carry
                  on (``text`` is the agent's own progress line); the turn is
                  *not* over and no answer will arrive until it ends
    ``compacted`` compaction finished and the turn is resuming (``text`` is
                  the agent's completion line)
    ``status``    a transient status line (``text``)
    ``warn``      a degraded side path reported a problem (``text``)
    ``done``      the turn finished (``text`` is the final response)
    ``error``     the turn failed (``text`` is the message)

    The last three of the first group exist so the console can tell four
    waits apart that a single "busy" flag cannot: waiting on the provider,
    reasoning, running a tool, and writing. Those look identical from the
    outside and are the whole content of a long turn.
    """

    kind: str
    text: str = ""
    at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class ModelSwitch:
    """How a PANEL model swap went — see :meth:`AgentBridge.switch_model`.

    ``reason`` is why it did not happen; ``warning`` is what the pipeline
    had to say about one that did (a model the endpoint does not list, a
    non-agentic model). ``provider``/``base_url`` are what to write down.
    """

    ok: bool
    reason: str = ""
    warning: str = ""
    model: str = ""
    provider: str = ""
    base_url: str = ""
    label: str = ""
    #: The resolved route the agent is moved onto (not written down):
    #: ``runtime_provider`` is what the provider resolves to (``custom`` for
    #: any custom endpoint), ``runtime_base_url`` the URL it reaches.
    runtime_provider: str = ""
    runtime_base_url: str = ""
    api_key: Any = ""
    api_mode: str = ""
    capabilities: Optional[dict] = None

    def __repr__(self) -> str:  # never print a credential
        return (
            f"ModelSwitch(ok={self.ok!r}, reason={self.reason!r}, "
            f"model={self.model!r}, provider={self.provider!r}, "
            f"base_url={self.base_url!r}, runtime_provider={self.runtime_provider!r})"
        )


#: Event kinds whose ``text`` is a piece of one running stream, so that two
#: in a row are the same thing as one with both texts.
STREAMED_KINDS = frozenset({"delta", "reasoning"})


def coalesce_events(events: "list[TurnEvent]") -> "list[TurnEvent]":
    """Consecutive pieces of the same stream, joined into one event each.

    Every piece of the reply re-renders the whole reply on screen, so a batch
    of forty pieces cost forty renders of a text that only grows — and the
    longer that took, the more pieces were waiting for the next batch, until
    the window froze and then dropped a paragraph in at once. One render per
    batch shows exactly the same text. Order is kept: only *neighbouring*
    pieces of the same kind are joined, so a tool call between two runs of
    answer still splits them.
    """
    out: "list[TurnEvent]" = []
    for event in events:
        last = out[-1] if out else None
        if last is not None and event.kind in STREAMED_KINDS and last.kind == event.kind:
            out[-1] = TurnEvent(event.kind, last.text + event.text, last.at)
        else:
            out.append(event)
    return out


#: Every progress hook the bridge takes over for the length of a turn, and
#: puts back afterwards. Restoring matters: the agent outlives the turn, and
#: a hook still pointing at a finished turn's queue is a slow leak.
_HOOKS = (
    "reasoning_callback",
    "thinking_callback",
    "tool_gen_callback",
    "tool_start_callback",
    "tool_complete_callback",
    "status_callback",
    "_on_session_title",
    "event_callback",
)


#: The first argument ``AIAgent.status_callback`` is called with. It is a
#: *kind*, not the message — a surface that treats it as the text shows the
#: literal word "lifecycle" to the user for every status the agent emits.
#:
#: ``compacted`` is in this set because it is the one the agent emits from
#: ``_emit_compaction_done``, and leaving it out is not a missing feature but
#: a swallowed message: the two-argument call fell through to the
#: single-argument branch, which reads ``args[0]`` as the text — so the
#: console printed the bare word "compacted" and *dropped the sentence saying
#: compaction had finished*. That is the whole of "compaction seems not to
#: happen" as a reader experiences it: it does happen, and nothing says so.
_STATUS_KINDS = frozenset(
    {"lifecycle", "warn", "info", "status", "error", "compacted", "compacting"}
)

#: The longest a status *kind* can be. Kinds are bare identifiers the agent
#: chooses; messages are sentences. Anything short, lowercase and unspaced is
#: taken as a kind even when it is not one this version has heard of, so a
#: kind added to the agent later cannot silently start eating messages here
#: the way ``compacted`` did.
_STATUS_KIND_MAX = 24


def _plain_text(content: Any) -> str:
    """A message's words: the string, or the text parts of a multimodal one.

    The image parts are left out — what comes back from a rewind goes into
    the composer, and an image cannot be typed.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


@contextmanager
def _session_store():
    """The session store, for a rewind — or None when it will not open."""
    try:
        from curie_state import SessionDB

        db = SessionDB()
    except Exception:
        db = None
    yield db


def _stored_rows(session_id: str) -> bool:
    """Whether the store holds any active rows for this conversation.

    Separates the rewind that could not be matched (worth a word: the
    logbook will disagree with the bench) from the one with nothing to
    match against — a conversation never written, or no store at all.
    """
    if not session_id:
        return False
    try:
        with _session_store() as db:
            return bool(db is not None and db.get_active_message_ids(session_id))
    except Exception:
        return False


def _short_reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text if len(text) <= 80 else text[:79].rstrip() + "…"


def is_compaction_progress(text: str) -> bool:
    """Whether a lifecycle line is auto-compaction reporting its progress.

    Asked of the agent, which owns the wording, rather than matched against a
    copy of it here — a copy is wrong the first time a template is reworded,
    and the console would go back to showing compaction as an eight-second
    notice with a stalled state figure behind it. The local fallback exists
    only for an install where the agent package is not importable at all, and
    is deliberately narrow.
    """
    try:
        from agent.conversation_compression import is_compaction_progress_status

        return bool(is_compaction_progress_status(text))
    except Exception:
        lowered = str(text or "").lower()
        if "compaction complete" in lowered:
            return False
        return "compacting" in lowered or "compression" in lowered


def _looks_like_status_kind(text: str) -> bool:
    """Whether a first argument is a *kind* rather than a message.

    A kind is a bare identifier the agent picked — ``lifecycle``, ``warn``,
    ``compacted``. A message is a sentence, and usually one with a pictogram
    and punctuation in it. Telling them apart by shape rather than by a fixed
    list is what stops the next kind the agent gains from being rendered as
    the whole status line while the real sentence is thrown away.
    """
    body = text.strip()
    if not body or len(body) > _STATUS_KIND_MAX:
        return False
    return body.replace("_", "").replace("-", "").isalpha() and body.islower()


def _with_attached_images(agent: Any, message: str) -> Any:
    """The message, with the images it names attached when they go direct.

    A local image path in what was typed — ``/home/me/shot.png``,
    ``~/Pictures/plan.jpg`` — is attached to the turn as the picture itself
    when images go to the model directly: the PANEL's DIRECT IMAGES switch,
    or ``auto`` with a model known to see. The same decision and the same
    builder the CLI uses for an attachment. Otherwise the words go as typed
    and the model can look with the vision tool. A URL is left as text: a
    local server cannot fetch one, and the vision tool can.

    Total: anything that goes wrong sends the message exactly as typed.
    """
    if not isinstance(message, str) or not message.strip():
        return message
    try:
        from agent.image_routing import (
            build_native_content_parts,
            decide_image_input_mode,
            extract_image_refs,
        )
        from curie_cli.config import load_config

        paths, _urls = extract_image_refs(message)
        if not paths:
            return message
        mode = decide_image_input_mode(
            str(getattr(agent, "provider", "") or ""),
            str(getattr(agent, "model", "") or ""),
            load_config(),
            requested_provider=str(getattr(agent, "requested_provider", "") or ""),
        )
        if mode != "native":
            return message
        parts, _skipped = build_native_content_parts(message, paths)
        if any(isinstance(p, dict) and p.get("type") == "image_url" for p in parts):
            return parts
    except Exception:
        pass
    return message


def _turn_fault(result: Any) -> str:
    """Why a turn failed, from ``run_conversation``'s result — or "".

    Only a turn the agent itself marked ``failed`` is a fault. An interrupted
    turn is the reader's own STOP, and an answer that merely mentions an
    error is still an answer.
    """
    if not isinstance(result, dict) or not result.get("failed"):
        return ""
    if result.get("interrupted"):
        return ""
    reason = result.get("error") or result.get("final_response") or ""
    return str(reason).strip()


def _status_parts(args: tuple) -> tuple[str, str]:
    """Normalise a status callback's arguments to ``(kind, message)``.

    The agent calls ``status_callback("lifecycle", message)``; older and
    simpler emitters call it with the message alone. Both have to arrive here
    as the same shape, and neither may be dropped.
    """
    if not args:
        return "lifecycle", ""
    first = str(args[0] or "")
    if len(args) >= 2:
        kind = first.strip().lower()
        if kind in _STATUS_KINDS or _looks_like_status_kind(first):
            return kind, str(args[1] or "")
    return "lifecycle", first


class AgentBridge:
    """Owns the agent instance and the worker thread that drives it."""

    def __init__(self, session_id: Optional[str] = None) -> None:
        self._agent: Any = None
        self._events: "queue.Queue[TurnEvent]" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._load_error: Optional[str] = None
        self._chars_this_turn = 0
        # Reasoning and tool activity are counted apart from answer text so
        # the console's recorder can draw them as separate traces. One total
        # would answer "is anything happening", which the reader can already
        # see; three answer what the time actually went into.
        self._reasoning_chars_this_turn = 0
        self._tool_calls_this_turn = 0
        self._session_id = session_id
        # The conversation, as the model sees it. The bridge owns this
        # because ``run_conversation`` builds each turn's message list from
        # the history it is *handed* and never reads it off the agent — so a
        # surface that does not keep and pass it gets a first turn every
        # time. See :meth:`_run_turn`.
        self._history: list = []
        #: The last rough history estimate and the history shape it was taken
        #: from — see :meth:`_rough_history_tokens`.
        self._rough_tokens = 0
        self._rough_tokens_key: tuple = ()
        #: Who answers a dangerous-command approval for this bridge's turns:
        #: ``(command, description, **kw) -> "once"|"session"|"always"|"deny"
        #: |"timeout"``, called from a tool's worker thread. None leaves the
        #: turn without a prompt — see :meth:`_turn_access`.
        self.approval_callback: Optional[Callable[..., str]] = None
        #: Whether this bridge's conversations skip that prompt (UNLOCK).
        self.unlocked = False
        #: Every task id this conversation's turns ran under. The tools key
        #: what they have served the model by it, and a compaction that
        #: rotates the session changes it mid-conversation — see
        #: :meth:`rewind`, which forgets under all of them.
        self._turn_task_ids: set = set()
        #: Why the last :meth:`rewind` could not rewind the stored copy too,
        #: or "" when it did (or there was none).
        self.last_rewind_note = ""
        #: Set while :meth:`switch_model` is moving the agent to another
        #: model, so no turn starts on a client being replaced under it.
        self._switching = False

    # ── Lifecycle ────────────────────────────────────────────────────────

    @property
    def busy(self) -> bool:
        worker = self._worker
        return worker is not None and worker.is_alive()

    @property
    def load_error(self) -> Optional[str]:
        return self._load_error

    def describe(self) -> dict:
        """Model/provider/context facts for the panel readouts.

        Returns ``{}`` before the agent exists — the console renders dashes
        rather than guessing, because a panel showing a plausible-looking
        wrong number is worse than one showing nothing.
        """
        agent = self._agent
        if agent is None:
            return {}
        out = {
            "model": str(getattr(agent, "model", "") or ""),
            "provider": str(getattr(agent, "provider", "") or ""),
            "base_url": str(getattr(agent, "base_url", "") or ""),
            "session_id": str(getattr(agent, "session_id", "") or ""),
        }
        for attr in ("context_length", "max_context_tokens"):
            value = getattr(agent, attr, None)
            if isinstance(value, (int, float)) and value > 0:
                out["context_length"] = int(value)
                break
        # The bridge's own history, not the agent attribute: the attribute is
        # not what a turn is built from, so it is not what "turns" means here.
        out["turns"] = sum(
            1
            for m in self._history
            if isinstance(m, dict) and m.get("role") == "user"
        )
        return out

    def context_usage(self) -> "tuple[int, int] | None":
        """How much of the model's context the conversation is using now.

        ``(tokens, ceiling)``, or ``None`` before there is anything to say.

        This is the reading the console's gauge needle sits on, and it is
        taken from the same three places the CLI's status bar takes it —
        because a console that computed its own answer would sooner or later
        disagree with the status bar about the same conversation:

        * ``context_compressor.last_prompt_tokens`` is the provider's own
          count for the last request, which is exact. It is parked at ``-1``
          for the one turn after a compression, until a real response
          re-anchors it, so a negative reading is clamped to zero rather than
          rendered — a gauge that reads ``-1`` looks broken, and the console
          is about to be handed the true figure anyway.
        * ``anchored_context_tokens`` refines that with the turn's *first*
          response plus an estimate of what has been appended since. On a
          reasoning model a long tool loop replays the whole turn's thinking
          on every request, so the last request's prompt count can run
          hundreds of thousands of tokens above the durable transcript — all
          of which evaporates at the turn boundary. Left raw, the needle
          sawtooths up and slams back, which reads as a fault rather than as
          a turn ending.
        * a rough estimate of the bridge's own history, for the case neither
          of those can answer: a provider that reports no usage, or the turn
          before the first response has landed. It is the least accurate of
          the three and the only one that is better than a needle pinned at
          zero for the whole first turn.

        Total by construction. It is called on a timer while a worker thread
        is writing the very structures it reads, so every step is guarded and
        a reading it cannot take is ``None`` — the gauge then keeps the last
        one it had, which is the honest thing for an instrument to do.
        """
        agent = self._agent
        if agent is None:
            return None
        ceiling = 0
        tokens = 0
        compressor = getattr(agent, "context_compressor", None)
        if compressor is not None:
            try:
                tokens = int(getattr(compressor, "last_prompt_tokens", 0) or 0)
            except (TypeError, ValueError):
                tokens = 0
            try:
                ceiling = int(getattr(compressor, "context_length", 0) or 0)
            except (TypeError, ValueError):
                ceiling = 0
        if tokens < 0:
            tokens = 0
        if ceiling <= 0:
            ceiling = int(self.describe().get("context_length") or 0)
        if ceiling <= 0:
            return None

        anchored = self._anchored_tokens(agent)
        if anchored is not None and anchored > 0:
            tokens = anchored
        elif tokens <= 0:
            tokens = self._rough_history_tokens()
        return max(0, tokens), ceiling

    def _anchored_tokens(self, agent: Any) -> Optional[int]:
        """The display-anchored context size, or ``None`` when it cannot be."""
        try:
            from agent.model_metadata import anchored_context_tokens

            messages = getattr(agent, "_session_messages", None)
            if not isinstance(messages, list):
                return None
            return anchored_context_tokens(
                list(messages),
                getattr(agent, "_turn_base_usage_anchor", None),
                charge_stale_thinking=False,
            )
        except Exception:
            return None

    def _rough_history_tokens(self) -> int:
        """A chars/4 estimate of the bridge's history, cached on its shape.

        Cached because this is read on a one-second timer and the walk is
        ``str()`` over every message in the conversation — cheap on a short
        one and emphatically not on a long one with tool output in it. The
        key is the history's length and the identity of its last message,
        which is what changes when a turn appends, and what a compaction
        replaces wholesale.
        """
        history = self._history
        if not history:
            return 0
        key = (len(history), id(history[-1]))
        if self._rough_tokens_key == key:
            return self._rough_tokens
        try:
            from agent.model_metadata import estimate_messages_tokens_rough

            total = int(estimate_messages_tokens_rough(list(history)) or 0)
        except Exception:
            return self._rough_tokens
        self._rough_tokens_key = key
        self._rough_tokens = max(0, total)
        return self._rough_tokens

    @property
    def session_id(self) -> Optional[str]:
        """The conversation this bridge is writing to, once it has one."""
        agent = self._agent
        if agent is not None:
            return str(getattr(agent, "session_id", "") or "") or None
        return self._session_id

    def ensure_agent(self) -> bool:
        """Build the agent if it does not exist yet. Returns success.

        Construction reads config, resolves the provider, loads tools and
        skills, and can take a second or two — so callers run it from a
        worker, not from an event handler.
        """
        with self._lock:
            if self._agent is not None:
                return True
            try:
                self._agent = _build_agent(session_id=self._session_id)
                self._session_id = str(
                    getattr(self._agent, "session_id", "") or ""
                ) or None
                self._load_error = None
                return True
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                self._load_error = f"{type(exc).__name__}: {exc}"
                return False

    def new_session(self) -> bool:
        """Rebuild the agent against a fresh conversation. Returns success.

        The agent is replaced rather than reset. Its session id is read at
        construction time by the state-row creator, the recall engine and the
        approval session key, so clearing ``conversation_history`` in place
        would leave all three still pointing at the previous conversation —
        and the next turn would be appended to the one the reader thinks they
        just left.
        """
        if self.busy:
            return False
        with self._lock:
            try:
                agent = _build_agent()
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                self._load_error = f"{type(exc).__name__}: {exc}"
                return False
            self._agent = agent
            self._session_id = str(getattr(agent, "session_id", "") or "") or None
            self._load_error = None
            self._reset_counters()
            self._history = []
            self._turn_task_ids = set()
            # Anything the previous turn left queued belongs to a
            # conversation that is no longer on the bench.
            while True:
                try:
                    self._events.get_nowait()
                except queue.Empty:
                    break
            return True

    def load_session(self, session_id: str) -> "list[dict] | None":
        """Point the bridge at an existing conversation and return its transcript.

        Returns the display history (every message in the conversation's
        compression lineage, oldest first) so the caller can redraw it, or
        None when the session cannot be opened. Refuses while a turn is
        running: swapping the agent's history under a live turn would lose
        whichever of the two came second.

        The agent is rebuilt rather than mutated. Its session id is read at
        construction time by the state row creator, the recall engine and the
        approval session key, so reassigning the attribute afterwards leaves
        those three pointing at the old conversation.
        """
        session_id = str(session_id or "").strip()
        if not session_id or self.busy:
            return None
        with self._lock:
            try:
                from curie_state import SessionDB

                db = SessionDB()
                resolved = session_id
                resolver = getattr(db, "resolve_resume_session_id", None)
                if callable(resolver):
                    # A conversation that has been compressed lives on under
                    # the id of its latest continuation; resuming the root
                    # would write into a session nothing reads back.
                    resolved = str(resolver(session_id) or session_id)
                model_history, display_history = db.get_resume_conversations(resolved)
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                self._load_error = f"{type(exc).__name__}: {exc}"
                return None

            try:
                agent = _build_agent(session_id=resolved)
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                self._load_error = f"{type(exc).__name__}: {exc}"
                return None

            # The model's working history is the repaired projection, not the
            # display one: display history carries the whole lineage plus
            # markers, and replaying that at the model would double up turns
            # the compression already summarised.
            #
            # This is what the next turn is actually handed. Setting
            # ``agent.conversation_history`` alone did nothing: the turn
            # builder reads its history from the argument, not the attribute.
            self._history = list(model_history or [])
            try:
                agent.conversation_history = list(self._history)
            except Exception:
                pass
            self._agent = agent
            self._session_id = resolved
            self._load_error = None
            self._reset_counters()
            self._turn_task_ids = set()
            return list(display_history or [])

    # ── Going back ───────────────────────────────────────────────────────

    @property
    def last_prompt(self) -> Optional[str]:
        """The most recent thing the user asked, or None.

        A nudge the agent loop wrote to itself is not something the user
        asked, however it is filed, and neither is a compaction handoff — the
        same reading :meth:`rewind` cuts by, so the two always agree on which
        request is the last one.
        """
        try:
            from agent.context_compressor import user_originated_turn_view
            from agent.transcript_rewind import without_ephemeral_scaffolding

            history = without_ephemeral_scaffolding(self._history)
        except Exception:
            return None
        for message in reversed(history):
            view = user_originated_turn_view(message)
            if view is not None:
                text = _plain_text(view.get("content"))
                if text:
                    return text
        return None

    def rewind(self) -> Optional[str]:
        """Drop the last exchange. Returns the prompt that was removed.

        "The last exchange" is the newest request the person made and
        everything the agent said after it, which is what going back one turn
        means to the person who typed it — the reply, the tool calls and the
        reasoning all belong to the question that prompted them. A compaction
        summary that rides in the same row as that request stays: it is the
        only remaining copy of the turns it summarised.

        Taking the turn out of the history is half of it. The rest is
        everything that remembers the turn having happened:

        * the **tools' served-content caches** — a skill or file loaded in
          the taken-back turn used to come back on its next load as "loaded
          earlier in this conversation, refer to the earlier result", a
          result the model no longer had, so it could never load that skill
          again in this conversation — and their **read/search streaks**,
          which counted every go-back-and-ask-again re-read as the next in a
          row until the read was BLOCKED (see
          :func:`agent.transcript_rewind.forget_rewound_turns`);
        * the agent's **todo list**, put back to what the remaining history
          last recorded — a plan from the taken-back turn otherwise came back
          as the work to carry on with;
        * the agent's **live mirror and store cursor**, and the **memory
          providers**, which are told the session was rewound so per-turn
          caches drop the turn — the same hook ``/undo`` fires in the CLI;
        * the **session store**, rewound by the same verified rewind the CLI
          and the TUI use. One that cannot be matched to the history is left
          as it was rather than guessed at, and :attr:`last_rewind_note` says
          so — the conversation the next turn is built from is the console's
          own history, which is rewound either way.
        """
        if self.busy:
            return None
        with self._lock:
            self.last_rewind_note = ""
            try:
                from agent.transcript_rewind import (
                    forget_rewound_turns,
                    install_rewound_history,
                    rewind_user_turn,
                    user_turn_count,
                )
            except Exception:
                return None
            turns = user_turn_count(self._history)
            if not turns:
                return None
            session_id = self.session_id or ""
            try:
                rewound = rewind_user_turn(
                    self._history,
                    turns - 1,
                    session_id=session_id,
                    db_scope=_session_store if session_id else None,
                )
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                try:
                    rewound = rewind_user_turn(self._history, turns - 1)
                except Exception:
                    return None
                if _stored_rows(session_id):
                    self.last_rewind_note = (
                        "the saved copy could not be rewound to match "
                        f"({_short_reason(exc)}), so reopening this "
                        "conversation from the logbook will show it again"
                    )
            self._history = rewound.history
            agent = self._agent
            if agent is not None:
                try:
                    agent.conversation_history = list(self._history)
                except Exception:
                    pass
            install_rewound_history(
                agent, list(self._history), persisted=rewound.persisted
            )
            for task_id in {*self._turn_task_ids, session_id} - {""}:
                forget_rewound_turns(task_id)
            self._tell_memory_rewound(agent, session_id)
            return _plain_text(rewound.live_view.get("content"))

    @staticmethod
    def _tell_memory_rewound(agent: Any, session_id: str) -> None:
        """Tell the memory providers this session was rewound (CLI's ``/undo``)."""
        manager = getattr(agent, "_memory_manager", None) if agent is not None else None
        if manager is None or not session_id:
            return
        try:
            manager.on_session_switch(
                session_id, parent_session_id="", reset=False, rewound=True
            )
        except Exception:
            pass

    # ── The model, and how it thinks ─────────────────────────────────────

    @property
    def model(self) -> str:
        """The model the agent is on, or "" before there is an agent."""
        agent = self._agent
        return str(getattr(agent, "model", "") or "") if agent is not None else ""

    def route(self) -> dict:
        """The facts the THINKING block judges the route by, or ``{}``.

        Read off the live agent — provider, model, URL, API mode and the
        provider's own request overrides — because those, not the config,
        are what the next request goes out with.
        """
        agent = self._agent
        if agent is None:
            return {}
        return {
            "provider": str(getattr(agent, "provider", "") or ""),
            "requested_provider": str(getattr(agent, "requested_provider", "") or ""),
            "model": str(getattr(agent, "model", "") or ""),
            "base_url": str(getattr(agent, "base_url", "") or ""),
            "api_mode": str(getattr(agent, "api_mode", "") or ""),
            "request_overrides": dict(getattr(agent, "request_overrides", {}) or {}),
        }

    def apply_thinking(self, config: Any, preserve_thinking: bool) -> None:
        """Put the THINKING settings on the live agent, from the next request.

        The reasoning level is resolved for *this* agent's model through the
        same chokepoint the agent was built with
        (:func:`curie_constants.resolve_reasoning_config`), so a model with
        its own entry in ``agent.reasoning_overrides`` keeps it. Both are
        plain attributes the agent reads when it builds each request — the
        TUI and the gateway set ``reasoning_config`` the same way — so no
        rebuild, and nothing about the tools or the system prompt changes.

        The agent's ``_primary_runtime`` snapshot is brought into step too:
        it is what the agent puts back when it returns from a fallback
        provider, reasoning level included, and a stale one would quietly
        undo the change the first time a fallback came and went.

        Before the agent exists there is nothing to do: it will be built from
        config, which already says the same thing.
        """
        agent = self._agent
        if agent is None:
            return
        cfg = config if isinstance(config, dict) else {}
        try:
            from curie_constants import resolve_reasoning_config

            agent.reasoning_config = resolve_reasoning_config(
                cfg, str(getattr(agent, "model", "") or "")
            )
            primary = getattr(agent, "_primary_runtime", None)
            if isinstance(primary, dict) and primary.get("model"):
                resolved = resolve_reasoning_config(cfg, str(primary["model"]))
                primary["reasoning_config"] = dict(resolved) if resolved else None
        except Exception:
            pass
        try:
            agent.preserve_thinking = bool(preserve_thinking)
        except Exception:
            pass

    def switch_model(self, choice: Any) -> "ModelSwitch":
        """Move the conversation onto another model, in place. Off the UI thread.

        ``choice`` is a :class:`~curie_cli.bench_ui.model_catalog.ModelChoice`.
        The route is resolved the way the console builds its agent at
        start-up (``resolve_runtime_provider``) — or, for an alias, through
        the ``/model`` pipeline, which owns an alias's own URL and key — and
        then ``agent.switch_model`` swaps the live agent's client, rolling
        itself back if the new one will not build. That is the same in-place
        swap ``/model`` makes on the TUI: the conversation is not touched,
        the next turn is the same conversation answered by the new model,
        and the system prompt's model line is rebuilt on that turn.

        Refused while a turn is running: the turn is using the client this
        would replace. Writing the choice down is the caller's — this only
        moves the agent, and says what to write (``provider``, ``model``,
        ``base_url``) in the result.
        """
        busy = "a turn is running — the model changes once it is done"
        if self.busy:
            return ModelSwitch(False, busy)
        if not self.ensure_agent():
            return ModelSwitch(False, self._load_error or "no agent could be built")
        with self._lock:
            if self.busy:
                return ModelSwitch(False, busy)
            self._switching = True
            try:
                return self._switch_locked(choice)
            finally:
                self._switching = False

    def _switch_locked(self, choice: Any) -> "ModelSwitch":
        """:meth:`switch_model`'s work, with the lock held and turns refused."""
        agent = self._agent
        try:
            from curie_cli.bench_ui.model_catalog import switch_request
            from curie_cli.config import load_config

            config = load_config()
            request = switch_request(choice)
            if request.alias:
                target = _resolve_alias_target(agent, request, config)
            else:
                target = _resolve_runtime_target(request)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            return ModelSwitch(False, _short_reason(exc))
        if not target.ok:
            return target
        try:
            agent.switch_model(
                new_model=target.model,
                new_provider=target.runtime_provider,
                api_key=target.api_key,
                base_url=target.runtime_base_url,
                api_mode=target.api_mode,
                capabilities=target.capabilities or None,
            )
        except Exception as exc:  # noqa: BLE001 - the swap rolled itself back
            return ModelSwitch(
                False,
                f"switching to {target.model} failed ({_short_reason(exc)}); "
                f"still on {getattr(agent, 'model', '') or 'the previous model'}",
            )
        # What a fresh build from the written-down config would hold:
        # the provider as config names it ("local", not the "custom" it
        # resolves to), which image routing and key watching read.
        try:
            agent.requested_provider = target.provider
            primary = getattr(agent, "_primary_runtime", None)
            if isinstance(primary, dict):
                primary["requested_provider"] = target.provider
        except Exception:
            pass
        return ModelSwitch(
            True,
            warning=target.warning,
            model=target.model,
            provider=target.provider,
            base_url=target.base_url,
            label=target.label or target.provider,
        )

    def interrupt(self) -> bool:
        """Ask a running turn to stop. Returns True if there was one."""
        agent = self._agent
        if agent is None or not self.busy:
            return False
        try:
            agent._interrupt_requested = True
        except Exception:
            return False
        self._events.put(TurnEvent("status", "stop requested — unwinding the turn"))
        return True

    # ── Turns ────────────────────────────────────────────────────────────

    def submit(self, message: str) -> bool:
        """Start a turn on a worker thread. False if one is already running,
        or while :meth:`switch_model` is moving the agent to another model."""
        if self.busy or self._switching:
            return False
        self._reset_counters()
        self._worker = threading.Thread(
            target=self._run_turn,
            args=(message,),
            name="bench-ui-turn",
            daemon=True,
        )
        self._worker.start()
        return True

    def drain(self, limit: int = 512) -> list[TurnEvent]:
        """Take up to ``limit`` pending events.

        Bounded so a burst of deltas cannot starve the repaint that is
        supposed to display them.
        """
        out: list[TurnEvent] = []
        for _ in range(limit):
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                break
        return out

    def _run_turn(self, message: str) -> None:
        if not self.ensure_agent():
            self._events.put(
                TurnEvent("error", self._load_error or "agent unavailable")
            )
            return
        agent = self._agent

        def on_delta(text: str) -> None:
            if text:
                self._chars_this_turn += len(text)
                self._events.put(TurnEvent("delta", text))

        # The agent's real hook names, taken from its constructor signature —
        # an earlier version invented ``reasoning_delta_callback`` and
        # ``tool_gen_started_callback``, which simply never fired.
        saved = {
            name: getattr(agent, name, None)
            for name in _HOOKS
        }
        release_access = self._turn_access()
        task_id: Optional[str] = None
        mirror: Any = getattr(agent, "_session_messages", None)
        try:
            self._wire_hooks(agent)
            agent._interrupt_requested = False
            # The attribute as well as the argument. ``run_conversation``
            # builds the turn from the argument, but compaction does not: it
            # runs *inside* the turn, reads and rewrites the agent's own
            # history, and decides from it whether a compaction is a no-op.
            # An agent whose attribute says the conversation is empty while
            # the argument carries fifty turns is a compaction that keeps
            # being asked for and keeps finding nothing to do — which is a
            # turn that pauses, compacts, and comes back no smaller.
            try:
                agent.conversation_history = list(self._history)
            except Exception:
                pass
            # NOT ``agent.chat()``. That forwards to ``run_conversation``
            # with ``conversation_history=None``, and the turn's message list
            # is built from that argument alone — never from
            # ``agent.conversation_history``. So every turn arrived at the
            # model as a first turn: a resumed conversation was silently
            # dropped, and within one session the model could not see what it
            # had just said. Hand it the history and take the updated one
            # back, exactly as the CLI does.
            task_id = self.session_id or None
            if task_id:
                self._turn_task_ids.add(task_id)
            result = agent.run_conversation(
                _with_attached_images(agent, message),
                conversation_history=list(self._history),
                stream_callback=on_delta,
                task_id=task_id,
            )
            if isinstance(result, dict):
                messages = result.get("messages")
                if isinstance(messages, list) and messages:
                    self._history = list(messages)
                else:
                    self._adopt_agent_history(agent, mirror, task_id)
                final = result.get("final_response", "") or ""
                fault = _turn_fault(result)
                if fault:
                    # A turn the agent gave up on says why in its result, not
                    # in the stream: the context could not be made to fit,
                    # the provider kept returning nothing, compaction timed
                    # out. Reported as a fault so it is written into the
                    # transcript where it stays — otherwise a turn that had
                    # already streamed a sentence ended on that sentence and
                    # looked like the model simply stopped.
                    self._events.put(TurnEvent("error", fault))
                    if " ".join(final.split()) == " ".join(fault.split()):
                        final = ""
            else:
                final = str(result or "")
            self._events.put(TurnEvent("done", final))
        except InterruptedError:
            self._adopt_agent_history(agent, mirror, task_id)
            self._events.put(TurnEvent("status", "turn interrupted"))
            self._events.put(TurnEvent("done", ""))
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            self._adopt_agent_history(agent, mirror, task_id)
            self._events.put(TurnEvent("error", f"{type(exc).__name__}: {exc}"))
            self._events.put(TurnEvent("done", ""))
        finally:
            release_access()
            self._adopt_rotated_session(agent)
            for name, value in saved.items():
                try:
                    setattr(agent, name, value)
                except Exception:
                    pass

    # ── Approvals and UNLOCK ─────────────────────────────────────────────

    def apply_unlock(self, unlocked: Optional[bool] = None) -> None:
        """Put this conversation's UNLOCK where :attr:`unlocked` says.

        UNLOCK is per conversation in ``tools.approval`` — the same set the
        CLI's, the TUI's and the gateway's ``/unlock`` write — so it is
        re-applied whenever the conversation changes and the moment the
        switch is thrown, which is how a toggle mid-turn reaches the very
        next command.
        """
        if unlocked is not None:
            self.unlocked = bool(unlocked)
        key = self.session_id
        if not key:
            return
        try:
            from tools.approval import disable_session_unlock, enable_session_unlock

            (enable_session_unlock if self.unlocked else disable_session_unlock)(key)
        except Exception:
            pass

    def _turn_access(self) -> Callable[[], None]:
        """Bind this turn's approval identity and prompt; return the unbind.

        Three things, on the turn's own thread, the way the CLI binds them
        around its ``run_conversation`` (tool workers inherit all three — see
        ``agent.tool_executor.propagate_context_to_thread``):

        * the **approval session key** — the conversation's id — so UNLOCK,
          and approvals given "for this session", are this conversation's;
        * the **interactive flag** — without it the approval gate takes the
          non-interactive path, which approves every dangerous command
          without asking anyone. ``curie ui`` never set it, so the console
          had no approval gate at all;
        * the **approval callback**, which is the console's prompt.

        The flag and the callback are bound only when there is a prompt to
        bind: a bridge without one keeps the old, unprompted behaviour rather
        than gaining a gate that waits on nobody.
        """
        undo: list = []
        try:
            from tools.approval import (
                reset_current_session_key,
                reset_curie_interactive_context,
                set_current_session_key,
                set_curie_interactive_context,
            )
            from tools.terminal_tool import set_approval_callback
        except Exception:
            return lambda: None

        key = self.session_id or "default"
        try:
            token = set_current_session_key(key)
            undo.append(lambda: reset_current_session_key(token))
        except Exception:
            pass
        self.apply_unlock()
        callback = self.approval_callback
        if callback is not None:
            try:
                flag = set_curie_interactive_context(True)
                undo.append(lambda: reset_curie_interactive_context(flag))
                set_approval_callback(callback)
                undo.append(lambda: set_approval_callback(None))
            except Exception:
                pass

        def release() -> None:
            for step in reversed(undo):
                try:
                    step()
                except Exception:
                    pass

        return release

    def _adopt_agent_history(
        self, agent: Any, before: Any = None, task_id: Optional[str] = None
    ) -> None:
        """Keep whatever the agent got to before the turn came apart.

        A turn that fails *after* compacting is the case this exists for.
        ``run_conversation`` only returns its message list on the way out
        through the front door; raise, and the bridge is left holding the
        history it went in with — the pre-compaction one. The next turn then
        sends that same oversized conversation, the agent compacts it again,
        and the reader watches the console pause to compact on every single
        message while the conversation never gets any shorter. Compaction is
        working perfectly; it is being thrown away.

        What the agent got to is its live mirror, ``_session_messages``: the
        turn's own list, which the agent re-points the mirror at as it goes.
        This used to read ``agent.conversation_history``, which nothing in
        the agent ever writes — it was the history the bridge had set going
        in, so nothing was ever adopted. ``before`` is the mirror as the turn
        found it; a mirror the turn never replaced is that same old history.

        Nothing adopted means the turn's tool results are not in the history
        the next turn sends, while the tools still remember serving them: the
        next read of a file this turn read came back "unchanged since last
        read — refer to the earlier result", with no earlier result to refer
        to, and the model read it again until it was BLOCKED. So the tools
        are told to forget what they served under ``task_id``.
        """
        try:
            held = getattr(agent, "_session_messages", None)
        except Exception:
            held = None
        if isinstance(held, list) and held and held is not before:
            self._history = list(held)
            return
        if task_id:
            try:
                from agent.transcript_rewind import forget_served_content

                forget_served_content(task_id)
            except Exception:
                pass

    def _adopt_rotated_session(self, agent: Any) -> None:
        """Follow the conversation if compaction moved it to a new session.

        Legacy compression does not shrink a session, it *rotates* it: the
        compacted transcript becomes a fresh child session and the agent
        re-points itself at it mid-turn. A bridge still holding the parent id
        writes the next turn's task context against a conversation nothing
        reads back, and the logbook flags the wrong row as the one on the
        bench — the conversation the reader is looking at appears to have
        stopped being recorded.
        """
        try:
            rotated = str(getattr(agent, "session_id", "") or "")
        except Exception:
            return
        if rotated and rotated != self._session_id:
            self._session_id = rotated

    def _wire_hooks(self, agent: Any) -> None:
        """Point every progress hook the agent has at the event queue.

        Six of them, because the console draws six different things and a
        turn that reports only "text arrived" cannot tell it what any of the
        silence in between was for:

        ``reasoning_callback``      scratch work, into the fold
        ``thinking_callback``       why the provider is taking its time
        ``tool_gen_callback``       the model has begun *writing* a call,
                                    while its arguments are still streaming
        ``tool_start_callback``     that same call actually running, with a
                                    stable id and its arguments
        ``tool_complete_callback``  a tool call finishing
        ``status_callback``         lifecycle notices and warnings
        ``_on_session_title``       the session being named — the one write
                                    to the record a reader can see happen
        ``event_callback``          structured events, of which compression
                                    is the one worth a lamp
        """

        def reasoning(text: str = "", *_a, **_k) -> None:
            if text:
                self._reasoning_chars_this_turn += len(str(text))
                self._events.put(TurnEvent("reasoning", str(text)))

        def waiting(text: str = "", *_a, **_k) -> None:
            # Empty is the agent clearing its own status line, not a message.
            if text and str(text).strip():
                self._events.put(TurnEvent("wait", str(text).strip()))

        def tool_generating(name: str = "", *_a, **_k) -> None:
            # Not a call yet — the model is still writing its arguments, and
            # a 45 KB ``write_file`` payload takes long enough that saying
            # nothing reads as a frozen console. It is deliberately *not*
            # counted or recorded: this hook and ``tool_start_callback``
            # below are two moments in the life of one call, not two
            # runtimes' ways of reporting it, so treating both as a call
            # wrote every tool into the fold twice and doubled the count in
            # the heading above it.
            if name:
                self._events.put(TurnEvent("tool_gen", str(name)))

        def tool_started(_call_id=None, name: str = "", *_a, **_k) -> None:
            # ``tool_start_callback`` leads with the call id; the name is
            # second. Reading it positionally the other way round put an
            # opaque identifier in the fold instead of the tool. This is the
            # authoritative one — it fires once per call that actually runs,
            # on every runtime that executes tools.
            if name:
                self._tool_calls_this_turn += 1
                self._events.put(TurnEvent("tool", str(name)))

        def tool_finished(_call_id=None, name: str = "", *_a, **_k) -> None:
            if name:
                self._events.put(TurnEvent("tool_done", str(name)))

        def status(*args, **_k) -> None:
            kind, message = _status_parts(args)
            if not message:
                return
            # Compaction is not a status line, it is a *phase of the turn*.
            # A long pause with a notice that expires after eight seconds is
            # indistinguishable from a hung console, which is what the reader
            # actually reported: the turn stops producing tokens, the state
            # figure sits on whatever it was doing, and nothing on the panel
            # says the agent is busy rewriting the conversation. So the two
            # edges are their own events and the console holds an indicator
            # between them.
            if kind == "compacted":
                self._events.put(TurnEvent("compacted", message))
                return
            # Asked of the kind first and the wording second, and a failure is
            # asked about at all. "Auxiliary compression failed" is a warning
            # that happens to be about compression, and reading it as
            # compaction *progress* would hold the state figure on a pause
            # that is not happening and swallow the one line saying the
            # side path fell over.
            if kind in {"warn", "error"}:
                self._events.put(TurnEvent("warn", message))
                return
            if kind == "compacting" or is_compaction_progress(message):
                self._events.put(TurnEvent("compacting", message))
                return
            self._events.put(TurnEvent("status", message))

        def titled(title: str = "", source: str = "", *_a, **_k) -> None:
            if title:
                self._events.put(
                    TurnEvent("record", f"session named “{title}”" if source != "model"
                              else f"session named “{title}” by the auxiliary model")
                )

        def structured(name: str = "", payload: Any = None, *_a, **_k) -> None:
            if str(name).startswith("session:compress"):
                self._events.put(TurnEvent("record", "conversation compressed"))

        agent.reasoning_callback = reasoning
        agent.thinking_callback = waiting
        agent.tool_gen_callback = tool_generating
        agent.tool_start_callback = tool_started
        agent.tool_complete_callback = tool_finished
        agent.status_callback = status
        agent._on_session_title = titled
        agent.event_callback = structured

    def _reset_counters(self) -> None:
        self._chars_this_turn = 0
        self._reasoning_chars_this_turn = 0
        self._tool_calls_this_turn = 0

    @property
    def chars_this_turn(self) -> int:
        """Characters of *answer* delivered this turn."""
        return self._chars_this_turn

    @property
    def reasoning_chars_this_turn(self) -> int:
        """Characters of reasoning delivered this turn."""
        return self._reasoning_chars_this_turn

    @property
    def tool_calls_this_turn(self) -> int:
        """Tool calls started this turn."""
        return self._tool_calls_this_turn


def _build_agent(session_id: Optional[str] = None) -> Any:
    """Construct a configured agent the way every other surface does.

    Deliberately routes through ``resolve_runtime_provider`` rather than
    reading ``model.default`` out of config directly. That resolver is where
    provider selection, credential lookup, base-URL and api_mode derivation,
    named custom providers and the ``providers.<name>.enabled`` gate all live.
    An earlier version of this function passed a bare ``model``/``provider``
    pair and would have produced an agent that could not authenticate — and,
    because it also invented a ``max_turns`` keyword the constructor does not
    take, one that could not be built at all.

    ``session_db`` is not optional decoration. Without it the agent's
    ``_flush_messages_to_session_db`` has nothing to flush to, so a
    conversation held on the bench was never written anywhere: it vanished
    when the console closed and never appeared in the logbook. Passing the
    store is what makes a bench conversation a conversation.
    """
    from curie_cli.config import load_config, resolve_turn_limit
    from curie_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    config = load_config()
    model_cfg = config.get("model") if isinstance(config, dict) else {}
    model_cfg = model_cfg if isinstance(model_cfg, dict) else {}
    agent_cfg = config.get("agent") if isinstance(config, dict) else {}
    agent_cfg = agent_cfg if isinstance(agent_cfg, dict) else {}

    model = str(
        os.getenv("CURIE_INFERENCE_MODEL", "").strip()
        or model_cfg.get("default")
        or model_cfg.get("model")
        or ""
    ).strip()
    provider = str(model_cfg.get("provider") or "auto").strip() or "auto"

    runtime = resolve_runtime_provider(
        requested=provider,
        target_model=model or None,
    )

    kwargs: dict[str, Any] = {
        "api_key": runtime.get("api_key"),
        "base_url": runtime.get("base_url"),
        "provider": runtime.get("provider"),
        "api_mode": runtime.get("api_mode"),
        "model": model or runtime.get("model") or "",
        "platform": "cli",
        # The console draws its own transcript; the agent must not also print
        # to stdout, which is the alternate screen the console is occupying.
        "quiet_mode": True,
    }
    if session_id:
        kwargs["session_id"] = session_id
    session_db = _open_session_db()
    if session_db is not None:
        kwargs["session_db"] = session_db
    requested = runtime.get("requested_provider")
    if requested:
        kwargs["requested_provider"] = requested
    pool = runtime.get("credential_pool")
    if pool is not None:
        kwargs["credential_pool"] = pool

    # ``agent.max_turns`` is a turn cap in config; the constructor spells it
    # ``max_iterations``. resolve_turn_limit normalises the documented spellings
    # ("none", "unlimited", 0, -1) to the sentinel the agent expects.
    raw_turns = agent_cfg.get("max_turns")
    if raw_turns is not None:
        try:
            kwargs["max_iterations"] = resolve_turn_limit(raw_turns)
        except Exception:
            pass

    toolsets = _configured_toolsets(config)
    if toolsets:
        kwargs["enabled_toolsets"] = toolsets

    kwargs.update(_configured_behaviour(config, kwargs["model"], runtime))

    agent = AIAgent(**kwargs)
    # The console renders status itself; leave the agent's own writers unset so
    # nothing escapes onto the alternate screen.
    try:
        agent.suppress_status_output = True
    except Exception:
        pass
    return agent


def _configured_behaviour(config: Any, model: str, runtime: Any) -> dict:
    """The rest of what the CLI and the TUI build their agents with.

    The console built its agent from the provider alone, so the same model
    behaved differently here than in ``curie chat`` or ``curie --tui`` on the
    same config — and the difference that hurt was the one nobody could see:

    * **the fallback chain** (``fallback_providers``). Without it a provider
      error the other surfaces fail over from — a rate limit, an outage, a run
      of empty replies — ended the console's turn instead, mid-task;
    * **reasoning effort** and the **service tier** the reader configured;
    * **provider routing** preferences, so OpenRouter is not left to pick an
      upstream at random;
    * **``agent.system_prompt``**, the reader's own standing instruction on
      top of SOUL.md, which the console silently left out;
    * an **ACP provider's command and arguments**, without which an ACP route
      could not start at all;
    * **filesystem checkpoints**, when ``checkpoints.enabled`` is set.

    Each is resolved through the same helper the TUI's ``_make_agent`` uses,
    one at a time, and a setting that cannot be read is left out rather than
    allowed to stop the console from building an agent at all.
    """
    cfg = config if isinstance(config, dict) else {}
    runtime = runtime if isinstance(runtime, dict) else {}
    out: dict[str, Any] = {}

    def attempt(fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:
            pass

    def fallback() -> None:
        from curie_cli.fallback_config import get_fallback_chain

        chain = get_fallback_chain(cfg)
        if chain:
            out["fallback_model"] = chain

    def reasoning() -> None:
        from curie_constants import resolve_reasoning_config

        resolved = resolve_reasoning_config(cfg, str(model or ""))
        if resolved is not None:
            out["reasoning_config"] = resolved

    def service_tier() -> None:
        agent_cfg = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
        raw = str(agent_cfg.get("service_tier", "") or "").strip().lower()
        if raw in {"fast", "priority", "on"}:
            out["service_tier"] = "priority"

    def routing() -> None:
        prefs = cfg.get("provider_routing") or {}
        if not isinstance(prefs, dict) or not prefs:
            return
        for key, name in (
            ("only", "providers_allowed"),
            ("ignore", "providers_ignored"),
            ("order", "providers_order"),
            ("sort", "provider_sort"),
            ("data_collection", "provider_data_collection"),
        ):
            if prefs.get(key):
                out[name] = prefs[key]
        if prefs.get("require_parameters"):
            out["provider_require_parameters"] = True

    def system_prompt() -> None:
        from curie_cli.config import resolve_ephemeral_system_prompt_from_config

        prompt = (
            os.getenv("CURIE_EPHEMERAL_SYSTEM_PROMPT", "")
            or resolve_ephemeral_system_prompt_from_config(cfg)
        )
        if prompt:
            out["ephemeral_system_prompt"] = prompt

    def acp() -> None:
        if runtime.get("command"):
            out["acp_command"] = runtime.get("command")
            out["acp_args"] = list(runtime.get("args") or [])

    def checkpoints() -> None:
        raw = cfg.get("checkpoints")
        section = {"enabled": raw} if isinstance(raw, bool) else (raw or {})
        if isinstance(section, dict) and section.get("enabled"):
            out["checkpoints_enabled"] = True
            for key in ("max_snapshots", "max_total_size_mb", "max_file_size_mb"):
                if section.get(key) is not None:
                    out[f"checkpoint_{key}"] = section[key]

    for step in (fallback, reasoning, service_tier, routing, system_prompt, acp, checkpoints):
        attempt(step)
    return out


def _open_session_db() -> Any:
    """The session store, or None when it cannot be opened.

    A console that cannot persist is still a usable console — the turn runs
    and the reply is readable — so a store that will not open degrades to an
    unrecorded session rather than refusing to start.
    """
    try:
        from curie_state import SessionDB

        return SessionDB()
    except Exception:
        return None


def _configured_toolsets(config: Any) -> "list[str] | None":
    """The toolsets this user has enabled for the CLI platform, if any."""
    try:
        from curie_cli.tools_config import _get_platform_tools

        enabled = _get_platform_tools(config, "cli")
    except Exception:
        return None
    return sorted(enabled) if enabled else None


def _resolve_runtime_target(request: Any) -> ModelSwitch:
    """Where a non-alias row leads, resolved the way ``_build_agent`` does.

    ``resolve_runtime_provider`` with the provider as config names it, the
    row's own URL and key when it carries them, and the model it is for —
    so the api_mode follows the model being switched *to*. What it returns
    is what the agent is moved onto; what the request names is what is
    written down.
    """
    from curie_cli.runtime_provider import resolve_runtime_provider

    runtime = resolve_runtime_provider(
        requested=request.requested or None,
        explicit_api_key=request.api_key or None,
        explicit_base_url=request.base_url or None,
        target_model=request.model,
    )
    runtime = runtime if isinstance(runtime, dict) else {}
    provider = str(runtime.get("provider") or "").strip()
    base_url = str(runtime.get("base_url") or "").strip()
    if not provider:
        return ModelSwitch(False, f"no provider could be resolved for {request.model}")
    capabilities = runtime.get("capabilities")
    return ModelSwitch(
        True,
        model=request.model,
        provider=request.requested or provider,
        base_url=request.persist_base_url,
        label=str(runtime.get("requested_provider") or request.requested or provider),
        runtime_provider=provider,
        runtime_base_url=base_url,
        api_key=runtime.get("api_key", ""),
        api_mode=str(runtime.get("api_mode") or ""),
        capabilities=dict(capabilities) if isinstance(capabilities, dict) else None,
    )


def _resolve_alias_target(agent: Any, request: Any, config: Any) -> ModelSwitch:
    """Where an alias row leads, through the ``/model`` pipeline.

    An alias carries its own URL and credential, which the pipeline resolves
    (and keeps from leaking another provider's key to the alias's host —
    #83612); the console has no business repeating that. What it lands on
    is written down as the TUI writes a ``/model --global`` switch.
    """
    from curie_cli.config import get_compatible_custom_providers
    from curie_cli.model_switch import switch_model

    cfg = config if isinstance(config, dict) else {}
    result = switch_model(
        raw_input=request.alias,
        current_provider=str(getattr(agent, "provider", "") or ""),
        current_model=str(getattr(agent, "model", "") or ""),
        current_base_url=str(getattr(agent, "base_url", "") or ""),
        current_api_key=getattr(agent, "api_key", "") or "",
        is_global=True,
        explicit_provider="",
        user_providers=cfg.get("providers"),
        custom_providers=get_compatible_custom_providers(cfg),
    )
    if not result.success:
        return ModelSwitch(False, result.error_message or f"alias {request.alias} could not be resolved")
    capabilities = getattr(result, "runtime_capabilities", None)
    return ModelSwitch(
        True,
        warning=result.warning_message or "",
        model=result.new_model,
        provider=result.target_provider,
        base_url=result.base_url or "",
        label=result.provider_label or result.target_provider,
        runtime_provider=result.target_provider,
        runtime_base_url=result.base_url or "",
        api_key=result.api_key,
        api_mode=result.api_mode or "",
        capabilities=dict(capabilities) if isinstance(capabilities, dict) else None,
    )


__all__ = ["AgentBridge", "ModelSwitch", "STREAMED_KINDS", "TurnEvent", "coalesce_events"]
