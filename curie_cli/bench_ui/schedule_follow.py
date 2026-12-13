"""Following a scheduled task's run while it happens — SCHEDULE VIEW's eyes.

A scheduled task runs in the gateway, not in this console, so there is no
stream to subscribe to. What there is, and what this reads:

* the **execution ledger** (``cron/executions.db``) — an attempt is claimed,
  marked running, and finished, each with a timestamp. A run *starting* is a
  new attempt appearing as claimed or running; it is *over* once its attempt
  is anything else;
* the **conversation** the run writes as it goes — a session named
  ``cron_<job id>_<timestamp>`` in the session store, which the agent flushes
  step by step: the task's prompt when the turn starts, each step of thinking
  and tool calls as it completes, the reply at the end. Read on a timer, that
  is the run, live, a step at a time.

Every function here is total, like the rest of the SCHEDULE pane's seam
(:mod:`curie_cli.bench_ui.schedule`): it runs on a timer inside a full-screen
application, where an exception is a traceback painted over the interface, so
a ledger or store that will not answer reads as "nothing" rather than raising.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, List, Optional

#: The ledger states of an attempt that is still going.
LIVE_STATES = ("running", "claimed")

#: How far a run's conversation may predate its attempt's claim and still be
#: its own. The conversation is named and opened just after the claim, so in
#: practice it never does; the slack covers a clock that is a little off
#: between the two writes, and is far shorter than any schedule.
SESSION_SLACK_SECONDS = 5.0


@dataclass(frozen=True)
class LiveRun:
    """One attempt at a scheduled task that has not finished."""

    execution_id: str
    job_id: str
    #: When the attempt was claimed, as epoch seconds — what orders runs
    #: ("the most recent") and what dates the conversation that belongs to it.
    claimed: float


def _epoch(value: Any) -> float:
    """An ISO timestamp from the ledger as epoch seconds; 0 when unreadable."""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def live_runs() -> List[LiveRun]:
    """Every attempt claimed or running right now, the most recent first."""
    try:
        from cron.executions import list_executions
    except Exception:
        return []
    rows: list = []
    for state in LIVE_STATES:
        try:
            rows.extend(list_executions(status=state, limit=50))
        except Exception:
            continue
    runs: dict = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        execution_id = str(row.get("id") or "")
        job_id = str(row.get("job_id") or "")
        if not execution_id or not job_id:
            continue
        runs[execution_id] = LiveRun(
            execution_id=execution_id,
            job_id=job_id,
            claimed=_epoch(row.get("claimed_at")) or _epoch(row.get("started_at")),
        )
    return sorted(runs.values(), key=lambda run: run.claimed, reverse=True)


def is_live(run: LiveRun) -> bool:
    """Whether this attempt is still claimed or running.

    An attempt the ledger no longer has (pruned once old enough) is over.
    """
    try:
        from cron.executions import list_executions

        rows = list_executions(job_id=run.job_id, limit=25)
    except Exception:
        # Cannot tell: keep showing it as live rather than call it finished.
        return True
    for row in rows or []:
        if isinstance(row, dict) and str(row.get("id") or "") == run.execution_id:
            return str(row.get("status") or "") in LIVE_STATES
    return False


def run_session(run: LiveRun) -> str:
    """The conversation this attempt is writing, or "" until it has one.

    The newest run conversation of the task that was opened at or after the
    attempt was claimed — so a previous run's conversation is never mistaken
    for this one's in the second before this one exists.
    """
    try:
        from curie_state import SessionDB

        rows = SessionDB().list_cron_job_runs(run.job_id, limit=5)
    except Exception:
        return ""
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            started = float(row.get("started_at") or 0)
        except (TypeError, ValueError):
            started = 0.0
        if started + SESSION_SLACK_SECONDS >= run.claimed:
            found = str(row.get("id") or "").strip()
            if found:
                return found
    return ""


def read_messages(session_id: str) -> List[dict]:
    """A conversation's messages as the transcript draws them, oldest first.

    The display projection the logbook opens with — whole compression
    lineage, thinking and tool calls included — so a followed run is drawn
    exactly as opening it later would draw it. Empty when it cannot be read.
    """
    if not str(session_id or "").strip():
        return []
    try:
        from curie_state import SessionDB

        db = SessionDB()
        resolved = session_id
        resolver = getattr(db, "resolve_resume_session_id", None)
        if callable(resolver):
            resolved = str(resolver(session_id) or session_id)
        _model, display = db.get_resume_conversations(resolved)
    except Exception:
        return []
    return [message for message in display or [] if isinstance(message, dict)]


def task_facts(job_id: str) -> tuple:
    """``(name, prompt)`` of a task, as the SCHEDULE pane shows them."""
    try:
        from cron.jobs import get_job

        job = get_job(job_id) or {}
    except Exception:
        job = {}
    name = str(job.get("name") or "").strip() or "untitled task"
    return name, str(job.get("prompt") or "").strip()


def prompt_as_written(text: str, task_prompt: str) -> str:
    """The run's request as the task's author wrote it.

    The scheduler sends the model its own standing instructions ahead of the
    task's prompt (deliver by replying, answer ``[SILENT]`` when there is
    nothing to say …). They are for the model, not the reader, so when the
    stored request holds the task's prompt, the prompt is what is shown;
    anything else — a request with no prompt in it, or none known — is shown
    as it was stored.
    """
    if task_prompt and isinstance(text, str) and task_prompt in text:
        return task_prompt
    return text


def signature(message: dict) -> tuple:
    """What a drawn message is, cheaply — to tell a conversation that only
    grew from one that changed under the transcript (a compaction)."""
    content = message.get("content")
    text = content if isinstance(content, str) else repr(content)
    return (
        str(message.get("role") or ""),
        text[:120],
        len(text),
        bool(message.get("reasoning") or message.get("reasoning_content")),
        len(message.get("tool_calls") or ()) if isinstance(message.get("tool_calls"), list) else 0,
        str(message.get("display_kind") or ""),
    )


@dataclass
class RunFollower:
    """Which attempts are new: the ones started since it last looked.

    Attempts already running when it is primed — the console opening, or the
    switch being thrown — are not new. Without that, opening the console
    while a long task runs would take the chat window away from whatever the
    reader opened it for.
    """

    seen: set = field(default_factory=set)

    def prime(self, runs: Iterable[LiveRun]) -> None:
        self.seen |= {run.execution_id for run in runs}

    def newest_new(self, runs: Iterable[LiveRun]) -> Optional[LiveRun]:
        """The most recent attempt not seen before, and mark them all seen."""
        runs = list(runs)
        new = [run for run in runs if run.execution_id not in self.seen]
        self.prime(runs)
        return max(new, key=lambda run: run.claimed) if new else None


@dataclass
class Following:
    """The run the chat window is showing."""

    run: LiveRun
    name: str
    #: The task's own prompt, for :func:`prompt_as_written`.
    prompt: str = ""
    session_id: str = ""
    live: bool = True
    #: Signatures of the messages already drawn, in order.
    drawn: list = field(default_factory=list)


__all__ = [
    "Following",
    "LIVE_STATES",
    "LiveRun",
    "RunFollower",
    "is_live",
    "live_runs",
    "read_messages",
    "run_session",
    "prompt_as_written",
    "signature",
    "task_facts",
]
