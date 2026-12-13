"""SCHEDULE VIEW: a scheduled task's run, live, in the chat window.

With the switch on (PANEL → SCHEDULE VIEW, ``ui.schedule_view``), a scheduled
task starting moves the console to BENCH and shows that run in the chat
window as it happens: the task's prompt (as AUTO — it was sent, not typed),
each step's thinking and tool calls in a WORKING fold as the step finishes,
and the reply. A newer run takes the window over from an older one — the
window always shows the most recent live run. Off, nothing of this runs:
scheduled tasks carry on in the background exactly as before.

It is a *view*. The run belongs to the gateway, which is writing its
conversation as this console reads it, so the agent on the bench is never
moved onto it: the reader's own conversation stays loaded underneath, and
anything that acts on the bench — typing a message, Ctrl+G, Ctrl+B, a
command, turning the switch off — first puts that conversation back on
screen and then acts there. Starting a new chat or opening another
conversation simply replaces the view. A finished run stays on screen until
then; LOGBOOK → Scheduled opens it to carry on in.

A run that starts while the reader's own reply is still coming (or while the
bench is being rebuilt, or a model swap is moving the agent) waits for that
to finish, and is shown then only if it is still live.

A mixin beside Loop Detect's and the agent block's, reporting through the
console's notice line and the PANEL pane.
"""

from __future__ import annotations

import time
from typing import List, Optional

from curie_cli.bench_ui.schedule_follow import (
    Following,
    LiveRun,
    RunFollower,
    is_live,
    live_runs,
    prompt_as_written,
    read_messages,
    run_session,
    signature,
    task_facts,
)
from curie_cli.bench_ui.settings import KEY_SCHEDULE_VIEW


def _clock(epoch: Optional[float] = None) -> str:
    return time.strftime("%H:%M:%S", time.localtime(epoch or time.time()))


def schedule_view_note(on: bool, following: Optional[Following] = None) -> List[str]:
    """What the SCHEDULE VIEW block says about itself."""
    if on:
        lines = [
            "On — when a scheduled task starts, the chat window shows its run "
            "live: the task's prompt (AUTO), each step's thinking and tool "
            "calls in a WORKING fold as it finishes, and the reply. A newer "
            "run takes over from an older one.",
            "A run that starts while your own reply is coming is shown once "
            "it has finished, if the run is still going.",
            "Typing a message — or Ctrl+G, Ctrl+B, a command — puts your own "
            "conversation back and acts there; F12 or opening a conversation "
            "replaces the view. The run carries on in the background either way.",
        ]
        if following is not None:
            state = "live" if following.live else "finished"
            lines.append(f"Showing: “{following.name}” — {state}.")
    else:
        lines = [
            "Off — scheduled tasks run in the background and the chat window "
            "stays on your conversation. SCHEDULE (Ctrl+T) lists them and opens "
            "a window onto a run.",
        ]
    lines.append("Saved to config.yaml as ui.schedule_view.")
    return lines


class ScheduleViewMixin:
    """SCHEDULE VIEW, for :class:`~curie_cli.bench_ui.app.BenchConsole`."""

    def _schedule_view_init(self, settings) -> None:
        #: Whether the switch is on.
        self._schedule_view: bool = settings.schedule_view
        #: Which attempts have been seen, so only a run *starting* is new.
        self._run_follower = RunFollower()
        #: The run the chat window is showing, while it shows one.
        self._following: Optional[Following] = None
        #: The newest run that started while the bench could not switch.
        self._follow_pending: Optional[LiveRun] = None
        #: Set while a new chat, an opened conversation or a duplicate is
        #: being built on the bench — the view must not be put up over it.
        self._bench_rebuilding = False
        if self._schedule_view:
            # Runs already going when the console opens are not "starting".
            self._run_follower.prime(live_runs())

    # ── The switch ───────────────────────────────────────────────────────

    def _toggle_schedule_view(self) -> None:
        problem = self._set_schedule_view(not self._schedule_view, save=True)
        if self._schedule_view:
            said = (
                "Schedule view on — a scheduled task that starts is shown here, "
                "live, as it runs."
                + (
                    " One is running now: showing it."
                    if self._follow_pending is not None or self._following is not None
                    else ""
                )
            )
        else:
            said = (
                "Schedule view off — scheduled tasks run in the background; the "
                "chat window stays on your conversation."
            )
        self._notify_panel(said + (f"  (not saved: {problem})" if problem else ""))

    def _set_schedule_view(self, on: bool, save: bool) -> str:
        """Turn the view on or off; returns why it could not be saved, or ""."""
        self._schedule_view = bool(on)
        problem = self._save_setting(KEY_SCHEDULE_VIEW, self._schedule_view) if save else ""
        if self._schedule_view:
            # Thrown on with a run going: that run is the most recent live
            # one, and showing it is what the switch was thrown for.
            runs = live_runs()
            self._run_follower.prime(runs)
            self._follow_pending = runs[0] if runs else None
            self._schedule_view_switch_if_due()
        else:
            self._follow_pending = None
            self._end_following(restore=True)
        self._sync_schedule_view_panel()
        return problem

    # ── Watching ─────────────────────────────────────────────────────────

    def _schedule_view_tick(self) -> None:
        """Once a second: notice a run starting, and draw the one shown."""
        if self._schedule_view:
            started = self._run_follower.newest_new(live_runs())
            if started is not None:
                # The newest wins, over an older one still waiting too.
                self._follow_pending = started
            self._schedule_view_switch_if_due()
        if self._following is not None:
            self._refresh_following()

    def _view_can_switch(self) -> bool:
        """Whether the chat window is free to be put on a run now."""
        return not (
            self.bridge.busy
            or self._turn_started_at is not None
            or self._bench_rebuilding
            or getattr(self, "_model_switching", "")
            or getattr(self, "_loop_resume", "")
            or getattr(self, "_duplicating", False)
        )

    def _schedule_view_switch_if_due(self) -> None:
        pending = self._follow_pending
        if pending is None or not self._view_can_switch():
            return
        self._follow_pending = None
        if not is_live(pending):
            # It finished while the bench was busy: no longer a live run.
            return
        self._begin_following(pending)

    def _begin_following(self, run: LiveRun) -> None:
        pane = self._bench()
        if pane is None:
            return
        name, prompt = task_facts(run.job_id)
        self._following = Following(run=run, name=name, prompt=prompt)
        # What opening a conversation lets go of, for the same reasons: the
        # chat window is about to show something else.
        self._loop_forget()
        self._chatter.hush()
        pane.clear_transcript()
        self.show_pane("bench")
        self._write_follow_header()
        self._notify_panel(
            f"Scheduled task “{self._following.name}” started — showing its run "
            "here, live. Type to go back to your conversation.",
            seconds=10.0,
        )
        self._refresh_following()
        self._sync_schedule_view_panel()

    def _write_follow_header(self) -> None:
        pane = self._bench()
        following = self._following
        if pane is None or following is None:
            return
        pane.write("head", f"▤ SCHEDULED TASK — {following.name}")
        pane.write(
            "note",
            f"  Started {_clock(following.run.claimed)} · shown live — each step "
            "appears here as it finishes. Typing a message takes you back to "
            "your own conversation.",
        )

    def _refresh_following(self) -> None:
        """Draw what the run has written since the last look; notice its end."""
        following = self._following
        pane = self._bench()
        if following is None or pane is None:
            return
        # Liveness before the read, so the read that sees the run finished
        # also sees everything it wrote on the way out.
        still_live = is_live(following.run) if following.live else False
        if not following.session_id:
            following.session_id = run_session(following.run)
        messages = read_messages(following.session_id) if following.session_id else []
        drawn = [signature(message) for message in messages]
        if drawn[: len(following.drawn)] != following.drawn:
            # Not a conversation that only grew — compaction rewrote it.
            # Drawn again from the top rather than patched.
            pane.clear_transcript()
            self._write_follow_header()
            following.drawn = []
        fresh = [
            {**message, "content": prompt_as_written(message.get("content"), following.prompt)}
            if message.get("role") == "user"
            else message
            for message in messages[len(following.drawn):]
        ]
        if fresh:
            self._replay_messages(fresh, asks="auto")
        following.drawn = drawn
        if following.live and not still_live:
            following.live = False
            pane.end_turn()
            pane.write(
                "note",
                f"  ✓ “{following.name}” finished at {_clock()}. It stays here "
                "until you type, start a new chat or open another conversation; "
                "LOGBOOK → Scheduled opens it to carry on.",
            )
            self._notify_panel(f"Scheduled task “{following.name}” finished.", seconds=8.0)
            self._sync_schedule_view_panel()

    # ── Letting go ───────────────────────────────────────────────────────

    def _following_stop_note(self) -> str:
        """What STOP on the bench says while a live run is on screen, or "".

        "Nothing is running" would read as wrong with a run visibly going,
        and the run is not the bench's to stop: it is the scheduler's, and
        the SCHEDULE pane's STOP is what reaches it.
        """
        following = self._following
        if following is None or not following.live:
            return ""
        return (
            f"Nothing of yours is running — “{following.name}” is the "
            "scheduler's run. SCHEDULE (Ctrl+T) → select it → STOP ends it."
        )

    def _end_following(self, restore: bool) -> bool:
        """Stop showing the run. ``restore`` puts the reader's conversation
        back on screen; without it the caller is about to draw something
        else there. Returns whether a run was being shown."""
        following, self._following = self._following, None
        if following is None:
            return False
        if restore:
            self._restore_own_conversation()
        self._sync_schedule_view_panel()
        return True

    def _restore_own_conversation(self) -> None:
        """Redraw the conversation the bench's agent is on, from the store.

        The agent never left it, so nothing about it changed — only the
        screen did. Every turn is in the store by the time the view can have
        been put up (it waits for a running turn to end), so the store is the
        whole of it.
        """
        pane = self._bench()
        if pane is None:
            return
        pane.clear_transcript()
        session_id = self.bridge.session_id
        history = read_messages(session_id) if session_id else []
        if history:
            self._replay(history)

    def _sync_schedule_view_panel(self) -> None:
        from curie_cli.bench_ui.panes import PanelPane

        pane = self._maybe("#pane-panel", PanelPane)
        if pane is not None:
            pane.refresh_schedule_view(
                self._schedule_view,
                schedule_view_note(self._schedule_view, self._following),
            )

    def _schedule_view_adopt(self, on: bool) -> List[str]:
        """Follow the switch thrown in another window. Returns what moved."""
        if bool(on) == self._schedule_view:
            return []
        self._set_schedule_view(on, save=False)
        return ["schedule view on" if on else "schedule view off"]


__all__ = ["ScheduleViewMixin", "schedule_view_note"]
