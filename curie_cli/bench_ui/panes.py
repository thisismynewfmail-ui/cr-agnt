"""The console's content panes, one per switch on the rail.

Each pane reads real state and says plainly what it found. Where a pane
cannot answer — no sessions database yet, no provider configured, a check
that needs the network — it says so rather than showing a placeholder that
looks like data.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Collapsible, DataTable, Input, RichLog, Select, Static, TextArea

from curie_cli.bench_ui import dos, naming
from curie_cli.bench_ui.access import (
    APPROVAL_ARMING_SECONDS,
    APPROVAL_CHOICES,
    APPROVAL_KEYS,
)
from curie_cli.bench_ui.logbook import (
    AREA_CHATS,
    Area,
    find_area,
    logbook_areas,
)
from curie_cli.bench_ui.indicators import (
    THINKING,
    KitPreview,
    Pen,
    get_kit,
    kit_catalogue,
)
from curie_cli.bench_ui.monitor_styles import STYLES as MONITOR_STYLES
from curie_cli.bench_ui.resources import ResourceMonitor
from curie_cli.bench_ui.schedule_view import schedule_view_note
from curie_cli.bench_ui.settings import (
    REASONING_LEVELS,
    list_piper_voices,
    piper_voices_dir,
    read_settings,
)
from curie_cli.bench_ui.fonts import (
    DEFAULT_ROWS,
    FontFace,
    display_font_dir,
    ensure_font_dir,
    plan_wordmark,
    render_wordmark,
    system_fonts,
)
from curie_cli.bench_ui.slash import (
    SUGGESTION_ROWS,
    Suggestion,
    builtin_suggestions,
    match_suggestions,
)
from curie_cli.bench_ui.typeface import CP437, DEFAULT_TYPEFACE


#: Textual reports the right mouse button as 3, matching the terminal's own
#: button numbering.
_RIGHT_BUTTON = 3


def _clipboard_text(widget) -> str:
    """Whatever the clipboard holds, as text.

    Tries the application's own clipboard first — Textual keeps one, fed by
    the terminal's bracketed-paste and by anything the app has copied — then
    falls back to the system clipboard through ``pyperclip`` when it is
    installed. Returns an empty string when neither can answer, because a
    paste that silently does nothing is better than a traceback over the
    interface.
    """
    try:
        held = getattr(widget.app, "clipboard", "")
        if isinstance(held, str) and held:
            return held
    except Exception:
        pass
    try:
        import pyperclip

        text = pyperclip.paste()
        return text if isinstance(text, str) else ""
    except Exception:
        return ""


def _head(text: str) -> Static:
    return Static(text, classes="section-head")


def _note(text: str) -> Static:
    return Static(text, classes="note")


class Composer(TextArea):
    """The input area, with Enter bound to send rather than to newline.

    ``TextArea`` claims Enter for itself in ``_on_key`` before any app-level
    handler runs, which is right for an editor and wrong for a chat composer:
    the message could be typed but never sent. Intercepting it here — and
    only it — keeps every other editing key (arrows, Home/End, selection,
    undo) exactly as ``TextArea`` defines it.

    Newline is Shift+Enter where the terminal distinguishes it, and Ctrl+J
    everywhere. Ctrl+J is the fallback because it *is* the newline character
    (LF, 0x0A): every terminal sends it, with no modifier-reporting protocol
    needed.
    """

    class Submitted(Message):
        """The composer asked for its contents to be sent."""

    NEWLINE_KEYS = frozenset({"shift+enter", "ctrl+j"})

    #: ``TextArea`` actions this composer declines, because their keys belong
    #: to the console: F6 is select-line and F7 is select-all upstream, and
    #: both are function keys on the bench's key line. The app claims them
    #: with priority bindings, so leaving these enabled here would only mean
    #: the composer's own help still offered two keys it would never get.
    DECLINED_ACTIONS = frozenset({"select_line", "select_all"})

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # None, not False: None takes the binding out of consideration
        # entirely and lets the key bubble, where False would keep it listed
        # as a disabled command.
        if action in self.DECLINED_ACTIONS:
            return None
        return True

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        """Right-click pastes, the way a terminal's own context menu would.

        Terminals differ on what the right button does, and inside a
        full-screen application the terminal's own paste menu is not
        available — so the console has to offer it. Left and middle buttons
        keep their ordinary meaning.
        """
        if event.button != _RIGHT_BUTTON:
            return
        event.prevent_default()
        event.stop()
        self.focus()
        text = _clipboard_text(self)
        if text:
            self.insert(text)

    async def _on_key(self, event: events.Key) -> None:
        if self._slash_key(event):
            return
        if event.key in self.NEWLINE_KEYS:
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            self.post_message(self.Submitted())
            return
        await super()._on_key(event)

    # ── The slash list ───────────────────────────────────────────────────

    def _slash_popup(self) -> "SlashPopup | None":
        """The completion list for this composer, while one is open.

        Only the bench's own composer has one. The task window's composer is
        a subclass with its own key handler, and it sends into a scheduled
        run — where a slash means stop, run or close, not a console command.
        """
        try:
            return self.screen.query_one("#slash-popup", SlashPopup)
        except Exception:
            return None

    def _slash_key(self, event: events.Key) -> bool:
        """Tab, the arrows, Escape and Enter, while the slash list is open.

        Every other key — and these same keys whenever the list is shut —
        is the editor's, so the composer behaves exactly as it always did
        until a line starts with a slash.
        """
        popup = self._slash_popup()
        if popup is None or not popup.active:
            return False
        key = event.key
        if key == "tab":
            entry = popup.chosen()
            if entry is not None:
                self.complete_slash(entry)
        elif key in ("up", "down"):
            popup.move(-1 if key == "up" else 1)
        elif key == "escape":
            popup.dismiss()
        elif key == "enter":
            # Enter runs what is highlighted. Typed in full, that is what was
            # typed; typed in part, it is the best match — ``/unl`` and Enter
            # is ``/unlock`` — and moved with the arrows, it is the one the
            # reader moved to.
            entry = popup.chosen()
            typed = self.text.strip()[1:].lower()
            if entry is not None and entry.name.lower() != typed:
                self.text = f"/{entry.name}"
            popup.dismiss()
            self.post_message(self.Submitted())
        else:
            return False
        event.prevent_default()
        event.stop()
        return True

    def complete_slash(self, entry) -> None:
        """Put a chosen command in the composer, ready for its arguments."""
        self.text = f"/{entry.name} "
        try:
            self.move_cursor(self.document.end)
        except Exception:
            pass
        self.focus()


class SlashPopup(Static):
    """What a slash being typed could become, listed above the composer.

    Opens the moment a line starts with ``/`` and narrows with every letter:
    the console's own commands first, then skill bundles, skills, quick
    commands and plugin commands — everything the resolver would run, and
    nothing it would not. Tab completes, the arrows move, Escape shuts it,
    Enter runs what is highlighted (see :meth:`Composer._slash_key`).

    Once the command is chosen and a space typed, the list gives way to one
    line saying what the command takes — the arguments are the reader's, and
    a list of other commands is no help with them.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._matches: list[Suggestion] = []
        self._index = 0
        #: One command's usage line, shown while its arguments are typed.
        self._hint: Suggestion | None = None
        self.display = False

    @property
    def active(self) -> bool:
        """Whether the list is open and owns Tab, the arrows and Enter."""
        return bool(self.display and self._matches)

    @property
    def matches(self) -> list[Suggestion]:
        return list(self._matches)

    def chosen(self) -> Suggestion | None:
        return self._matches[self._index] if self._matches else None

    def show_for(self, text: str, catalogue) -> None:
        """Open, narrow, turn into a usage line, or shut — for ``text``."""
        line = text or ""
        if (
            not line.startswith("/")
            or line.startswith("//")
            or "\n" in line
            or "/" in line.split(" ", 1)[0][1:]
        ):
            self.dismiss()
            return
        token, _, rest = line.partition(" ")
        if rest or line.endswith(" "):
            name = token[1:].lower()
            exact = next(
                (s for s in catalogue if s.name.lower() == name), None
            )
            self._matches = []
            self._hint = exact
            self.display = exact is not None
            if exact is not None:
                self._paint()
            return
        self._hint = None
        self._matches = match_suggestions(token[1:], catalogue)
        self._index = 0
        self.display = bool(self._matches)
        if self._matches:
            self._paint()

    def move(self, delta: int) -> None:
        if not self._matches:
            return
        self._index = (self._index + delta) % len(self._matches)
        self._paint()

    def dismiss(self) -> None:
        self._matches = []
        self._hint = None
        self._index = 0
        self.display = False

    def restyle(self) -> None:
        if self.display:
            self._paint()

    def _window(self) -> tuple[int, int]:
        """The slice of the list on screen, kept around the highlight."""
        total = len(self._matches)
        if total <= SUGGESTION_ROWS:
            return 0, total
        top = min(max(0, self._index - SUGGESTION_ROWS // 2), total - SUGGESTION_ROWS)
        return top, top + SUGGESTION_ROWS

    def _paint(self) -> None:
        try:
            palette = _app_palette(self)
        except Exception:
            return
        is_dos = _is_dos(palette)
        dim = palette["dim"]
        out = Text(no_wrap=True, overflow="ellipsis")
        if self._hint is not None:
            entry = self._hint
            out.append(f"/{entry.name}", style=f"bold {palette['accent']}")
            if entry.hint:
                out.append(f" {entry.hint}", style=palette["secondary"])
            if entry.description:
                out.append(f"   {entry.description}", style=dim)
            self.update(out)
            return
        width = max(20, self.size.width or 60)
        start, end = self._window()
        shown = self._matches[start:end]
        name_width = min(26, max(len(s.name) for s in shown) + 3)
        chosen_style = (
            f"bold {palette['ink']} on {palette['band']}" if is_dos
            else f"bold {palette['accent']} on {palette['selection']}"
        )
        for row, entry in enumerate(shown, start=start):
            if row > start:
                out.append("\n")
            chosen = row == self._index
            marker = ("► " if is_dos else "▸ ") if chosen else "  "
            name = f"{marker}/{entry.name}".ljust(name_width + 2)
            tag = "" if entry.kind in ("command", "alias") else f"{entry.kind} · "
            rest = f"{tag}{entry.description}"
            line = (name + rest)[:width].ljust(width)
            if chosen:
                out.append(line, style=chosen_style)
            else:
                out.append(name, style=f"bold {palette['foreground']}")
                out.append(line[len(name):], style=dim)
        out.append("\n")
        out.append(
            f"  {self._index + 1} of {len(self._matches)}  ·  Tab completes  ·  "
            "↑ ↓ choose  ·  Enter runs  ·  Esc closes",
            style=dim,
        )
        self.update(out)

    def on_click(self, event: events.Click) -> None:
        """A click on a row completes it into the composer."""
        if not self._matches:
            return
        start, end = self._window()
        row = start + int(event.y)
        if not start <= row < end:
            return
        self._index = row
        try:
            composer = self.screen.query_one("#composer", Composer)
        except Exception:
            return
        composer.complete_slash(self._matches[row])


class ApprovalBar(Vertical, can_focus=True):
    """A dangerous command, put to the reader before it runs.

    Docked over the composer, because that is where the reader is looking:
    the command, why it was stopped, and the four answers every Curie surface
    gives — once, for this conversation, always, or no. It takes the focus the
    way the CLI's and the TUI's prompts do, so the answer is a key away:
    ``y`` ``s`` ``a`` ``n``, the arrows and Enter, or Escape for no.

    Keys are ignored for the first moment it is up. A reader typing their next
    message when it opens has keystrokes in flight, and a ``y`` or an Enter
    meant for the composer must not answer a question they have not read yet.
    A click is never ignored: a click is aimed.

    It answers itself with a refusal when ``approvals.timeout`` runs out, and
    says how long is left.
    """

    BINDINGS = [
        Binding("left,shift+tab", "step(-1)", show=False),
        Binding("right,tab", "step(1)", show=False),
        Binding("enter", "choose", show=False),
        Binding("escape", "answer('deny')", show=False),
        Binding("y", "answer('once')", show=False),
        Binding("s", "answer('session')", show=False),
        Binding("a", "answer('always')", show=False),
        Binding("n", "answer('deny')", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._request = None
        self._index = 0
        self._armed_at = 0.0
        self._before = None
        self._clock = None
        self.display = False

    def compose(self) -> ComposeResult:
        yield Static("", id="approval-head")
        yield Static("", id="approval-command")
        with Horizontal(id="approval-choices"):
            for name, label in APPROVAL_CHOICES:
                yield PanelButton(label, f"approval-{name}", id=f"approval-{name}")
            yield Static("", id="approval-hint", classes="note")

    # ── Asking ───────────────────────────────────────────────────────────

    @property
    def request(self):
        return self._request

    @property
    def armed(self) -> bool:
        """Whether keys answer yet. See the class docstring."""
        return self._request is not None and time.monotonic() >= self._armed_at

    def ask(self, request) -> None:
        self._request = request
        self._index = 0
        self._armed_at = time.monotonic() + APPROVAL_ARMING_SECONDS
        for name, _label in APPROVAL_CHOICES:
            try:
                self.query_one(f"#approval-{name}").display = name in request.choices
            except Exception:
                pass
        self.display = True
        self._paint()
        try:
            self._before = self.app.focused
        except Exception:
            self._before = None
        self.focus()
        if self._clock is None:
            # The countdown. One second, because that is what it prints.
            self._clock = self.set_interval(1.0, self._paint)

    def close(self, request=None) -> None:
        if request is not None and request is not self._request:
            return
        self._request = None
        self.display = False
        before, self._before = self._before, None
        try:
            if before is not None and before.is_attached and before.focusable:
                before.focus()
            else:
                self.screen.query_one("#composer").focus()
        except Exception:
            pass

    def _choices(self) -> list[str]:
        request = self._request
        if request is None:
            return []
        return [name for name, _label in APPROVAL_CHOICES if name in request.choices]

    # ── Keys ─────────────────────────────────────────────────────────────

    def action_step(self, delta: int) -> None:
        choices = self._choices()
        if not self.armed or not choices:
            return
        self._index = (self._index + int(delta)) % len(choices)
        self._paint()

    def action_choose(self) -> None:
        choices = self._choices()
        if self.armed and choices:
            self.app.run_keyline_action(f"approval-{choices[self._index]}")

    def action_answer(self, choice: str) -> None:
        if self.armed and choice in self._choices():
            self.app.run_keyline_action(f"approval-{choice}")

    # ── Drawing ──────────────────────────────────────────────────────────

    def _paint(self) -> None:
        request = self._request
        if request is None:
            return
        try:
            palette = _app_palette(self)
        except Exception:
            return
        left = request.seconds_left
        head = Text(no_wrap=True, overflow="ellipsis")
        head.append("⚠ APPROVAL", style=f"bold {palette['warning']}")
        if request.source:
            head.append(f" · {request.source}", style=palette["dim"])
        head.append(f" — {request.description or 'a dangerous command'}",
                    style=f"bold {palette['foreground']}")
        head.append(f"   refuses itself in {left // 60}:{left % 60:02d}",
                    style=palette["dim"])
        lines = (request.command or "").splitlines() or [""]
        shown = lines[:3]
        command = Text(overflow="fold")
        for index, line in enumerate(shown):
            if index:
                command.append("\n")
            command.append(f"  {line}", style=palette["foreground"])
        if len(lines) > len(shown):
            command.append(f"\n  … {len(lines) - len(shown)} more line(s)",
                           style=palette["dim"])
        try:
            self.query_one("#approval-head", Static).update(head)
            self.query_one("#approval-command", Static).update(command)
            choices = self._choices()
            for position, name in enumerate(choices):
                self.query_one(f"#approval-{name}").set_class(
                    position == self._index, "-chosen"
                )
            keys = "  ".join(
                f"{key} {name}" for key, name in APPROVAL_KEYS.items() if name in choices
            )
            self.query_one("#approval-hint", Static).update(
                Text(f"  {keys}  ·  UNLOCK skips this (/unlock, or F6)",
                     style=palette["dim"], no_wrap=True, overflow="ellipsis")
            )
        except Exception:
            pass

    def restyle(self) -> None:
        self._paint()


# ``Pen`` — the fold's thinking indicator — now lives in
# :mod:`curie_cli.bench_ui.indicators`, with the rest of the animated state
# figures. It is re-exported here because that is where it is mounted, and
# because a fold and its indicator are read as one thing.


class Fold(Collapsible):
    """A turn's workings, shut, behind a heading and a thinking indicator.

    Reasoning and tool calls are how an answer got made, not the answer. Left
    inline they bury the reply they belong to — a minute of thinking is
    several screens of text the reader has to scroll past to find one
    paragraph. So they go in here, shut by default, and the heading says only
    what the reader needs from the outside: that work is running (the pen
    sweeps), and how much of it there was (the tool count, once it is done).

    Opening it shows the whole run in order, reasoning included. Nothing is
    hidden — it is just not in the way.

    ``start_open`` is the PANEL switch, for the reader who would rather watch
    the work than the answer. It changes which state the drawer *opens* in and
    nothing else: the heading, the pen and the tool count are the same either
    way, and any fold can still be shut by hand.
    """

    def __init__(self, on_grow=None, start_open: bool = False, **kwargs) -> None:
        self._body = FoldBody(classes="fold-body")
        self._lines: list[tuple[str, str]] = []
        self._tools: list[str] = []
        #: Whether the run is still being written. A live fold draws a widget
        #: per paragraph so a growing thought re-wraps only its last one; a
        #: finished fold is settled into one piece of text (see
        #: :meth:`settle`).
        self._live = True
        #: Whether the body is behind what has been collected — set while the
        #: fold is shut, where painting it would be paying to draw text nobody
        #: can see. See :meth:`_sync`.
        self._body_stale = False
        #: What the heading was last painted as, so a reasoning chunk that
        #: changes nothing about it does not repaint it.
        self._painted_heading: tuple | None = None
        # Called whenever the fold's contents change. An *expanded* fold that
        # reasoning is streaming into grows the transcript without any entry
        # being mounted, so nothing else would tell the transcript to follow —
        # which is exactly the case of "open the thinking and then have to
        # keep scrolling down by hand".
        self._on_grow = on_grow
        super().__init__(
            self._body,
            title=dos.FOLD_WORD,
            # Shut unless the console has been told otherwise. The default is
            # the fold's whole argument — see the class docstring — and the
            # switch on PANEL is the deliberate act of changing it.
            collapsed=not start_open,
            **kwargs,
        )

    # ── Content ──────────────────────────────────────────────────────────

    def add_reasoning(self, text: str) -> None:
        # Reasoning arrives in chunks that are rarely line-aligned, so it
        # continues the open run rather than starting a paragraph per delta.
        if self._lines and self._lines[-1][0] == "reasoning":
            self._lines[-1] = ("reasoning", self._lines[-1][1] + text)
        else:
            self._lines.append(("reasoning", text))
        self._sync()

    def add_tool(self, name: str) -> None:
        self._tools.append(name)
        self._lines.append(("tool", name))
        self._sync()

    def restyle(self, palette) -> None:
        """Re-render under a different skin's colours."""
        self._palette = palette
        # A new skin is a new body, shut or open: a body painted under the
        # old one must not be shown under the new one when the fold opens.
        self._body_stale = True
        self._painted_heading = None
        self._sync()

    def _sync(self) -> None:
        palette = getattr(self, "_palette", None) or _app_palette(self)
        if self.collapsed:
            # Shut: the body is not on screen, so it is not drawn. Drawing it
            # anyway rebuilt the whole run of reasoning on every streamed
            # piece — a cost that grew with the thinking — and, because an
            # update can change a widget's height, asked the screen for a
            # full layout pass every tick over a block nobody could see. It
            # is drawn once, when the fold is opened.
            self._body_stale = True
        else:
            self._paint_body(palette)
        self._sync_heading(palette)
        if self._on_grow is not None and not self.collapsed:
            try:
                self._on_grow()
            except Exception:
                # The transcript is not mounted yet, or is going away. A fold
                # must not take the console down over a scroll position.
                pass

    def settle(self) -> None:
        """The block is closed: draw its run as one piece from now on."""
        if not self._live:
            return
        self._live = False
        if self.collapsed:
            self._body_stale = True
        else:
            try:
                self._paint_body(getattr(self, "_palette", None) or _app_palette(self))
            except Exception:
                self._body_stale = True

    def _paint_body(self, palette) -> None:
        """Draw the run into the body, in order.

        Live, a piece per tool call and per paragraph of reasoning, keyed so
        the body only touches the pieces that changed — the last paragraph of
        the thought being written. Settled, the whole run as one text.
        """
        dim = palette["dim"]
        label = palette["secondary"]
        rule = getattr(palette, "tool_prefix", "\u2502")
        if not self._live:
            body = Text()
            for index, (kind, text) in enumerate(self._lines):
                if index:
                    body.append("\n")
                if kind == "tool":
                    body.append(f"{rule} ", style=dim)
                    body.append(text, style=f"bold {label}")
                else:
                    body.append(text, style=dim)
            key = ("settled", dim, label, rule, len(self._lines), id(self._lines[-1]) if self._lines else 0)
            self._body.show([(key, body)])
            self._body_stale = False
            return
        pieces: list = []
        for index, (kind, text) in enumerate(self._lines):
            if kind == "tool":
                line = Text()
                line.append(f"{rule} ", style=dim)
                line.append(text, style=f"bold {label}")
                pieces.append((("tool", index, text, dim, label, rule), line))
                continue
            paragraphs = split_paragraphs(text)
            for number, paragraph in enumerate(paragraphs):
                # As in EntryBody: every paragraph but the last gives up one
                # trailing newline, so the pieces draw the lines the whole
                # text would.
                drawn = paragraph if number == len(paragraphs) - 1 else paragraph[:-1]
                pieces.append(
                    (("thought", index, number, drawn, dim), Text(drawn, style=dim))
                )
        self._body.show(pieces)
        self._body_stale = False

    def _sync_heading(self, palette) -> None:
        """Put the heading and its marker in the display mode's own lettering.

        Both halves have to be pushed, and the marker is the reason. Textual's
        collapsible builds its label from a symbol plus a title, and the title
        is a reactive with a no-change guard — so a mode switch that leaves the
        wording alone ("WORKING", with no tool calls yet) would swap the
        symbol into the widget and never repaint it. Setting the title keeps
        the widget's own state right for the next collapse; the explicit
        update is what makes the marker appear now.
        """
        collapsed_symbol, expanded_symbol = (
            (dos.FOLD_COLLAPSED, dos.FOLD_EXPANDED)
            if getattr(palette, "dos", False)
            else ("\u25b6", "\u25bc")
        )
        heading = self._title_text(palette)
        marker = collapsed_symbol if self.collapsed else expanded_symbol
        painted = (marker, heading, collapsed_symbol, expanded_symbol)
        if painted == self._painted_heading:
            # Nothing about the heading moved — the usual case, a piece of
            # reasoning arriving. Repainting it anyway was a layout pass per
            # piece for the same line of text.
            return
        self._painted_heading = painted
        self._title.collapsed_symbol = collapsed_symbol
        self._title.expanded_symbol = expanded_symbol
        self.title = heading
        # A Rich ``Text`` rather than a string: ``Static.update`` reads content
        # markup out of a string, and a heading is not markup.
        self._title.update(Text(f"{marker} {heading}", no_wrap=True))

    def _title_text(self, palette=None) -> str:
        """The shut fold's heading.

        Deliberately not a preview. It carries no reasoning text and no
        character count: the pen beside it says whether work is running, and
        the tool count says how much of it there was. Anything more is asking
        the reader to follow scratch work they did not open.
        """
        if getattr(palette, "dos", False):
            return dos.fold_title(len(self._tools))
        return fold_title(self._tools)

    def _watch_collapsed(self, collapsed: bool) -> None:  # noqa: D401
        super()._watch_collapsed(collapsed)
        # The marker in front of the heading is half of what "shut" looks
        # like, and it is drawn by this widget rather than by the stylesheet.
        try:
            palette = getattr(self, "_palette", None) or _app_palette(self)
            if not collapsed and self._body_stale:
                # Opened: the run collected while it was shut, drawn now.
                self._paint_body(palette)
            self._sync_heading(palette)
        except Exception:
            # Toggled before the fold is mounted, or during teardown. The
            # marker is cosmetic; a fold must not raise over one.
            pass

    def plain_text(self) -> str:
        """The workings as plain text — the heading, then the run in order."""
        return fold_plain_text(self._lines, self._tools)

    @property
    def collected_nothing(self) -> bool:
        """Whether this fold has anything in it.

        Deliberately not called ``is_empty``: ``DOMNode`` already defines
        that property to mean "no displayed children", and this fold always
        has one — its body.
        """
        return not self._lines


def fold_title(tools: "list | tuple") -> str:
    """A fold's heading in the panel's lettering, for ``len(tools)`` calls."""
    if not tools:
        return dos.FOLD_WORD
    return f"{dos.FOLD_WORD} · {_plural(len(tools), 'tool call')}"


def stored_thinking(message: Any) -> str:
    """The thinking a stored assistant message carries, or "".

    ``reasoning`` first — what the agent captured, from the provider's own
    field or from ``<think>`` tags it lifted out of the reply — then
    ``reasoning_content``. A blank or one-space value is the pad an echo-back
    provider is sent, not thinking, and is not shown.
    """
    if not isinstance(message, dict):
        return ""
    for key in ("reasoning", "reasoning_content"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip("\n")
    return ""


def called_tools(message: Any) -> list:
    """The names of the tools a stored assistant message called, in order."""
    if not isinstance(message, dict):
        return []
    calls = message.get("tool_calls")
    if not isinstance(calls, (list, tuple)):
        return []
    names: list = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        name = function.get("name") if isinstance(function, dict) else call.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def fold_plain_text(lines: "list | tuple", tools: "list | tuple") -> str:
    """A block of workings as plain text — the heading, then the run in order.

    A function of the fold's record rather than a method of the widget, so a
    block the pane has taken off the screen (see ``BenchPane``) copies out
    exactly as one still on it.
    """
    out = [fold_title(tools)]
    for kind, text in lines:
        out.append(f"│ {text}" if kind == "tool" else text)
    return "\n".join(out)


class FoldBody(Vertical):
    """A fold's run of reasoning and tool calls, drawn a piece at a time.

    The arrangement :class:`EntryBody` gives a reply, for the same reason: a
    thought streaming into an open fold used to re-wrap the whole run — every
    paragraph of every round of reasoning in the block — on every piece that
    arrived. Here a piece whose key has not changed is not touched.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._chunks: list = []
        self._keys: list = []

    def compose(self) -> ComposeResult:
        yield from self._chunks

    def show(self, pieces: list) -> None:
        """Draw ``pieces`` — ``(key, renderable)`` — touching only the changed."""
        for index, (key, renderable) in enumerate(pieces):
            if index < len(self._chunks):
                if self._keys[index] != key:
                    self._chunks[index].update(renderable)
                    self._keys[index] = key
                continue
            chunk = Static(renderable, classes="fold-chunk")
            self._chunks.append(chunk)
            self._keys.append(key)
            if self.is_mounted:
                self.mount(chunk)
        while len(self._chunks) > len(pieces):
            chunk = self._chunks.pop()
            self._keys.pop()
            if chunk.is_mounted:
                chunk.remove()


class Transcript(VerticalScroll):
    """The conversation, held against its newest line.

    Following the tail is the one behaviour a chat surface cannot get wrong,
    and it is easy to get wrong, because "is the reader at the bottom?"
    cannot be answered from geometry that is one layout pass old. The
    previous test did exactly that — compare ``scroll_offset.y`` against
    ``max_scroll_y`` immediately before mounting the new entry — and a fast
    reply outran it: the offset fell further and further behind a maximum
    that had already grown, the comparison stopped being true, and following
    silently stopped for the rest of the turn. Expanding a fold broke it the
    same way, and worse, because that adds several screens in a single pass
    with no scroll event at all.

    So whether to follow is *remembered* rather than re-derived. It starts
    true, goes false the moment the reader scrolls away from the bottom, and
    comes back the moment they return to it — and the only thing measured
    against live geometry is that last question, asked inside the scroll
    watcher, where the numbers are current by construction. The scroll itself
    is deferred to after the refresh that the new content triggers, which is
    the first moment the true height exists.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        #: Called when the reader scrolls to the very top — where the pane
        #: brings back the earlier part of a long conversation it took off
        #: the screen (see :meth:`BenchPane._restore_earlier`).
        self.on_top = None
        #: Whether new content pulls the view down with it.
        self._pinned = True
        #: Set while this widget is scrolling itself, so its own movement is
        #: not mistaken for the reader scrolling away.
        self._programmatic = False
        #: One deferred scroll at a time; a burst of deltas must not queue a
        #: hundred callbacks that all do the same thing.
        self._scroll_queued = False
        #: Confirming passes still owed. Some growth settles over more than
        #: one layout pass — an expanding fold mounts nothing and changes the
        #: height of what is already there, and that height is not final
        #: until the pass *after* the one that caused it.
        self._settle_passes = 0

    # ── Following ────────────────────────────────────────────────────────

    def follow(self) -> None:
        """Bring the newest line into view, if the reader has not left it."""
        if not self._pinned:
            return
        self._settle_passes = 1
        if self._scroll_queued:
            return
        self._scroll_queued = True
        self.call_after_refresh(self._to_end)

    def pin(self) -> None:
        """Follow again from here on, whatever the reader did before."""
        self._pinned = True
        self.follow()

    @property
    def following(self) -> bool:
        """Whether new content will pull the view down."""
        return self._pinned

    def _to_end(self) -> None:
        self._scroll_queued = False
        # A follow queued a frame ago, landing after the reader (or the
        # console) has deliberately moved the view elsewhere. Following is a
        # standing decision, not an instruction issued once — so it is asked
        # again here, at the moment the scroll would actually happen, rather
        # than assumed to still hold from when the callback was queued.
        if not self._pinned:
            self._settle_passes = 0
            return
        self._programmatic = True
        try:
            # Immediate, because this callback already runs after the layout
            # pass that the new content caused — deferring again would read
            # the same number one frame later and scroll one frame late.
            self.scroll_to(y=self.max_scroll_y, animate=False, immediate=True)
        finally:
            self._programmatic = False
        # One confirming pass, bounded, for the growth that is not finished
        # settling yet. A loop would be a repaint that never stops; a single
        # pass is what an expanded fold needs and no more.
        if self._settle_passes > 0 and self._pinned:
            self._settle_passes -= 1
            self._scroll_queued = True
            self.call_after_refresh(self._to_end)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if self._programmatic:
            return
        # The reader moved the view. One row of slack, so landing a hair
        # short of the bottom with the wheel still counts as being there.
        self._pinned = new_value >= self.max_scroll_y - 1
        if new_value <= 0 < old_value and self.on_top is not None:
            # Scrolled up to the top: an older part of the conversation may
            # be waiting above it. Deferred, because it mounts widgets and a
            # scroll watcher is mid-layout.
            self.call_later(self.on_top)

    def on_resize(self, event: events.Resize) -> None:
        # A resize rewraps everything above, which moves the newest line.
        self.follow()


#: Where a streamed text is cut into pieces: after a run of blank lines and
#: before the next paragraph starts.
_PARAGRAPH_BREAK = re.compile(r"(?<=\n\n)(?=[^\n])")


def split_paragraphs(text: str) -> list:
    """``text`` as paragraphs whose concatenation is ``text`` exactly."""
    return [piece for piece in _PARAGRAPH_BREAK.split(text) if piece] or [""]


class EntryBody(Vertical):
    """An entry's text, a widget per paragraph.

    One widget for the whole reply meant every streamed piece re-wrapped and
    re-measured *all* of it — a cost that grew with the reply until a long
    answer stalled, then dropped a paragraph in at once. Here only the
    paragraph being written changes; the finished ones keep their wrapped
    lines, so a tick costs one paragraph whatever the reply's length.

    Each paragraph but the last ends in its blank lines less one, which draws
    exactly the lines the whole text would have: ``"a\n\nb"`` is ``a``, a
    blank and ``b`` either way.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._chunks: list = []
        self._shown: list = []

    def compose(self) -> ComposeResult:
        yield from self._chunks

    def show(self, pieces: list, style: str) -> None:
        """Draw ``pieces`` (strings), touching only the ones that changed."""
        for index, piece in enumerate(pieces):
            last = index == len(pieces) - 1
            drawn = piece if last else piece[:-1]
            key = (drawn, style)
            if index < len(self._chunks):
                if self._shown[index] != key:
                    self._chunks[index].update(Text(drawn, style=style))
                    self._shown[index] = key
                continue
            chunk = Static(Text(drawn, style=style), classes="entry-chunk")
            self._chunks.append(chunk)
            self._shown.append(key)
            if self.is_mounted:
                self.mount(chunk)
        while len(self._chunks) > len(pieces):
            chunk = self._chunks.pop()
            self._shown.pop()
            if chunk.is_mounted:
                chunk.remove()

    def rendered(self) -> Text:
        """Everything shown, as one text — for reading back, not drawing."""
        out = Text()
        for index, (drawn, style) in enumerate(self._shown):
            out.append(drawn if index == len(self._shown) - 1 else drawn + "\n", style=style)
        return out


class Entry(Horizontal):
    """One block of the conversation: a speaker in the gutter, text beside it.

    The name goes in a fixed column and the text runs alongside it — *every*
    line of the text, not merely the first. Written as a prefix on the first
    line it only looks parallel until something wraps or the model opens its
    answer with a blank line, at which point the reply lands underneath its
    own name and the turn reads as two unrelated blocks.

    Kind and text are kept rather than a finished renderable, so a skin
    change re-renders the conversation already on screen instead of leaving
    it in the previous palette.
    """

    #: The kinds that get a name in the gutter, and the mark that stands for
    #: each: (full name, narrow name, palette role). The name is a glyph plus
    #: a word — the glyph carries at a glance, the word carries when the
    #: skin's colours are close together. On a narrow window the word goes
    #: and the glyph stays, because six columns of name out of forty is a
    #: sixth of the reading width spent saying something the reader knows.
    MARKS = {
        "user": ("▶ YOU", "▶", "primary"),
        "reply": ("▮ CURIE", "▮", "accent"),
        "error": ("✗ FAULT", "✗", "error"),
        # Loop Detect: the turn it stopped, and the message it sent on the
        # reader's behalf. AUTO wears YOU's glyph in the warning colour — it
        # is a message to the model like any other, and it was not typed.
        "loop": ("◆ LOOP", "◆", "warning"),
        "auto": ("▶ AUTO", "▶", "warning"),
    }

    #: Body colour by kind, where it is not the foreground: a fault reads in
    #: the error colour, and the LOOP entry is the console speaking, in the
    #: dim of every other console note.
    BODY_ROLES = {"error": "error", "loop": "dim"}

    @staticmethod
    def marks_for(palette, name=None) -> dict:
        """The speaker marks of whichever display mode is painting.

        The DOS set is not a restyling of this one, it is a different
        alphabet: ``✗`` is U+2717 and no machine running DOS could draw it,
        so the fault mark there is CP437's double exclamation. A mark the
        period could not have printed is the detail that gives the whole
        thing away.

        ``name`` is what the console calls the agent (``ui.name``); the
        reply's label carries it. For the shipped name the table itself is
        returned.
        """
        marks = dos.ENTRY_MARKS if getattr(palette, "dos", False) else Entry.MARKS
        return naming.with_name(marks, name)

    def __init__(self, kind: str, text: str, palette=None, live: bool = False,
                 name: str = naming.DEFAULT_NAME, **kwargs) -> None:
        super().__init__(**kwargs)
        self.kind = kind
        self.entry_text = text
        self._palette = palette
        #: What the console calls the agent, for the reply's label and for
        #: the gutter's width — which every entry shares, so the reader's
        #: lines and the agent's start at one edge whoever is speaking.
        self._name = naming.normalise_name(name)
        #: The width last put on the gutter inline, or None while the
        #: stylesheet's own applies. Remembered because clearing or setting
        #: an inline width costs a layout pass even when nothing changes,
        #: and a streaming reply repaints its entry many times a second.
        self._gutter_inline: "int | None" = None
        #: Whether text is still streaming in. Only a live entry is drawn a
        #: widget per paragraph (see :class:`EntryBody`); a finished one is
        #: one piece of text — the same lines, and a fraction of the widgets
        #: for every layout pass to walk.
        self._live = live
        self._gutter = Static("", classes="entry-gutter")
        self._body = EntryBody(classes="entry-body")
        self._compact = False
        self.add_class("entry")
        self.add_class(f"entry-{kind}")
        if kind == "kv":
            self.add_class("entry-pair")
        self._paint()

    def compose(self) -> ComposeResult:
        yield self._gutter
        yield self._body

    # ── Content ──────────────────────────────────────────────────────────

    def set_text(self, text: str) -> None:
        self.entry_text = text
        self._paint()

    def settle(self) -> None:
        """Nothing more will stream in: draw the text as one piece."""
        if self._live:
            self._live = False
            self._paint()

    def restyle(self, palette) -> None:
        self._palette = palette
        self._paint()

    def set_compact(self, compact: bool) -> None:
        """Drop the name to its glyph, for a window with no room for it."""
        if compact == self._compact:
            return
        self._compact = compact
        self.set_class(compact, "-compact")
        self._paint()

    def set_name(self, name: str) -> None:
        """Relabel with what the console now calls the agent."""
        name = naming.normalise_name(name)
        if name != self._name:
            self._name = name
            self._paint()

    def _sync_gutter_width(self) -> None:
        """The gutter as wide as the agent's label needs, or the sheet's own.

        Only when the label is longer than the shipped one, and never while
        compact — there the gutter is the glyph alone and the stylesheet's
        two columns apply. Inline only when it must be, so the stylesheet
        still owns the gutter for everyone who never renames the agent.
        """
        wide = naming.gutter_width(self._name)
        wanted = None if self._compact or wide == naming.GUTTER_MIN else wide
        if wanted != self._gutter_inline:
            self._gutter_inline = wanted
            self._gutter.styles.width = wanted

    def _paint(self) -> None:
        palette = self._palette or _app_palette(self)
        if self.kind == "kv":
            key, _, what = self.entry_text.partition("\t")
            self._gutter.update(
                Text(key, style=f"bold {palette['foreground']}", no_wrap=True,
                     overflow="ellipsis")
            )
            self._body.show([what], palette["dim"])
            return
        full, short, role = self.marks_for(palette, self._name).get(
            self.kind, ("", "", "dim")
        )
        label = short if self._compact else full
        self._sync_gutter_width()
        self._gutter.update(
            Text(label, style=f"bold {palette[role]}", no_wrap=True,
                 overflow="ellipsis")
        )
        body_style = palette[self.BODY_ROLES.get(self.kind, "foreground")]
        # A leading blank line would push the first words of the answer below
        # its own name — the exact fault the gutter exists to remove — and
        # models open with one often enough that it cannot be left to chance.
        text = self.entry_text.lstrip("\r\n")
        self._body.show(split_paragraphs(text) if self._live else [text], body_style)


class _Retired:
    """A block of the conversation taken off the screen, and what rebuilds it.

    Kind and text stay in the pane's own record either way; a fold also needs
    its run of reasoning and tool calls, and whether it was open.
    """

    __slots__ = ("lines", "tools", "collapsed")

    def __init__(self, lines=(), tools=(), collapsed: bool = True) -> None:
        self.lines = tuple(lines)
        self.tools = tuple(tools)
        self.collapsed = bool(collapsed)

    @classmethod
    def of(cls, kind: str, widget) -> "_Retired":
        if kind == "fold" and isinstance(widget, Fold):
            return cls(widget._lines, widget._tools, widget.collapsed)
        return cls()


class HistoryMarker(Static):
    """The first line of a long conversation: its earlier part is off screen.

    Says how many blocks, and brings the next batch back when clicked — or
    when the reader scrolls up to it, which is the same request made with the
    wheel (see ``Transcript.on_top``).
    """

    def __init__(self, restore, **kwargs) -> None:
        super().__init__("", **kwargs)
        self.add_class("history-marker")
        self._restore = restore
        self._count = 0
        self._batch = 0

    @property
    def count(self) -> int:
        return self._count

    def set_count(self, count: int, batch: int) -> None:
        self._count = int(count)
        self._batch = int(batch)
        self._paint()

    def restyle(self) -> None:
        self._paint()

    def _paint(self) -> None:
        try:
            palette = _app_palette(self)
        except Exception:
            return
        mark = "►" if _is_dos(palette) else "▲"
        noun = "block" if self._count == 1 else "blocks"
        self.update(
            Text(
                f"  {mark} {self._count:,} earlier {noun} of this conversation are "
                f"off the screen to keep it fast — click here, or scroll to the "
                f"top, to bring back {self._batch:,}.",
                style=palette["dim"],
            )
        )

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self._restore()


class Masthead(Static):
    """The title plate, which repaints itself when its own width changes.

    The bench mode's plate is a self-sizing ``Panel`` and needs none of this.
    The DOS one is drawn to a measured width — the title is set *into* the top
    rule, so the two runs of rule either side of it have to add up — and a
    plate that keeps last size's arithmetic after a resize is a box with one
    corner past the edge of the window.

    Repainting from the *app's* resize handler is a frame too early: the
    handler runs before the layout that gives this widget its new width, and
    even a deferred callback can land before the arrangement settles. A widget
    is handed its ``Resize`` after it has been arranged, so this is the one
    moment at which the measurement is certainly the right one.
    """

    def on_resize(self, event: events.Resize) -> None:
        painter = getattr(self.app, "paint_masthead", None)
        if painter is None:
            return
        try:
            painter()
        except Exception:
            # A resize during teardown, or before the console has a palette.
            # The plate is chrome; it must not take the window down.
            pass


class BenchPane(Vertical):
    """The chat surface. This is the pane that has to work."""

    #: Entry kinds the transcript can hold. Kept as (kind, text) rather than
    #: as finished renderables so the whole transcript can be re-rendered
    #: under a new skin — see :meth:`restyle`. Storing styled Rich objects
    #: baked the active skin's hex values into every line, so switching skin
    #: left the existing conversation in the old palette: the reply stayed
    #: dark grey and the name stayed orange however light the new skin was.
    #: ``fold`` is the exception: a block of workings keeps its own contents,
    #: so it is recorded with empty text and re-renders itself.
    KINDS = ("user", "reply", "error", "note", "head", "kv", "fold", "loop", "auto")

    #: The kinds drawn with a name in the gutter. Everything else is console
    #: prose — a heading, a note — and starts at the left margin, because a
    #: gutter with nothing in it is just a wasted column.
    GUTTERED = ("user", "reply", "error", "kv", "loop", "auto")

    #: The kinds that are a message *to* the model: what the reader typed,
    #: and what Loop Detect sent on their behalf. Each opens an exchange —
    #: the bridge's history holds both as the user's turn, so going back one
    #: message takes back whichever came last.
    ASKS = ("user", "auto")

    #: How many blocks of the conversation stay on the screen, newest first.
    #:
    #: Every layout pass walks every mounted widget, and the transcript is
    #: most of them: a turn is a dozen or more widgets, so on a long
    #: conversation each streamed piece of an answer paid for a pass over the
    #: whole of it — 13 ms of layout at ten turns, 150 ms at two hundred,
    #: which is a window that freezes mid-answer. And building one was
    #: quadratic, since every mount re-laid everything mounted before it.
    #: Past this many blocks the oldest are taken off the screen, a batch at
    #: a time, and kept as records; the cost of a tick stops growing with the
    #: length of the conversation.
    MOUNTED_BLOCKS = 60

    #: How many blocks go, or come back, at once. A batch rather than one at a
    #: time, so retiring is an occasional pass rather than a mount-and-remove
    #: on every block written.
    BLOCK_BATCH = 20

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        #: The whole conversation, oldest first: ``(kind, text, widget)``,
        #: where ``widget`` is the block on screen — or, for one taken off it
        #: to keep the console fast (see :data:`MOUNTED_BLOCKS`), a
        #: :class:`_Retired` record that rebuilds it. Retired blocks are always
        #: the oldest, a run at the front.
        self._entries: list[tuple[str, str, Any]] = []
        #: The line at the top of the transcript saying how many earlier
        #: blocks are off the screen, while any are.
        self._history: HistoryMarker | None = None
        #: The widget at the top of the transcript, carrying the ``-lead``
        #: class the stylesheet tightens under F10 (see :meth:`_sync_lead`).
        self._lead = None
        self._reply: Entry | None = None
        #: Everything the model has said this turn, however many blocks it
        #: took. Reset when the turn ends, not when a block does.
        self._said = ""
        self._fold: Fold | None = None
        self._pen: Pen | None = None
        self._palette = None
        self._kit_name = ""
        self._compact = False
        #: The two reading preferences, pushed down from the console. Held
        #: here rather than read from settings at the point of use: a fold is
        #: built in the middle of a streaming turn, and a config read there is
        #: a file stat per tool call.
        self._workings_open = False
        self._scrollbars = True
        #: What the console calls the agent — pushed down from the console
        #: like the two above, and for the same reason: every reply entry is
        #: built with it, mid-stream.
        self._name = naming.DEFAULT_NAME

    # ── The transcript ───────────────────────────────────────────────────

    def _log(self) -> Transcript:
        return self.query_one("#transcript", Transcript)

    def _palette_now(self):
        return self._palette or _app_palette(self)

    def _append(self, widget) -> None:
        """Mount at the end. Following is the transcript's own business.

        There is deliberately no scroll call here: the anchor on
        :class:`Transcript` re-scrolls after the layout pass that this mount
        triggers, which is the only point at which the new height is known.
        """
        log = self._log()
        log.mount(widget)
        log.follow()
        self._retire_oldest()
        self._sync_lead()

    def _follow(self) -> None:
        self._log().follow()

    def mark(self) -> Any:
        """The most recently written block, as something :meth:`reveal` takes.

        Used by anything that writes a *document* into the transcript rather
        than a turn of conversation — the command index is the one — so it can
        say afterwards where the reader should be looking.
        """
        return self._entries[-1][2] if self._entries else None

    def reveal(self, widget) -> None:
        """Put a written block at the top of the view and hold it there.

        The transcript follows its newest line, which is right for a
        conversation and wrong for a reference table: the command index is
        longer than the pane, so following its tail landed the reader in the
        middle of it with the heading and the first dozen keys already
        scrolled off. A document is read from its beginning.

        Held, not merely scrolled to: the anchor re-scrolls after the layout
        pass that mounting caused, so a scroll issued now without releasing
        the anchor is undone a frame later. Following comes back on its own
        the moment the reader returns to the bottom.
        """
        if widget is None:
            return
        log = self._maybe_log()
        if log is None:
            return
        log._pinned = False
        try:
            log.scroll_to_widget(widget, top=True, animate=False)
        except Exception:
            # A block that was cleared out from under the scroll, or a widget
            # that is no longer mounted. The index is still written; only the
            # convenience of landing on its first line is lost.
            pass

    # ── Reading preferences ──────────────────────────────────────────────

    def set_workings_open(self, value: bool) -> None:
        """Whether workings open with the drawer down — now and from now on.

        The folds already on the transcript are moved too. A switch that only
        took effect on the next tool call would look like a switch that did
        nothing: the reader throws it while looking at a fold, so the fold is
        what has to answer.

        Folds the reader has opened or shut *by hand* are moved as well. The
        alternative is remembering which ones were touched and leaving those
        alone, which is a rule nobody can see the effect of — half the folds
        moving and half not reads as the switch half working.
        """
        self._workings_open = bool(value)
        for kind, _text, widget in self._entries:
            if kind != "fold" or widget is None:
                continue
            if isinstance(widget, _Retired):
                widget.collapsed = not self._workings_open
                continue
            try:
                widget.collapsed = not self._workings_open
            except Exception:
                # A fold dropped as empty when its block was sealed, or one
                # already unmounted. Expected, not a fault.
                continue

    def set_scrollbars(self, value: bool) -> None:
        """Whether the chat window carries a scroll bar.

        A class on the transcript rather than a stylesheet edit: Textual
        parses ``CSS`` once at start-up and ``refresh_css`` re-parses the
        whole document, which is a sixth of a second — a visible stall for a
        switch. The class takes a frame.
        """
        self._scrollbars = bool(value)
        log = self._maybe_log()
        if log is not None:
            log.set_class(not self._scrollbars, "-no-scrollbar")

    # ── Writing ──────────────────────────────────────────────────────────

    def write(self, kind: str, text: str) -> None:
        """Add one block of conversation to the transcript, in its place.

        Whatever was being streamed into is closed first — the answer *and*
        the open block of workings. Closing only the answer left the workings
        open, so a line written in the middle of a turn — a compaction, most
        of all — was mounted below the drawer and every tool call after it
        went *into* the drawer, above the line: the compaction sat pinned to
        the foot of the chat while the turn carried on over its head. Now the
        next tool call or thought opens a new block below the line, which is
        where it happened. A block the turn opened and had not yet put
        anything in is dropped rather than left empty above the line.
        """
        self._seal_reply()
        self._seal_fold()
        widget = self._build(kind, text)
        self._entries.append((kind, text, widget))
        self._append(widget)

    def _build(self, kind: str, text: str):
        if kind in self.GUTTERED:
            entry = Entry(kind, text, self._palette_now(), name=self._name)
            entry.set_compact(getattr(self, "_compact", False))
            return entry
        return Static(
            self._plain_text(kind, text), classes=f"entry entry-{kind}"
        )

    def clear_transcript(self) -> None:
        self._entries.clear()
        self._reply = None
        self._said = ""
        self._fold = None
        self._pen = None
        self._history = None
        self._lead = None
        log = self._log()
        for child in list(log.children):
            child.remove()

    def restyle(self, palette) -> None:
        """Re-render every entry under a new skin's colours.

        A skin change has to reach the conversation already on screen, not
        just the chrome around it. Entries keep their kind and their text, so
        this is a re-render rather than a reconstruction.

        A *mode* change arrives the same way and has to reach further: the
        speaker marks, the fold markers and the composer's own prompt are all
        part of the skin, not decoration on top of one.
        """
        self._palette = palette
        for kind, text, widget in self._entries:
            if isinstance(widget, _Retired):
                # Rebuilt under whatever skin is in force when it returns.
                continue
            if isinstance(widget, (Entry, Fold)):
                widget.restyle(palette)
            else:
                widget.update(self._plain_text(kind, text))
        if self._history is not None:
            self._history.restyle()
        self._restyle_composer(palette)
        popup = self._maybe_one("#slash-popup", SlashPopup)
        if popup is not None:
            popup.restyle()
        bar = self._maybe_one("#approval-bar", ApprovalBar)
        if bar is not None:
            bar.restyle()

    def _restyle_composer(self, palette) -> None:
        """Put the input strip in the mode's own language.

        Two things: the mark in the gutter — a stencilled ``▶`` on the panel,
        a prompt chevron on the phosphor — and whether the cursor blinks. A
        blinking block cursor is the single most recognisable thing about a
        DOS prompt, and it is a real preference: it is also the thing that
        makes a terminal unusable for some readers, which is why it has a
        switch of its own rather than riding along with the mode.
        """
        is_dos = bool(getattr(palette, "dos", False))
        optics = dos.optics_of(palette)
        caret = self._maybe_one("#composer-caret", Static)
        if caret is not None:
            caret.update(
                Text(
                    dos.COMPOSER_CARET if is_dos else "▶",
                    style=f"bold {palette['primary']}",
                    no_wrap=True,
                )
            )
        composer = self._maybe_one("#composer", Composer)
        if composer is not None:
            composer.cursor_blink = bool(optics.block_cursor) if is_dos else True

    def _maybe_one(self, selector: str, kind: type):
        """A child of this pane, or None before it is mounted."""
        try:
            return self.query_one(selector, kind)
        except Exception:
            return None

    def set_compact(self, compact: bool) -> None:
        """Narrow the name gutter, here and for everything written later."""
        if compact == getattr(self, "_compact", False):
            return
        self._compact = compact
        log = self._maybe_log()
        if log is not None:
            log.set_class(compact, "-compact")
        for _kind, _text, widget in self._entries:
            if isinstance(widget, Entry):
                widget.set_compact(compact)

    def _maybe_log(self):
        try:
            return self._log()
        except Exception:
            return None

    @property
    def has_transcript(self) -> bool:
        """Whether the transcript is mounted — there is somewhere to write."""
        return self._maybe_log() is not None

    def set_kit(self, name: str) -> None:
        """Adopt an indicator set, here and in any fold already on screen."""
        self._kit_name = name
        if self._pen is not None:
            self._pen.set_kit(name)

    def _plain_text(self, kind: str, text: str) -> Text:
        """A console line that is not part of the conversation."""
        palette = self._palette_now()
        if kind == "head":
            return Text(text, style=f"bold {palette['accent']}")
        return Text(text, style=palette["dim"])

    # ── Streaming a reply ────────────────────────────────────────────────

    def begin_reply(self) -> None:
        """Open a reply block. Idempotent within one reply.

        Starting an answer closes the block of workings above it. Anything
        the model does *after* this — a tool it reaches for having read what
        it just said — belongs to a new block, mounted below the answer,
        which is where the reader will look for it.
        """
        if self._reply is not None:
            return
        self._seal_fold()
        widget = Entry("reply", "", self._palette_now(), live=True, name=self._name)
        widget.set_compact(getattr(self, "_compact", False))
        self._reply_index = len(self._entries)
        self._entries.append(("reply", "", widget))
        self._reply = widget
        self._append(widget)

    def append_reply(self, text: str) -> None:
        if self._reply is None:
            return
        self._said += text
        # Keep each entry's stored text in step with its widget so a later
        # restyle re-renders the whole reply, not the empty string it started
        # as. The entry holds its own text rather than sharing the turn's,
        # because a turn that goes answer, tool, answer has two of them and
        # the second must not be handed the first one's words.
        #
        # Found by the index ``begin_reply`` noted, checked by identity. A
        # scan for it walked the whole conversation on every streamed piece
        # — the longer the conversation, the slower the answer arrived.
        index = getattr(self, "_reply_index", -1)
        if not (0 <= index < len(self._entries) and self._entries[index][2] is self._reply):
            index = next(
                (i for i, entry in enumerate(self._entries) if entry[2] is self._reply),
                -1,
            )
            self._reply_index = index
        if index >= 0:
            kind, grown, widget = self._entries[index]
            grown += text
            self._entries[index] = (kind, grown, widget)
            self._reply.set_text(grown)
        self._follow()

    @property
    def reply_text(self) -> str:
        """Everything the model has said this turn, across every block of it.

        A turn that answers, runs a tool and answers again is streamed into
        two separate entries, and the caller reading this wants the answer,
        not its last paragraph.
        """
        return self._said

    # ── Copying out ──────────────────────────────────────────────────────

    #: How each speaker is introduced in a copied conversation. Words, not
    #: the gutter's glyphs: the clipboard goes to a mail, a ticket or another
    #: chat, none of which shares this console's alphabet. The reply's is the
    #: agent's name as the console letters it — see :meth:`copy_labels`.
    COPY_LABELS = {
        "user": "YOU", "reply": "CURIE", "error": "FAULT",
        "loop": "LOOP", "auto": "AUTO",
    }

    def copy_labels(self) -> dict:
        """:data:`COPY_LABELS`, with the reply named as the console names it."""
        if naming.is_default(self._name):
            return self.COPY_LABELS
        return {**self.COPY_LABELS, "reply": naming.stencil(self._name)}

    def set_name(self, name: str) -> None:
        """What the console calls the agent, on every reply on screen.

        A retired block is rebuilt with the name in force when it comes
        back, so only the mounted ones need telling.
        """
        self._name = naming.normalise_name(name)
        for _kind, _text, widget in self._entries:
            if isinstance(widget, Entry):
                widget.set_name(self._name)
        if self._reply is not None:
            self._reply.set_name(self._name)

    def transcript_text(self) -> str:
        """The chat window as plain text — what Ctrl+Shift+C copies.

        What is *in the window*, in order: every turn with its speaker, the
        console's own notes, and a block of workings when its drawer is open.
        A shut fold is one heading line on screen and nothing of what is
        inside it, so it contributes nothing here either — copying what the
        reader cannot see would paste screens of reasoning they never read.
        """
        blocks: list[str] = []
        pairs: list[str] = []
        labels = self.copy_labels()

        def close_pairs() -> None:
            if pairs:
                blocks.append("\n".join(pairs))
                pairs.clear()

        for kind, text, widget in self._entries:
            if kind == "kv":
                key, _, what = str(text or "").partition("\t")
                pairs.append(f"{key}  {what}".rstrip())
                continue
            close_pairs()
            if kind == "fold":
                if isinstance(widget, Fold) and not widget.collapsed:
                    blocks.append(widget.plain_text())
                elif isinstance(widget, _Retired) and not widget.collapsed:
                    blocks.append(fold_plain_text(widget.lines, widget.tools))
                continue
            body = str(text or "").strip()
            if not body:
                continue
            label = labels.get(kind)
            blocks.append(f"{label}: {body}" if label else body)
        close_pairs()
        return "\n\n".join(blocks)

    def message_count(self) -> int:
        """How many turns of conversation the window holds — asks and answers."""
        return sum(1 for kind, text, _w in self._entries
                   if kind in (*self.ASKS, "reply") and str(text or "").strip())

    def replies(self) -> list[str]:
        """Every reply on the bench, oldest first — what ``/copy N`` counts."""
        return [str(text) for kind, text, _w in self._entries
                if kind == "reply" and str(text or "").strip()]

    # ── Going back ───────────────────────────────────────────────────────

    def last_prompt(self) -> str | None:
        """The newest message to the model, as it appears in the transcript."""
        for kind, text, _widget in reversed(self._entries):
            if kind in self.ASKS:
                return text
        return None

    def drop_last_exchange(self) -> str | None:
        """Remove the newest user message and everything after it.

        Returns the prompt that was removed, so the caller can put it back in
        the composer or send it again. Everything after it goes too — the
        reply, the workings, any error — because those are answers to the
        question being taken away, and leaving them behind would make the
        transcript claim the agent said them unprompted.
        """
        cut = None
        for index in range(len(self._entries) - 1, -1, -1):
            if self._entries[index][0] in self.ASKS:
                cut = index
                break
        if cut is None:
            return None
        prompt = self._entries[cut][1]
        for _kind, _text, widget in self._entries[cut:]:
            self._remove_entry(widget)
        self._entries = self._entries[:cut]
        self._sync_history()
        self._sync_lead()
        # Every block of workings the removed turn opened went with it — they
        # are entries too, so the loop above already took them. What is left
        # is the pane's own handle on whichever one was still open.
        self._fold = None
        self._pen = None
        self._reply = None
        self._said = ""
        self._follow()
        return prompt

    @staticmethod
    def _remove_entry(widget) -> None:
        """Unmount one entry, and the row it lives in if it shares one.

        A fold is mounted beside its pen inside a row of their own; removing
        the fold alone would leave the row and a parked pen behind as a blank
        line with a flat trace on it.
        """
        if isinstance(widget, _Retired) or widget is None:
            # Off the screen already: there is no widget to take down.
            return
        target = widget
        if isinstance(widget, Fold):
            target = widget.parent or widget
        try:
            target.remove()
        except Exception:
            # A widget already gone (a fold dropped as empty when its block
            # was sealed) is the expected case, not a fault.
            pass

    # ── Keeping a long conversation fast ─────────────────────────────────

    def _mounted_indexes(self) -> list[int]:
        return [
            index for index, (_k, _t, widget) in enumerate(self._entries)
            if not isinstance(widget, _Retired)
        ]

    @property
    def retired_count(self) -> int:
        """How many of the oldest blocks are off the screen right now."""
        return sum(1 for _k, _t, w in self._entries if isinstance(w, _Retired))

    def _retire_oldest(self) -> None:
        """Take the oldest batch of blocks off the screen, if there are too many.

        Only while the reader is following the conversation's tail: taking
        blocks out from under someone reading them would move the text they
        are looking at. And never the block being written into.
        """
        log = self._maybe_log()
        if log is None or not log.following:
            return
        mounted = self._mounted_indexes()
        excess = len(mounted) - self.MOUNTED_BLOCKS
        if excess < self.BLOCK_BATCH:
            return
        retired = 0
        for index in mounted[: self.BLOCK_BATCH]:
            kind, text, widget = self._entries[index]
            if widget is self._reply or widget is self._fold:
                break
            self._entries[index] = (kind, text, _Retired.of(kind, widget))
            self._remove_entry(widget)
            retired += 1
        if retired:
            self._sync_history()

    def _sync_lead(self) -> None:
        """Keep the ``-lead`` class on whatever is first in the transcript.

        The history marker while there is one, otherwise the oldest block on
        screen. Kept by the pane from its own record rather than worked out
        by the stylesheet, because the stylesheet's way (``:first-of-type``)
        restyled the whole transcript on every mount.
        """
        lead = self._history
        if lead is None:
            lead = next(
                (self._top_of(widget) for _k, _t, widget in self._entries
                 if not isinstance(widget, _Retired)),
                None,
            )
        if lead is self._lead:
            return
        previous, self._lead = self._lead, lead
        if previous is not None:
            try:
                previous.remove_class("-lead")
            except Exception:
                pass
        if lead is not None:
            lead.add_class("-lead")

    def _sync_history(self) -> None:
        """Show, update or take away the line counting the earlier blocks."""
        log = self._maybe_log()
        if log is None:
            return
        count = self.retired_count
        if count and self._history is None:
            self._history = HistoryMarker(self._restore_earlier, classes="entry")
            log.mount(self._history, before=0)
        if self._history is not None:
            if count:
                self._history.set_count(count, min(count, self.BLOCK_BATCH))
            else:
                try:
                    self._history.remove()
                except Exception:
                    pass
                self._history = None
        self._sync_lead()

    def _restore_earlier(self) -> None:
        """Bring the newest batch of the blocks off the screen back above.

        The view is held where it was: what the reader was looking at stays
        under their eyes and the restored blocks appear above it, to be
        scrolled up into. Following is released for the same reason — the
        reader is reading history, not the tail.
        """
        log = self._maybe_log()
        retired = [
            index for index, (_k, _t, widget) in enumerate(self._entries)
            if isinstance(widget, _Retired)
        ]
        if log is None or not retired:
            return
        anchor = next(
            (self._top_of(widget) for _k, _t, widget in self._entries
             if not isinstance(widget, _Retired)),
            None,
        )
        tops: list = []
        folds: list = []
        for index in retired[-self.BLOCK_BATCH:]:
            kind, text, record = self._entries[index]
            widget, top = self._rebuild(kind, text, record)
            self._entries[index] = (kind, text, widget)
            tops.append(top)
            if isinstance(widget, Fold):
                folds.append(widget)
        before_height = log.virtual_size.height
        before_y = log.scroll_y
        log._pinned = False
        if anchor is not None and anchor.parent is log:
            log.mount_all(tops, before=anchor)
        else:
            log.mount_all(tops)
        palette = self._palette_now()
        for fold in folds:
            fold.restyle(palette)
        self._sync_history()

        def hold_place() -> None:
            grown = log.virtual_size.height - before_height
            log._programmatic = True
            try:
                log.scroll_to(y=before_y + max(0, grown), animate=False, immediate=True)
            finally:
                log._programmatic = False

        log.call_after_refresh(hold_place)

    @staticmethod
    def _top_of(widget):
        """The widget a block is mounted as: a fold lives in a row of its own."""
        if isinstance(widget, Fold):
            return widget.parent or widget
        return widget

    def _rebuild(self, kind: str, text: str, record: "_Retired"):
        """``(block, mounted widget)`` for a block coming back on screen."""
        if kind != "fold":
            widget = self._build(kind, text)
            return widget, widget
        fold = Fold(
            on_grow=self._follow,
            start_open=not record.collapsed,
            classes="fold",
        )
        fold._lines = [tuple(line) for line in record.lines]
        fold._tools = list(record.tools)
        fold._live = False
        pen = Pen(classes="pen")
        if self._kit_name:
            pen.set_kit(self._kit_name)
        row = Horizontal(fold, pen, classes="entry fold-row")
        return fold, row

    # ── The workings fold ────────────────────────────────────────────────

    def fold(self) -> Fold:
        """The block of workings currently open, opening one on first use.

        One per *block*, not one per turn. A turn is not
        workings-then-answer; it is however many rounds of the two the model
        needs, and each round's workings belong under the answer that
        prompted them. Keeping a single fold for the turn put every tool call
        a model made — including ones it decided on after reading its own
        first answer — into one drawer above that answer, which reads as the
        agent having done all of it up front and says nothing about what
        followed from what. :meth:`_seal_fold` closes the open block when an
        answer starts, so the next tool call opens a new one below it.

        The pen sits beside the heading rather than inside the fold, so the
        indicator is visible while the fold is shut — which is the whole
        point of it.
        """
        if self._fold is None:
            self._seal_reply()
            row = Horizontal(classes="entry fold-row")
            self._fold = Fold(
                on_grow=self._follow,
                start_open=self._workings_open,
                classes="fold",
            )
            self._pen = Pen(classes="pen")
            if self._kit_name:
                self._pen.set_kit(self._kit_name)
            # Into the entry list like everything else in the transcript, so
            # it takes its turn in the order, a rewind removes it, and a skin
            # change repaints it. Held outside the list, only the *open* fold
            # was ever reached by either.
            self._entries.append(("fold", "", self._fold))
            self._append(row)
            row.mount(self._fold)
            row.mount(self._pen)
            self._fold.restyle(self._palette_now())
        return self._fold

    def replay_workings(self, thought: str, tools: "Iterable[str]" = ()) -> None:
        """A stored turn's thinking and tool calls, back in a block of workings.

        What a conversation opened from the logbook — or reopened after a
        restart, or switched back to — shows where the live turn showed its
        fold: the same fold, shut or open as the THINKING switch says, filled
        at once. Consecutive stored steps (think, call a tool, think again)
        share one block, as they did live, until the reply they led to closes
        it; two runs of thinking in a row are kept apart by a blank line
        rather than run together.
        """
        tools = [name for name in tools if name]
        if not thought and not tools:
            return
        fold = self.fold()
        if thought:
            if fold._lines and fold._lines[-1][0] == "reasoning":
                fold.add_reasoning("\n\n")
            fold.add_reasoning(thought)
        for name in tools:
            fold.add_tool(name)

    @property
    def in_workings(self) -> bool:
        """Whether a block of workings is open right now.

        Asked by the console when a tool finishes, to know whether the turn
        is back in its workings or back in an answer. Read off the pane
        rather than tracked alongside it: the two would drift, and the pane
        is the one that decides.
        """
        return self._fold is not None

    def _seal_reply(self) -> None:
        """Close the streaming answer. What comes next goes below it.

        The counterpart to :meth:`_seal_fold`. Without it a turn that
        answered, ran a tool and answered again would append the second half
        of what it said to the entry *above* the tool call, so the transcript
        would show the tool running after words it had in fact produced
        before them.

        The finished reply is settled into a single piece of text: the widget
        per paragraph exists so a *growing* reply re-wraps only its last
        paragraph, and once nothing more will arrive those widgets are only
        so many more for every layout pass to walk.
        """
        reply, self._reply = self._reply, None
        if reply is not None:
            reply.settle()

    def _seal_fold(self) -> None:
        """Close the open block of workings. The next one starts fresh.

        A block that collected nothing is removed rather than left as an
        empty control the reader can open onto nothing. :meth:`start_thinking`
        opens one before anything is known to fill it, so a turn that starts
        thinking and then answers with neither a tool call nor a token of
        reasoning would otherwise leave an empty drawer above its answer.
        """
        fold, self._fold = self._fold, None
        pen, self._pen = self._pen, None
        if pen is not None:
            pen.stop()
        if fold is not None and fold.collected_nothing:
            self._forget(fold)
        elif fold is not None:
            # Closed: nothing more streams into it, so its widget per
            # paragraph is only cost from here on.
            fold.settle()

    def _forget(self, fold: Fold) -> None:
        """Unmount a fold and take it out of the transcript's record."""
        self._entries = [
            entry for entry in self._entries if entry[2] is not fold
        ]
        self._remove_entry(fold)
        self._sync_lead()

    def start_thinking(self, state: str = THINKING) -> None:
        self.fold()
        if self._pen is not None:
            self._pen.start(state)

    def stop_thinking(self) -> None:
        if self._pen is not None:
            self._pen.stop()

    def end_turn(self) -> None:
        """Close the streaming reply and whatever block of workings is open.

        Called once the turn is over, so :attr:`reply_text` has to be read
        before this and not after — it is the turn's answer, and the turn is
        what is ending.
        """
        self._seal_reply()
        self._said = ""
        self.stop_thinking()
        self._seal_fold()

    # ── Mouse ────────────────────────────────────────────────────────────

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        """Right-clicking anywhere on the bench pastes into the composer.

        The transcript is most of the pane, and it is where a reader's
        pointer already is — requiring them to hit the input strip first
        would make the gesture useless where it is most wanted.
        """
        if event.button != _RIGHT_BUTTON:
            return
        composer = self.query_one("#composer", Composer)
        text = _clipboard_text(self)
        event.prevent_default()
        event.stop()
        composer.focus()
        if text:
            composer.insert(text)

    # ── Fold expansion ───────────────────────────────────────────────────

    @on(Collapsible.Expanded)
    @on(Collapsible.Collapsed)
    def _fold_toggled(self, event) -> None:
        """Opening the workings must not push the newest line off the screen.

        A fold holds a whole turn's reasoning: expanding it can add several
        screens of content in one layout pass, all of it *above* the answer.
        Without this, a reader who opened the thinking to watch it arrive had
        to scroll down after every expansion — which is the one thing the
        fold was supposed to save them. Collapsing gets the same treatment
        for the same reason, in the other direction.
        """
        self._log().follow()

    # ── Layout ───────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Masthead("", id="masthead")
        log = Transcript(id="transcript")
        log.can_focus = True
        log.on_top = self._restore_earlier
        yield log
        with Vertical(id="composer-frame"):
            # Shut (and taking no rows) until a dangerous command is waiting.
            yield ApprovalBar(id="approval-bar")
            # An empty row, not a caption. The keys it used to name are on
            # the key line and in F1, and it repeated them above a prompt the
            # reader was already typing into. The row itself stays: without
            # it the input sits hard against the rule above it, which reads
            # as a rendering fault rather than as a composer.
            yield Static("", id="composer-gap")
            # Shut (and taking no rows) until a line starts with a slash.
            yield SlashPopup(id="slash-popup")
            with Horizontal(id="composer-row"):
                yield Static("▶", id="composer-caret")
                editor = Composer(id="composer", soft_wrap=True)
                editor.show_line_numbers = False
                yield editor

    @on(TextArea.Changed, "#composer")
    def _composer_changed(self, event: TextArea.Changed) -> None:
        """Open, narrow or shut the slash list as the line changes."""
        popup = self._maybe_one("#slash-popup", SlashPopup)
        if popup is None:
            return
        catalogue = getattr(self.app, "slash_catalogue", None)
        try:
            entries = catalogue() if callable(catalogue) else builtin_suggestions()
        except Exception:
            entries = builtin_suggestions()
        popup.show_for(event.text_area.text, entries)


def _ordinal(number: int) -> str:
    """``second``…``fifth`` in words, then ``6th``, ``21st``, ``22nd``, ``100th``."""
    words = {2: "second", 3: "third", 4: "fourth", 5: "fifth"}
    if number in words:
        return words[number]
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def vision_note(mode: str) -> str:
    """What the VISION block says the console is doing with images now."""
    if mode == "native":
        return (
            "On: a picture the model looks at — with vision_analyze, or an "
            "image file's path in your message — goes into the conversation "
            "itself, and the model sees it with its own eyes. Use a model "
            "that can see. Saved as agent.image_input_mode: native."
        )
    if mode == "text":
        return (
            "Off: the vision tool looks at images and the model is given its "
            "description in words. Saved as agent.image_input_mode: text."
        )
    return (
        "Off (auto): a model known to see gets images directly; any other is "
        "given the vision tool's description. Turn it on to send them "
        "directly whatever the model is listed as."
    )


def _app_palette(widget):
    """The console's palette, read off the app that owns this widget."""
    return widget.app.bench_palette


def _app_name(widget) -> str:
    """What the console calls the agent, read off the app — or the shipped
    name for a widget that is not mounted in one."""
    try:
        return naming.normalise_name(getattr(widget.app, "speaker_name", ""))
    except Exception:
        return naming.DEFAULT_NAME


def _is_dos(palette) -> bool:
    """Whether this palette was painted by the DOS mode."""
    return bool(getattr(palette, "dos", False))


def _palette(widget, token: str) -> str:
    try:
        return widget.app.bench_palette[token]
    except Exception:
        return ""


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"


class LogbookPane(Vertical):
    """Past conversations, one area at a time, most recently active first.

    The menu at the top picks the area: the conversations held on this
    machine (where the logbook opens), Telegram, scheduled runs, and every
    other platform or automated source the store holds — see
    :mod:`curie_cli.bench_ui.logbook`. Each entry carries its count, so an
    area with something new in it says so without being opened.

    Two things can be done with a row. Selecting it — Enter, or a click on a
    row already highlighted — loads that conversation onto the bench to carry
    on *in* it. DUPLICATE copies the highlighted one into a brand-new
    conversation and opens the copy instead, leaving the original exactly as
    it was: the way to try a different direction from a past point without
    writing over the record of the first.
    """

    BINDINGS = [
        # On the pane rather than the app: "d" is a letter, and the composer
        # owns letters. While the table has focus nothing else wants it.
        Binding("d", "duplicate", "Duplicate", show=False),
    ]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        #: The area on show. Chats until the reader picks another, and kept
        #: across every reload — a scheduled run landing must not throw the
        #: reader out of the area they chose.
        self._area = AREA_CHATS
        #: The areas the menu offers, with their counts, as last read.
        self._areas: list[Area] = logbook_areas({})
        #: The options the menu was last given, so a reload that changes no
        #: count does not rebuild it under the reader's pointer.
        self._menu_options: list[tuple[str, str]] = []

    def compose(self) -> ComposeResult:
        with Horizontal(id="logbook-head"):
            yield Static("LOGBOOK", classes="section-head", id="logbook-title")
            yield Select(
                [(area.menu_label, area.key) for area in self._areas],
                value=self._area,
                allow_blank=False,
                compact=True,
                # "d" is DUPLICATE, here as everywhere on the pane; a menu
                # that read letters as a search would swallow it.
                type_to_search=False,
                id="logbook-area",
            )
            yield Static("", id="logbook-area-note", classes="note")
        table = DataTable(id="logbook-table", cursor_type="row", zebra_stripes=False)
        yield table
        with Horizontal(id="logbook-actions"):
            yield PanelButton("OPEN", "logbook-open", id="logbook-open")
            yield PanelButton("DUPLICATE", "logbook-duplicate", id="logbook-duplicate")
            yield Static("", id="logbook-selected", classes="note")
        yield _note(
            "The menu beside LOGBOOK switches area — chats on this machine, "
            "Telegram, scheduled runs, and any other platform.  Select a row "
            "to load that conversation onto the bench and carry on in it.  "
            "DUPLICATE (or d) copies the highlighted one into a new chat and "
            "opens the copy — the original is left as it was.  Ctrl+R "
            "reloads this list."
        )

    def on_mount(self) -> None:
        self.reload()

    def action_duplicate(self) -> None:
        self.app.run_keyline_action("logbook-duplicate")

    @on(DataTable.RowHighlighted, "#logbook-table")
    def _row_highlighted(self, _event) -> None:
        self._describe_selection()

    def _describe_selection(self) -> None:
        """Name the row OPEN and DUPLICATE will act on, beside the buttons.

        A click on a row only *highlights* it — the second click selects —
        so a mouse reader choosing a row to copy is looking at a highlight,
        not a selection, and the readout is what confirms which one it is.
        """
        try:
            readout = self.query_one("#logbook-selected", Static)
            table = self.query_one("#logbook-table", DataTable)
            row = table.get_row_at(table.cursor_row)
        except Exception:
            return
        sid = str(row[-1]).strip()
        if not sid or sid == "—":
            readout.update("")
            return
        subject = str(row[3]).removeprefix("▶ ").strip()
        readout.update(
            Text(f"  ▸ {subject}  ·  {sid}", style=_palette(self, "dim"),
                 no_wrap=True, overflow="ellipsis")
        )

    @property
    def area(self) -> str:
        """The key of the area on show."""
        return self._area

    @property
    def areas(self) -> list[Area]:
        """The areas the menu offers, as last read."""
        return list(self._areas)

    def show_area(self, key: str) -> bool:
        """Switch to an area by key. Returns whether the menu offers it."""
        if find_area(self._areas, key) is None:
            return False
        if key != self._area:
            self._area = key
            self._refreshed()
        return True

    @on(Select.Changed, "#logbook-area")
    def _area_chosen(self, event: Select.Changed) -> None:
        value = event.value
        if value is Select.BLANK or not isinstance(value, str):
            return
        if value == self._area:
            return
        self._area = value
        self._refreshed()
        try:
            self.query_one("#logbook-table", DataTable).focus()
        except Exception:
            pass

    def _refreshed(self) -> None:
        """Re-read through the console, which also puts the bench's ▶ back."""
        reload = getattr(self.app, "_reload_logbook", None)
        if callable(reload):
            reload()
        else:
            self.reload()

    def _sync_menu(self) -> None:
        """Give the menu the areas just read, keeping the reader's choice."""
        try:
            menu = self.query_one("#logbook-area", Select)
            note = self.query_one("#logbook-area-note", Static)
        except Exception:
            return
        options = [(area.menu_label, area.key) for area in self._areas]
        if options != self._menu_options or menu.value != self._area:
            # ``set_options`` resets the selection, and a reset is a change:
            # left to post, it would re-enter the reload this is part of.
            with menu.prevent(Select.Changed):
                if options != self._menu_options:
                    menu.set_options(options)
                if menu.value != self._area:
                    menu.value = self._area
                else:
                    # The same area under a new label — its count moved. The
                    # value is unchanged, so its watcher would not run and the
                    # shut menu would go on showing the old count.
                    menu.mutate_reactive(Select.value)
            self._menu_options = options
        area = find_area(self._areas, self._area)
        note.update(
            Text(f"  {area.description}" if area else "", style=_palette(self, "dim"),
                 no_wrap=True, overflow="ellipsis")
        )

    def reload(self) -> None:
        """Re-read the session store into the menu and the table.

        Called on mount and after a turn, because a conversation started on
        the bench appears in this list only once it has been written, and the
        pane is often already mounted by then.
        """
        self._areas = logbook_areas(_session_counts())
        area = find_area(self._areas, self._area)
        if area is None:
            # The area the reader was in has emptied out of the store (an
            # archive, a prune). Back to the chats rather than a blank table.
            self._area = AREA_CHATS
            area = find_area(self._areas, AREA_CHATS)
        self._sync_menu()
        table = self.query_one("#logbook-table", DataTable)
        selected = self.selected_session_id()
        table.clear(columns=True)
        table.add_columns(*LOGBOOK_COLUMNS)
        rows = _read_sessions(sources=area.sources if area else None)
        for row in rows:
            table.add_row(*row, key=row[-1])
        if not rows:
            where = area.label if area is not None else "the logbook"
            table.add_row(
                "—", "—", "—",
                "no conversations recorded yet" if self._area == AREA_CHATS
                else f"nothing in {where} yet",
                "—",
            )
            self._describe_selection()
            return
        if selected is not None:
            self.highlight(selected)
        self._describe_selection()

    def highlight(self, session_id: str) -> bool:
        """Put the cursor on one conversation's row. Returns whether it is listed."""
        table = self.query_one("#logbook-table", DataTable)
        for index in range(table.row_count):
            try:
                row = table.get_row_at(index)
            except Exception:
                continue
            if str(row[-1]).strip() == session_id:
                table.move_cursor(row=index)
                return True
        return False

    def selected_session_id(self) -> str | None:
        """The id under the cursor, or None when the table has no real rows."""
        table = self.query_one("#logbook-table", DataTable)
        try:
            row = table.get_row_at(table.cursor_row)
        except Exception:
            return None
        sid = str(row[-1]).strip()
        return sid if sid and sid != "—" else None

    def mark_active(self, session_id: str) -> None:
        """Flag which row is the conversation currently on the bench."""
        table = self.query_one("#logbook-table", DataTable)
        for index in range(table.row_count):
            try:
                row = table.get_row_at(index)
            except Exception:
                continue
            subject = str(row[3])
            plain = subject.removeprefix("▶ ").strip()
            table.update_cell_at(
                (index, 3),
                ("▶ " if str(row[-1]).strip() == session_id else "") + plain,
            )


class InstrumentsPane(Vertical):
    """Which model is wired up, and where the requests go."""

    def compose(self) -> ComposeResult:
        yield _head("INSTRUMENTS — model and route")
        table = DataTable(id="instrument-table", cursor_type="row")
        yield table
        yield _note(
            "Change any of this with:  curie model   ·   curie fallback   ·   curie moa"
        )

    def on_mount(self) -> None:
        table = self.query_one("#instrument-table", DataTable)
        table.add_columns("SETTING", "VALUE")
        self.reload()

    def reload(self) -> None:
        """Re-read what the install is wired to — after a model swap, most of
        all, when the table would otherwise go on naming the model left."""
        try:
            table = self.query_one("#instrument-table", DataTable)
        except Exception:
            return
        table.clear()
        for name, value in _read_runtime_settings():
            table.add_row(name, value)


class SupplyPane(Vertical):
    """Toolsets, skills and plugins — what the bench has to work with."""

    def compose(self) -> ComposeResult:
        yield _head("SUPPLY — toolsets, skills, plugins")
        table = DataTable(id="supply-table", cursor_type="row")
        yield table
        yield _note("Manage with:  curie tools   ·   curie skills   ·   curie plugins")

    def on_mount(self) -> None:
        table = self.query_one("#supply-table", DataTable)
        table.add_columns("KIND", "NAME", "STATE")
        rows = list(_read_supply())
        for row in rows:
            table.add_row(*row)
        if not rows:
            table.add_row("—", "nothing enumerable from here", "—")


class PanelPane(VerticalScroll):
    """Appearance and voice: display mode, skin, indicator set, microphone.

    Everything on this pane is the same kind of decision — how the console
    looks and how it talks — so they belong on one page rather than scattered
    behind four keys. It scrolls, because on a short window four tables and
    two sets of switches will not fit and the alternative is hiding one of
    them.

    The display block is first because it is the widest decision on the page:
    the mode decides what the console *is*, and the skin below it decides what
    colour the bench mode paints with. A reader who turns the DOS mode on and
    then wonders why the skin table stopped doing anything has been misled by
    the ordering, so the ordering says which contains which — and the note
    under the skin table says it in words while the mode is on.

    Straight after it comes the agent block — MODEL, THINKING, NAME — the
    settings that change the agent rather than the console's looks; see
    :mod:`curie_cli.bench_ui.agent_controls`, which owns what they say.
    """

    #: The THINKING block's one switch. The four effort buttons beside it are
    #: :data:`~curie_cli.bench_ui.settings.REASONING_LEVELS`.
    THINKING_ROWS = (
        ("preserve-thinking", "PRESERVE",
         "keep earlier turns' thinking in the model's context"),
    )

    #: Rows in the switch block, in order: (id, label, what it does).
    SWITCH_ROWS = (
        ("voice-listen", "MICROPHONE", "dictate into the composer"),
        ("voice-speak", "SPEAKER", "read replies aloud"),
    )

    #: The display block's switches. The two under the mode are its own
    #: settings and read as sub-settings of it, which is what the wording of
    #: their descriptions has to carry — Textual has no indentation here.
    DISPLAY_ROWS = (
        ("dos-mode", "DOS MODE", "draw this console as a phosphor terminal"),
        ("dos-scanlines", "SCANLINES", "· a dark line between every raster line"),
        ("dos-cursor", "BLOCK CURSOR", "· the composer's cursor blinks"),
    )

    #: The chat window's own switches. A block of their own rather than three
    #: more rows under DISPLAY: those are the DOS mode and its two
    #: sub-settings, and a reader who never turns that mode on would have had
    #: to read past it to find the two settings that apply to them either way.
    READING_ROWS = (
        ("workings-open", "WORKING", "open the WORKING folds — thinking, tool calls — by default"),
        ("scrollbars", "SCROLL BARS", "show the chat window's scroll bar"),
    )

    #: What the chat window shows when a scheduled task starts. A block of
    #: its own, beside READING: it changes what the window *shows*, but it
    #: does so by itself, and a switch that moves the reader's view has to
    #: say so where it is thrown.
    SCHEDULE_VIEW_ROWS = (
        ("view-schedule", "SCHEDULE VIEW",
         "show a scheduled task's run here, live, as it starts"),
    )

    #: How the model sees an image — the picture itself in the conversation,
    #: or the vision tool's description of it. A block of its own: it changes
    #: what reaches the model, not how the console looks.
    VISION_ROWS = (
        ("vision-direct", "DIRECT IMAGES",
         "send images straight into the chat for the model to see"),
    )

    #: Loop Detect's switches: the feature itself, then where else it
    #: watches — a sub-switch, worded as one, like the DOS mode's. Its dials
    #: follow — see :data:`LOOP_DIALS`.
    LOOP_ROWS = (
        ("loop-detect", "LOOP DETECT", "stop a looping reply, then send it on"),
        ("loop-scheduled", "SCHEDULED", "· watch scheduled tasks' runs as well"),
    )

    #: Loop Detect's dials: (dial id, label). Each has ◄ ► and a readout,
    #: like the chatter's; the ids are the ones its controls' actions carry.
    LOOP_DIALS = (
        ("repeats", "REPEATS"),
        ("words", "MIN WORDS"),
        ("resumes", "RESUMES"),
    )

    #: Loop Detect's other half, under a switch of its own: a reply stuck
    #: counting rather than repeating. NUMBERS is its dial.
    NUMBER_ROWS = (
        ("loop-number-leaks", "NUMBER LEAKS", "· stop a reply stuck counting"),
        ("loop-any-step", "ANY STEP", "· uneven steps count as well"),
    )
    NUMBER_DIALS = (("numbers", "NUMBERS"),)

    #: What the agent may do without asking. Its own block, beside nothing
    #: else, because these are the two switches on the page that change what
    #: the agent can *do* rather than how the console looks.
    ACCESS_ROWS = (
        ("access-unlock", "UNLOCK", "dangerous commands run without asking (/unlock)"),
        ("access-sudo", "SUDO UNLOCK", "hand the stored password to sudo"),
    )

    #: The chatter's switches: the voice itself, then where it goes and
    #: which kinds of work it voices.
    CHATTER_ROWS = (
        ("chatter", "CHATTER", "an Animal Crossing–style babble while replies stream"),
        ("chatter-board", "BOARD SPEAKER", "· beep through the PC speaker, not the sound card"),
        ("chatter-thinking", "THINKING", "· murmur the thinking while its WORKING fold is open"),
        ("chatter-tools", "TOOLS", "· chirp as tools start and finish"),
    )

    #: The chatter's dials: (setting, label). Each has ◄ ► and a readout.
    CHATTER_DIALS = (
        ("pitch", "TONE"),
        ("volume", "VOLUME"),
        ("speed", "SPEED"),
        ("wobble", "WOBBLE"),
    )

    #: The instrument stack's own switches.
    METER_ROWS = (
        ("resource-monitor", "RESOURCES", "CPU, memory and GPUs under the elapsed tape"),
    )

    #: Whether the font list is waiting to be read. It is read when the pane
    #: is first looked at rather than when it is built, because reading it
    #: opens every font on the machine for the name inside it.
    fonts_stale = True

    def compose(self) -> ComposeResult:
        yield _head("DISPLAY — the console's skin")
        with Vertical(id="display-switches"):
            for switch_id, label, blurb in self.DISPLAY_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield DataTable(id="phosphor-table", cursor_type="row")
        with Horizontal(id="display-controls"):
            yield PanelButton("◄ DIMMER", "dos-glow-down", id="glow-down")
            yield PanelButton("BRIGHTER ►", "dos-glow-up", id="glow-up")
            yield Static("", id="display-readout", classes="note")
        yield PhosphorPreview(id="phosphor-preview")
        yield Static("", id="display-note", classes="note")

        # The agent block: which model answers, how it thinks, what it is
        # called. Straight after DISPLAY — which stays first, the switch the
        # page opens on — because these change what every turn *is*, where
        # everything below them changes how the console looks.
        yield _head("MODEL — which model answers")
        yield DataTable(id="model-table", cursor_type="row")
        with Horizontal(id="model-controls"):
            yield PanelButton("RELOAD", "model-reload", id="model-reload")
            yield Static("", id="model-readout", classes="note")
        yield Static("", id="model-note", classes="note")

        yield _head("THINKING — reasoning effort, preserved thinking")
        with Horizontal(id="reasoning-row"):
            yield Static("EFFORT", id="reasoning-label")
            for level, label in REASONING_LEVELS:
                yield PanelButton(label, f"reasoning-{level}", id=f"reasoning-{level}")
        yield Static("", id="reasoning-readout", classes="note")
        with Vertical(id="thinking-switches"):
            for switch_id, label, blurb in self.THINKING_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield Static("", id="thinking-note", classes="note")

        yield _head("NAME — what this console calls the agent")
        with Horizontal(id="name-controls"):
            yield Static("NAME", id="name-label")
            yield Input(
                placeholder="type a name, then Enter or SET",
                max_length=naming.MAX_NAME,
                id="name-input",
            )
            yield PanelButton("SET", "name-set", id="name-set")
            yield PanelButton("RESET", "name-reset", id="name-reset")
        yield Static("", id="name-note", classes="note")

        yield _head("READING — the chat window")
        with Vertical(id="reading-switches"):
            for switch_id, label, blurb in self.READING_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield Static("", id="reading-note", classes="note")

        yield _head("SCHEDULE VIEW — scheduled runs in the chat window")
        with Vertical(id="schedule-view-switches"):
            for switch_id, label, blurb in self.SCHEDULE_VIEW_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield Static("", id="schedule-view-note", classes="note")

        yield _head("VISION — how the model sees images")
        with Vertical(id="vision-switches"):
            for switch_id, label, blurb in self.VISION_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield Static("", id="vision-note", classes="note")

        yield _head("LOOP DETECT — a reply that gets stuck")
        for switches, rows, dials in (
            ("loop-switches", self.LOOP_ROWS, self.LOOP_DIALS),
            ("number-switches", self.NUMBER_ROWS, self.NUMBER_DIALS),
        ):
            with Vertical(id=switches):
                for switch_id, label, blurb in rows:
                    yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
            for dial, label in dials:
                with Horizontal(classes="loop-dial"):
                    yield Static(label, classes="loop-label")
                    yield PanelButton("◄", f"loop-{dial}-down", id=f"loop-{dial}-down")
                    yield PanelButton("►", f"loop-{dial}-up", id=f"loop-{dial}-up")
                    yield Static("", id=f"loop-{dial}-readout", classes="note loop-readout")
        yield Static("", id="loop-note", classes="note")

        yield _head("ACCESS — approvals and sudo")
        with Vertical(id="access-switches"):
            for switch_id, label, blurb in self.ACCESS_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        with Horizontal(id="sudo-controls"):
            yield Static("SUDO PASSWORD", id="sudo-label")
            yield Input(
                password=True,
                placeholder="type it, then Enter or STORE",
                id="sudo-password",
            )
            yield PanelButton("STORE", "sudo-store", id="sudo-store")
            yield PanelButton("FORGET", "sudo-forget", id="sudo-forget")
            yield PanelButton("TEST", "sudo-test", id="sudo-test")
        yield Static("", id="access-note", classes="note")

        yield _head("METERS — the instrument stack (F8)")
        with Vertical(id="meter-switches"):
            for switch_id, label, blurb in self.METER_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        # The styles beside a live preview of whichever one the cursor is on:
        # moving down the table shows each style drawing this machine, and
        # selecting one puts it on the monitor in the stack. The preview reads
        # the console's own sampler, so the two never read the machine twice.
        with Horizontal(id="monitor-style-row"):
            yield DataTable(id="monitor-style-table", cursor_type="row")
            yield ResourceMonitor(
                sampler=getattr(self.app, "resource_sampler", None),
                style=read_settings().resource_style,
                preview=True,
                id="monitor-preview",
            )
        yield _note(
            "Select a style to draw the resource monitor with — the preview "
            "follows the cursor, live.  Saved as ui.resource_style."
        )

        yield _head("FONT — the console's display lettering")
        yield DataTable(id="font-table", cursor_type="row")
        with Horizontal(id="font-controls"):
            yield PanelButton("◄ SHORTER", "typeface-shorter", id="plate-shorter")
            yield PanelButton("TALLER ►", "typeface-taller", id="plate-taller")
            yield PanelButton("RESCAN", "typeface-rescan", id="font-rescan")
            yield Static("", id="font-readout", classes="note")
        yield FontPreview(id="font-preview")
        yield Static("", id="font-note", classes="note")

        yield _head("PANEL — appearance")
        yield DataTable(id="panel-table", cursor_type="row")
        yield _note(
            "Select a skin to apply it here and everywhere else.  "
            "Or:  curie skin <name>"
        )

        yield _head("INDICATORS — the panel's moving figures")
        yield DataTable(id="indicator-table", cursor_type="row")
        yield Static("", id="indicator-preview-title", classes="note")
        yield KitPreview(id="indicator-preview")
        yield _note(
            "Select a set to change every animated indicator in the console.  "
            "Each one draws all of the states above; the preview is live."
        )

        yield _head("VOICE — dictation and speech")
        with Vertical(id="voice-switches"):
            for switch_id, label, blurb in self.SWITCH_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield Static("", id="voice-state", classes="note")
        yield DataTable(id="voice-table", cursor_type="row")
        with Horizontal(id="voice-actions"):
            yield PanelButton("REFRESH VOICES", "voice-refresh", id="voice-refresh")
            yield Static("", id="voice-count", classes="note")
        yield Static("", id="voice-folder", classes="note")
        yield _note(
            "Select a voice to use it for spoken replies — that also makes "
            "Piper the TTS provider, since the folder is Piper's.  "
            "Drop a .onnx model (and its .onnx.json) in the folder and press "
            "REFRESH to pick it up without restarting."
        )

        yield _head("CHATTER — an Animal Crossing–style voice")
        with Vertical(id="chatter-switches"):
            for switch_id, label, blurb in self.CHATTER_ROWS:
                yield ToggleSwitch(switch_id, label, blurb, id=f"switch-{switch_id}")
        yield DataTable(id="chatter-table", cursor_type="row")
        for setting, label in self.CHATTER_DIALS:
            if setting == "speed":
                # Directly above the dial it overrides, so the two are read
                # together: while it is on, SPEED is not what sets the pace.
                yield ToggleSwitch(
                    "chatter-match",
                    "MATCH STREAM",
                    "· speak at the pace the reply streams — overrides SPEED",
                    id="switch-chatter-match",
                    classes="chatter-match",
                )
            with Horizontal(classes="chatter-dial"):
                yield Static(label, classes="chatter-label")
                yield PanelButton("◄", f"chatter-{setting}-down", id=f"chatter-{setting}-down")
                yield PanelButton("►", f"chatter-{setting}-up", id=f"chatter-{setting}-up")
                yield Static("", id=f"chatter-{setting}-readout", classes="note chatter-readout")
        # Below every other chatter setting: the long waits, voiced or not.
        yield ToggleSwitch(
            "chatter-writing",
            "WRITING",
            "· voice a tool call being written (write_file) and \"waiting on <model>…\"",
            id="switch-chatter-writing",
        )
        with Horizontal(id="chatter-actions"):
            yield PanelButton("TEST", "chatter-test", id="chatter-test")
            yield PanelButton("HUSH", "chatter-hush", id="chatter-hush")
        yield Static("", id="chatter-note", classes="note")

    def on_mount(self) -> None:
        models = self.query_one("#model-table", DataTable)
        models.add_columns("MODEL", "PROVIDER", "FROM", "WHERE")

        tubes = self.query_one("#phosphor-table", DataTable)
        tubes.add_columns("PHOSPHOR", "TUBE", "WHAT IT IS LIKE")

        skins = self.query_one("#panel-table", DataTable)
        skins.add_columns("SKIN", "SOURCE", "DESCRIPTION")
        for row in _read_skins():
            skins.add_row(*row)

        kits = self.query_one("#indicator-table", DataTable)
        kits.add_columns("SET", "TITLE", "SAMPLE", "WHAT IT DRAWS")
        self.reload_kits()

        fonts = self.query_one("#font-table", DataTable)
        fonts.add_columns("FONT", "WHERE IT IS")
        self.reload_fonts()

        voices = self.query_one("#chatter-table", DataTable)
        voices.add_columns("VOICE", "PITCH", "WHAT IT IS LIKE")

        styles = self.query_one("#monitor-style-table", DataTable)
        styles.add_columns("STYLE", "WHAT MOVES WITH WHAT")
        self.reload_monitor_styles()

        settings = read_settings()
        self.reload_display(settings)
        # Drawn now, with the rest of the pane, rather than a frame later
        # when the console first syncs it: the note is several lines, and
        # arriving late it would push everything under it down — under a
        # reader, or a scroll, already aimed at something below.
        self.refresh_schedule_view(
            settings.schedule_view, schedule_view_note(settings.schedule_view)
        )
        self.reload_voices()
        self.refresh_switches()

    # ── The agent: model, thinking, name ─────────────────────────────────
    #
    # These only draw. What is listed, what is in force and what the notes
    # say are worked out by the console (curie_cli.bench_ui.agent_controls),
    # which owns the agent the block describes.

    def refresh_models(self, rows, active: int, readout: str, note) -> None:
        """Redraw the MODEL list: ``rows`` are (model, provider, from, where).

        The row in force is marked; the cursor is left where the reader put
        it, so a redraw while they work down the list does not lose their
        place — and starts on the model in force the first time.

        Rebuilt only when what it lists has changed. The list is redrawn
        whenever the agent or the config might have moved — the agent coming
        up, the pane being shown, another window's write — and rebuilding an
        unchanged table on each of those would reset the reader's place and
        nudge the page under the pointer for nothing.
        """
        try:
            table = self.query_one("#model-table", DataTable)
        except Exception:
            return
        drawn = (tuple(tuple(row) for row in rows), active)
        if drawn != getattr(self, "_models_drawn", None):
            self._models_drawn = drawn
            cursor = table.cursor_row if table.row_count else -1
            table.clear()
            for index, (model, provider, source, where) in enumerate(rows):
                marker = "▶ " if index == active else "  "
                table.add_row(marker + model, provider, source, where)
            if not rows:
                table.add_row("—", "—", "—", "no model configured — set one with `curie model`")
            if not 0 <= cursor < table.row_count:
                cursor = active if active >= 0 else 0
            try:
                # Not scrolled into view: the table is high on a long page the
                # reader may be anywhere down, and a redraw must not move them.
                table.move_cursor(row=cursor, scroll=False)
            except Exception:
                pass
        dim = _palette(self, "dim")
        try:
            self.query_one("#model-readout", Static).update(Text(f"  {readout}", style=dim))
            self.query_one("#model-note", Static).update(
                Text("\n".join(f"  {line}" for line in note), style=dim)
            )
        except Exception:
            pass

    def refresh_thinking(self, level: str, preserve: bool, readout: str, note) -> None:
        """Mark the effort in force, throw PRESERVE, and say what they do."""
        for each, _label in REASONING_LEVELS:
            try:
                button = self.query_one(f"#reasoning-{each}", PanelButton)
            except Exception:
                return
            button.set_chosen(each == level)
        try:
            self.query_one("#switch-preserve-thinking", ToggleSwitch).set_on(preserve)
        except Exception:
            return
        dim = _palette(self, "dim")
        try:
            self.query_one("#reasoning-readout", Static).update(Text(f"  {readout}", style=dim))
            self.query_one("#thinking-note", Static).update(
                Text("\n".join(f"  {line}" for line in note), style=dim)
            )
        except Exception:
            pass

    def refresh_name(self, name: str, note) -> None:
        """Show the name in force — in the field's placeholder, never typed
        into it, so a reader's half-typed name is not overwritten."""
        try:
            field = self.query_one("#name-input", Input)
            field.placeholder = f"now: {name} — type a new one, then Enter or SET"
            self.query_one("#name-note", Static).update(
                Text("\n".join(f"  {line}" for line in note), style=_palette(self, "dim"))
            )
        except Exception:
            pass

    def refresh_schedule_view(self, on: bool, note) -> None:
        """Throw the SCHEDULE VIEW switch to where the console has it."""
        try:
            self.query_one("#switch-view-schedule", ToggleSwitch).set_on(on)
            self.query_one("#schedule-view-note", Static).update(
                Text("\n".join(f"  {line}" for line in note), style=_palette(self, "dim"))
            )
        except Exception:
            # Asked before the pane has finished mounting.
            pass

    def refresh_name_samples(self) -> None:
        """Redraw the two previews that letter the agent's name."""
        for selector, kind in (("#font-preview", FontPreview), ("#phosphor-preview", PhosphorPreview)):
            try:
                widget = self.query_one(selector, kind)
            except Exception:
                continue
            widget.refresh(layout=True)

    # ── The display mode ─────────────────────────────────────────────────

    def reload_display(self, settings=None) -> None:
        """Redraw the whole display block from the settings in force.

        One method rather than one per control, because every one of them
        changes what the others say: turning the mode off greys the tube
        table's meaning, changing the tube redraws the brightness preview, and
        the brightness readout names a step of a scale the preview is
        showing. Redrawing the block is cheaper than keeping five widgets in
        agreement with each other.
        """
        settings = settings if settings is not None else read_settings()
        dim = _palette(self, "dim")

        table = self.query_one("#phosphor-table", DataTable)
        table.clear()
        for name, title, blurb in dos.phosphor_catalogue():
            marker = "▶ " if name == settings.dos_phosphor else "  "
            table.add_row(marker + name, title, blurb)

        self.query_one("#display-readout", Static).update(
            Text(
                f"  GLOW {dos.glow_label(settings.dos_glow)}  "
                f"{dos.glow_bar(settings.dos_glow)}  "
                f"{settings.dos_glow}/{dos.GLOW_MAX}",
                style=dim,
            )
        )

        preview = self.query_one("#phosphor-preview", PhosphorPreview)
        preview.set_tube(
            settings.dos_phosphor, settings.dos_glow, settings.dos_scanlines
        )

        self.query_one("#display-note", Static).update(
            Text(
                "  The DOS mode paints this console only — the skin below it "
                "still dresses the CLI and the TUI, and takes this console "
                "back when the mode is off.\n"
                "  Every setting here is written to config.yaml as ui.skin_mode "
                "and ui.dos.*, so the console opens the way you left it.",
                style=dim,
            )
        )

    def refresh_display_switches(self, settings=None) -> None:
        """Put the display and reading switches where the settings say."""
        settings = settings if settings is not None else read_settings()
        for switch_id, state in (
            ("dos-mode", settings.dos_mode),
            ("dos-scanlines", settings.dos_scanlines),
            ("dos-cursor", settings.dos_block_cursor),
            ("workings-open", settings.workings_open),
            ("scrollbars", settings.scrollbars),
            ("vision-direct", settings.direct_images),
            ("resource-monitor", settings.resource_monitor),
        ):
            try:
                self.query_one(f"#switch-{switch_id}", ToggleSwitch).set_on(state)
            except Exception:
                # Queried before the pane has finished mounting.
                return
        try:
            note = self.query_one("#reading-note", Static)
            vision = self.query_one("#vision-note", Static)
        except Exception:
            return
        note.update(
            Text(
                "  Both are written to config.yaml as ui.workings_open and "
                "ui.scrollbars, so the console opens the way you left it.",
                style=_palette(self, "dim"),
            )
        )
        vision.update(
            Text(f"  {vision_note(settings.image_input_mode)}", style=_palette(self, "dim"))
        )

    # ── Loop Detect ──────────────────────────────────────────────────────

    def refresh_loop(self, settings) -> None:
        """Put the LOOP DETECT block where the console's settings are."""
        try:
            for switch_id, state in (
                ("loop-detect", settings.enabled),
                ("loop-scheduled", settings.scheduled),
                ("loop-number-leaks", settings.number_leaks),
                ("loop-any-step", settings.any_step),
            ):
                self.query_one(f"#switch-{switch_id}", ToggleSwitch).set_on(state)
        except Exception:
            # Asked before the pane has finished mounting.
            return
        dim = _palette(self, "dim")
        ordinal = _ordinal(settings.repeats)
        # One line each, beside the buttons — short enough for a narrow pane.
        readouts = {
            "repeats": f"{settings.repeats} · the {ordinal} time round stops it",
            "words": f"{settings.min_words} · shorter lines never count",
            "resumes": (
                "0 · stops only, sends nothing"
                if settings.resumes == 0
                else f"{settings.resumes} · up to "
                + ("once" if settings.resumes == 1 else f"{settings.resumes} times")
                + " after each message"
            ),
            "numbers": f"{settings.max_numbers:,} · in a row are let through",
        }
        for dial, text in readouts.items():
            try:
                self.query_one(f"#loop-{dial}-readout", Static).update(
                    Text(f"  {text}", style=dim)
                )
            except Exception:
                continue
        if settings.enabled:
            where = (
                "this chat and scheduled tasks' runs"
                if settings.scheduled
                else "this chat (scheduled tasks' runs are left alone)"
            )
            state = (
                f"On, for {where} — the thinking and the answer are watched as "
                "they stream. When one passage comes round REPEATS times in a "
                "response, the turn is stopped as Ctrl+C would stop it and, "
                "once it has fully stopped, the model is sent:"
            )
        else:
            state = (
                "Off — nothing is watched and nothing is sent; replies stream "
                "exactly as they always have. When on, a looping turn is "
                "stopped and the model is sent:"
            )
        lines = [
            state,
            f"“{settings.message}”",
            "Only whole lines of at least MIN WORDS count, word for word — "
            "code, tables and short lines never do — and each response is "
            "counted on its own, so a tool call starts the count again.",
            "NUMBER LEAKS: a count that moves by the same step, with nothing "
            "new between the numbers, is stopped once it runs past NUMBERS. "
            "It shares RESUMES, and the model is sent:"
            if settings.number_leaks
            else "NUMBER LEAKS is off — a reply may count for as long as it "
            "likes. When on, one that runs past NUMBERS is stopped and the "
            "model is sent:",
            f"“{settings.number_message}”",
            "SCHEDULED covers the runs the gateway fires and turns typed into "
            "a task's window; a run that loops more often than RESUMES allows "
            "is ended and reported as failed. Nothing is watched there while "
            "LOOP DETECT itself is off.",
            "Saved to config.yaml under ui.loop_detect; the messages are "
            "ui.loop_detect.message and ui.loop_detect.number_message.",
        ]
        try:
            self.query_one("#loop-note", Static).update(
                Text("\n".join(f"  {line}" for line in lines), style=dim)
            )
        except Exception:
            pass

    # ── Access ───────────────────────────────────────────────────────────

    def refresh_access(
        self, unlock: bool, sudo_unlock: bool, stored: bool, note: str = ""
    ) -> None:
        """Put the ACCESS block where the console currently is.

        The password field never shows the password — not even masked to its
        length: the placeholder says whether one is stored, and the field
        stays empty until the reader types a new one.
        """
        for switch_id, state in (
            ("access-unlock", unlock),
            ("access-sudo", sudo_unlock),
        ):
            try:
                self.query_one(f"#switch-{switch_id}", ToggleSwitch).set_on(state)
            except Exception:
                return
        try:
            field = self.query_one("#sudo-password", Input)
            field.placeholder = (
                "stored ✓ — type a new one to replace it"
                if stored
                else "type it, then Enter or STORE"
            )
            self.query_one("#access-note", Static).update(
                Text(
                    "\n".join(f"  {line}" for line in note.splitlines())
                    + "\n  The password is kept in .env as CURIE_UI_SUDO_PASSWORD, "
                    "never in config.yaml, and is handed to sudo only by this "
                    "console. TEST asks this machine's sudo whether it takes it.",
                    style=_palette(self, "dim"),
                )
            )
        except Exception:
            pass

    # ── Chatter ──────────────────────────────────────────────────────────

    def refresh_chatter(self, settings, output: "tuple[bool, str]" = (True, ""),
                        failure: str = "") -> None:
        """Put the CHATTER block where the console's chatter currently is.

        ``output`` is what it would sound through, as
        :func:`curie_cli.bench_ui.speakers.describe_output` says, and
        ``failure`` why it fell silent on its own, if it did.
        """
        from curie_cli.bench_ui.chatter import (
            VARIANTS,
            VOICES,
            get_voice,
            syllable_seconds,
        )

        try:
            for switch_id, state in (
                ("chatter", settings.enabled),
                ("chatter-board", settings.board_speaker),
                ("chatter-thinking", settings.thinking),
                ("chatter-tools", settings.tools),
                ("chatter-match", settings.match_stream),
                ("chatter-writing", settings.writing),
            ):
                self.query_one(f"#switch-{switch_id}", ToggleSwitch).set_on(state)
            table = self.query_one("#chatter-table", DataTable)
        except Exception:
            # Asked before the pane has finished mounting.
            return
        dim = _palette(self, "dim")
        table.clear()
        for voice in VOICES.values():
            marker = "▶ " if voice.name == settings.voice else "  "
            table.add_row(marker + voice.name, f"{voice.hz:.0f} Hz", voice.blurb)

        voice = get_voice(settings.voice)
        hz = voice.hz * 2.0 ** (settings.pitch / 12.0)
        pace = 1.0 / syllable_seconds(settings, voice, VARIANTS["answer"])
        filled = settings.volume // 10
        readouts = {
            "pitch": f"{settings.pitch:+d} semitones · {hz:.0f} Hz",
            "volume": (
                f"{settings.volume}%  " + "█" * filled + "░" * (10 - filled)
                + ("  · the board speaker has one volume" if settings.board_speaker else "")
            ),
            "speed": (
                f"{settings.speed}% · set aside — MATCH STREAM follows the stream"
                if settings.match_stream
                else f"{settings.speed}% · {pace:.0f} syllables a second"
            ),
            "wobble": f"{settings.wobble}%" + (
                " · a monotone" if settings.wobble == 0 else ""
            ),
        }
        for setting, text in readouts.items():
            try:
                self.query_one(f"#chatter-{setting}-readout", Static).update(
                    Text(f"  {text}", style=dim)
                )
            except Exception:
                continue

        ok, where = output
        if failure:
            state = f"Fell silent: {failure}. Throw a switch or press TEST to try again."
        elif not ok:
            state = f"Silent here: {where}."
        elif settings.enabled:
            state = f"On — it speaks through {where}."
        else:
            state = f"Off. TEST plays a line through {where} anyway."
        lines = [
            state,
            "Every letter of the answer is a syllable. Thinking (while its "
            "WORKING fold is open) is lower and breathier, tools are clipped and "
            "lower still, code is a quiet typewriter, and errors, slow "
            "providers and compactions each have a sound of their own. "
            "HUSH stops it mid-sentence; so does Ctrl+C.",
            "Saved to config.yaml under ui.chatter.",
        ]
        try:
            self.query_one("#chatter-note", Static).update(
                Text("\n".join(f"  {line}" for line in lines), style=dim)
            )
        except Exception:
            pass

    # ── Fonts ────────────────────────────────────────────────────────────

    def reload_fonts(
        self,
        settings=None,
        face: "FontFace | None" = None,
        *,
        force: bool = False,
    ) -> None:
        """Redraw the font block: the list, the readout, the preview, the note.

        The list is the platform's font folders, read on demand rather than
        at start-up, because reading it opens every font for the name inside
        it — so it is filled the first time the pane is shown, and kept
        until RESCAN asks for it again, which is the control for "I have just
        put a font in a folder". Everything else here is cheap and current.
        """
        settings = settings if settings is not None else read_settings()
        face = face if face is not None else settings.face()
        dim = _palette(self, "dim")

        shown = getattr(self.app, "active_pane", "") == "panel"
        if force or shown:
            self._fill_font_table(settings, face)
        else:
            self.fonts_stale = True

        fit = self._plate_fit(settings, face)
        self.query_one("#font-readout", Static).update(
            Text(_plate_readout(settings.typeface_rows, fit), style=dim)
        )

        preview = self.query_one("#font-preview", FontPreview)
        preview.set_face(face, settings.typeface_rows)

        note = self.query_one("#font-note", Static)
        lines = [f"  Lettering: {face.label()}."]
        if face.problem:
            lines.append(f"  Not loaded — {face.problem}.")
        explained = _plate_explanation(settings.typeface_rows, fit)
        if explained:
            lines.append(f"  {explained}")
        if face.custom and getattr(self.app, "_chrome_hidden", False):
            # The plate is chrome, and F10 put the chrome away — so a font
            # chosen now changes nothing on the bench until it comes back.
            lines.append("  The title plate is hidden: F10 brings it back.")
        lines.append(
            "  Select a font to letter the title plate with it.  Anything not "
            f"listed: drop the font file — or the .zip it came in — into "
            f"{display_font_dir()} and press RESCAN, or set it by path:  "
            "curie config set ui.typeface /path/to/Font.ttf"
        )
        lines.append(
            "  F1 puts the built-in lettering back.  A font reaches the "
            "console's display type — the plate above the conversation and "
            "the sample here. It cannot reach the body text: those glyphs are "
            "painted by your terminal out of the font the terminal is set to, "
            "and no program running inside one can change that."
        )
        note.update(Text("\n".join(lines), style=dim))

    def _fill_font_table(self, settings, face: "FontFace") -> None:
        """List every font, and mark the one in force — by file, not by name.

        By file because two fonts can share a name, and the row that is
        marked has to be the font that is actually lettering. A font that is
        in force but not in the list — set by a path outside the font
        folders, or one that would not load — gets a row of its own at the
        top, because the one font the reader has definitely chosen must be a
        row they can see is chosen.
        """
        # The folder the note below says to drop a font in, made to exist
        # before the reader goes looking for it.
        ensure_font_dir()
        table = self.query_one("#font-table", DataTable)
        table.clear()
        chosen = str(settings.typeface or DEFAULT_TYPEFACE).strip()
        rows = [(DEFAULT_TYPEFACE, f"built in — {CP437.title}")]
        rows.extend(system_fonts())
        marked = 0
        if chosen.lower() != DEFAULT_TYPEFACE:
            in_force = {where for where in (face.path, face.archive) if where}
            marked = next(
                (index for index, (_name, where) in enumerate(rows) if where in in_force),
                -1,
            )
            if marked < 0:
                label = face.title if face.custom else (Path(chosen).name or chosen)
                rows.insert(1, (label, face.archive or face.path or chosen))
                marked = 1
        for index, (name, where) in enumerate(rows):
            marker = "▶ " if index == marked else "  "
            table.add_row(marker + name, where)
        self.fonts_stale = False

    def _plate_fit(self, settings, face: "FontFace"):
        """How the plate's wordmark fits the width it was last drawn at.

        ``None`` when there is nothing to say: the built-in face, or a plate
        that has not been on screen yet to be measured.
        """
        columns = getattr(self.app, "_plate_columns", None)
        if not face.custom or not columns:
            return None
        return plan_wordmark(
            face,
            naming.masthead_titles(_app_name(self)),
            rows=settings.typeface_rows,
            columns=columns,
        )
        plan = plan_wordmark(face, dos.MASTHEAD_TITLES, rows=rows, columns=columns)
        if plan.shrunk:
            return f"{text} — {plan.rows} fit the plate at this window's width"
        if not plan.lines and plan.reason == "glyphs":
            return f"{text} — this font has none of the title's letters"
        if not plan.lines:
            return f"{text} — the plate is too narrow to letter; widen the window"
        return text

    # ── The resource monitor's styles ────────────────────────────────────

    def reload_monitor_styles(self, active: str | None = None) -> None:
        """Redraw the style table, flagging the style the monitor is drawn in.

        The cursor is left where it was, so a reader working down the table
        does not lose their place when a selection redraws it.
        """
        table = self.query_one("#monitor-style-table", DataTable)
        active = active or read_settings().resource_style
        # Filled for the first time, the cursor starts on the style in force,
        # so the preview opens on what the monitor is drawing.
        row = table.cursor_row if table.row_count else -1
        table.clear()
        for name, style in MONITOR_STYLES.items():
            marker = "▶ " if name == active else "  "
            table.add_row(marker + name, style.blurb)
        if not 0 <= row < table.row_count:
            names = list(MONITOR_STYLES)
            row = names.index(active) if active in names else 0
        table.move_cursor(row=row)

    @on(DataTable.RowHighlighted, "#monitor-style-table")
    def _monitor_style_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The preview draws whichever style the cursor is on."""
        try:
            row = event.data_table.get_row_at(event.cursor_row)
        except Exception:
            return
        name = str(row[0]).replace("▶", "").strip()
        if name in MONITOR_STYLES:
            self.query_one("#monitor-preview", ResourceMonitor).set_style(name)

    # ── Indicator sets ───────────────────────────────────────────────────

    def reload_kits(self, active: str | None = None) -> None:
        """Redraw the set table, flagging whichever set is in force."""
        table = self.query_one("#indicator-table", DataTable)
        active = active or read_settings().indicators
        table.clear()
        for name, title, blurb in kit_catalogue():
            marker = "▶ " if name == active else "  "
            table.add_row(marker + name, title, get_kit(name).sample(14), blurb)
        preview = self.query_one("#indicator-preview", KitPreview)
        preview.set_kit(active)
        self.query_one("#indicator-preview-title", Static).update(
            Text(
                f"  live preview — {get_kit(active).title.lower()}",
                style=_palette(self, "dim"),
            )
        )

    # ── Voice ────────────────────────────────────────────────────────────

    def reload_voices(self, selected: str | None = None) -> None:
        """Re-read the Piper folder. This is what REFRESH runs.

        Deliberately a fresh directory listing every time rather than a
        cache: the button exists because the folder changes while the console
        is open — a download finishing, a model copied in — and a cached
        answer would make the button do nothing visible.
        """
        table = self.query_one("#voice-table", DataTable)
        settings = read_settings()
        selected = selected if selected is not None else settings.piper_voice
        table.clear(columns=True)
        table.add_columns("VOICE", "SIZE", "STATE")
        voices = list_piper_voices(settings)
        for voice in voices:
            marker = "▶ " if voice.name == selected else "  "
            table.add_row(marker + voice.name, f"{voice.megabytes:.1f} MB", voice.state)
        if not voices:
            table.add_row("—", "—", "no voice models in the folder yet")
        dim = _palette(self, "dim")
        self.query_one("#voice-count", Static).update(
            Text(f"  {len(voices)} voice(s) found", style=dim)
        )
        # The folder on its own row: a path is long, and sharing a row with
        # the button left it one column short of fitting, wrapping onto a
        # second line the row was not tall enough to show. A path the reader
        # cannot see is the one thing this line exists to tell them.
        self.query_one("#voice-folder", Static).update(
            Text(f"  {piper_voices_dir(settings)}", style=dim)
        )

    def refresh_switches(self, listening: bool = False, speaking: bool = False,
                         note: str = "") -> None:
        """Redraw the two switches, and the line that explains them."""
        for switch_id, state in (("voice-listen", listening), ("voice-speak", speaking)):
            try:
                self.query_one(f"#switch-{switch_id}", ToggleSwitch).set_on(state)
            except Exception:
                # The pane can be queried before it has finished mounting.
                return
        state_line = self.query_one("#voice-state", Static)
        settings = read_settings()
        summary = note or (
            f"  provider {settings.tts_provider or 'edge'}"
            + (f"  ·  voice {settings.piper_voice}" if settings.piper_voice else "")
        )
        state_line.update(Text(summary, style=_palette(self, "dim")))


class ToggleSwitch(Static):
    """A labelled two-state switch, drawn the way the rail's switches are.

    Not Textual's ``Switch``: that widget is a rounded pill from a different
    design language, and next to a stencilled rail it reads as something
    pasted in from another program. This is a throw switch — a filled or
    empty position, a label, and a line saying what it does.
    """

    def __init__(self, key: str, label: str, blurb: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.switch_key = key
        self.switch_label = label
        self.switch_blurb = blurb
        self._on = False
        self.add_class("toggle")

    def set_on(self, value: bool) -> None:
        if value != self._on:
            self._on = bool(value)
            self.set_class(self._on, "-on")
            self.refresh()

    @property
    def is_on(self) -> bool:
        return self._on

    def render(self) -> Text:
        palette = _app_palette(self)
        # A throw switch on the panel; a bracketed check box on the phosphor.
        # Both say the same thing, and each is what its own interface used —
        # ▣ is not a glyph a text-mode program had, and [X] on the enamel
        # panel would read as a transcript of a screenshot.
        thrown, empty = ("[X] ", "[ ] ") if _is_dos(palette) else (" ▣ ", " ▢ ")
        out = Text(no_wrap=True, overflow="ellipsis")
        out.append(
            thrown if self._on else empty,
            style=f"bold {palette['success' if self._on else 'dim']}",
        )
        # Fourteen, not twelve: BLOCK CURSOR is exactly twelve, which left the
        # state hard against the label with no gap to read it by.
        out.append(f"{self.switch_label:<14}", style=f"bold {palette['foreground']}")
        out.append("ON " if self._on else "OFF", style=palette[
            "success" if self._on else "dim"
        ])
        out.append(f"   {self.switch_blurb}", style=palette["dim"])
        return out

    def on_click(self) -> None:
        self.app.run_keyline_action(self.switch_key)


class PanelButton(Static):
    """A clickable action, drawn as a stencilled key rather than a button."""

    def __init__(self, label: str, action: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.button_label = label
        self.button_action = action
        #: Whether this button is the one in force in a row of choices
        #: (THINKING's effort levels). Drawn with a marker as well as a
        #: colour, so it reads on a skin whose colours are close together.
        self.chosen = False
        self.add_class("panel-button")

    def set_chosen(self, value: bool) -> None:
        value = bool(value)
        if value != self.chosen:
            self.chosen = value
            self.set_class(value, "-chosen")
            self.refresh(layout=True)

    def render(self) -> Text:
        palette = _app_palette(self)
        # On the phosphor a button *is* an inverse-video run, so the label
        # takes the ink that goes on a band rather than the body colour —
        # which on that ground would be a hole rather than a key.
        ink = palette["ink"] if _is_dos(palette) else palette["foreground"]
        out = Text(no_wrap=True)
        label = f"▶{self.button_label}" if self.chosen else self.button_label
        out.append(f" {label} ", style=f"bold {ink}")
        return out

    def on_click(self) -> None:
        self.app.run_keyline_action(self.button_action)


def _plate_readout(rows: int, fit) -> str:
    """``PLATE n rows``, and — briefly — what the window let the plate take.

    One line beside the controls, so it stays short; the sentence saying why
    goes in the note under the sample (see :func:`_plate_explanation`).
    """
    text = f"  PLATE {rows} rows"
    if fit is None:
        return text
    if fit.shrunk:
        return f"{text} · {fit.rows} fit"
    if not fit.lines:
        return f"{text} · " + ("no letters" if fit.reason == "glyphs" else "too narrow")
    return text


def _plate_explanation(rows: int, fit) -> str:
    """The sentence behind the readout's short form, or ``""`` when all is well.

    A plate asked to be taller than the window is wide enough for is drawn
    shorter, and a face too wide for a narrow window may not fit at all —
    said here, beside the control that asked for it, rather than left for
    the reader to find by comparing.
    """
    if fit is None:
        return ""
    if fit.shrunk:
        return (
            f"The plate is lettered at {fit.rows} rows: {rows} do not fit this "
            "window's width — widen the window, or press SHORTER."
        )
    if not fit.lines and fit.reason == "glyphs":
        return (
            "This font has none of the letters in the plate's title, so the "
            "plate keeps its own lettering."
        )
    if not fit.lines:
        return (
            "The plate is too narrow to letter in this font even three rows "
            "tall, so it keeps its own lettering — widen the window."
        )
    return ""


class FontPreview(Widget):
    """A live sample of the chosen font, lettered into cells.

    The same renderer the title plate uses, on the same setting, so what the
    reader is choosing from *is* the thing being chosen — the argument the
    tube preview two sections up already makes. A face that did not load draws
    the built-in alphabet's own ramp instead, which is what the console will
    actually letter with, rather than an empty box that says nothing.
    """

    #: The same ladder the title plate walks, so the preview is a preview of
    #: the plate and not of some other rendering — a sample that letters at a
    #: size the plate will never use is worse than no sample. With the agent
    #: renamed it is the renamed ladder — see :meth:`samples`.
    SAMPLES = ("CURIE AGENT — BENCH TERMINAL", "CURIE AGENT", "CURIE")

    def samples(self) -> tuple:
        """The plate's ladder for the name the console uses, unpadded."""
        name = _app_name(self)
        if naming.is_default(name):
            return self.SAMPLES
        return tuple(title.strip() for title in naming.masthead_titles(name))

    DEFAULT_CSS = """
    FontPreview {
        height: auto;
        min-height: 1;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._face: "FontFace | None" = None
        self._rows = DEFAULT_ROWS

    def set_face(self, face: "FontFace", rows: int = DEFAULT_ROWS) -> None:
        self._face = face
        self._rows = rows
        # Layout, not just paint: the sample's height changes with the setting
        # and with the face, and a widget that repaints at its old height
        # clips the taller one.
        self.refresh(layout=True)

    def get_content_height(self, container, viewport, width: int) -> int:
        return max(1, len(self._lines(width)))

    def _lines(self, width: int) -> "list[str]":
        face = self._face
        if face is None or not face.custom:
            return []
        return render_wordmark(
            face, self.samples(), rows=self._rows, columns=max(4, width - 2)
        )

    def render(self) -> Text:
        palette = _app_palette(self)
        width = self.size.width or 40
        lines = self._lines(width)
        if not lines:
            out = Text(no_wrap=True, overflow="ellipsis")
            out.append("  ", style=palette["dim"])
            out.append(CP437.sample(12), style=palette["accent"])
            out.append(f"   {CP437.title} — the built-in lettering", style=palette["dim"])
            return out
        block = max(len(line) for line in lines)
        out = Text(no_wrap=True, overflow="crop")
        for index, line in enumerate(lines):
            if index:
                out.append("\n")
            out.append("  ")
            out.append(line.ljust(block), style=f"bold {palette['accent']}")
        return out


class PhosphorPreview(Widget):
    """The five brightness steps of the chosen tube, on one page.

    A live sample rather than a swatch: each row is drawn with the palette
    that step actually resolves to, glass and all, so the reader is choosing
    from the thing being chosen. It is the same argument the indicator-set
    preview makes one section down, applied to the setting where it matters
    most — the trade a brightness control makes is invisible in a number.
    """

    #: One row per step of the brightness control, so the height is the
    #: length of the scale rather than a number that has to be kept in step
    #: with it by hand.
    DEFAULT_CSS = f"""
    PhosphorPreview {{
        height: {dos.GLOW_MAX - dos.GLOW_MIN + 1};
        margin-bottom: 1;
    }}
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._tube = dos.DEFAULT_PHOSPHOR
        self._glow = dos.DEFAULT_GLOW
        self._scanlines = True

    def set_tube(self, phosphor: str, glow: int, scanlines: bool = True) -> None:
        self._tube = dos.get_phosphor(phosphor).name
        self._glow = dos.clamp_glow(glow)
        self._scanlines = bool(scanlines)
        self.refresh()

    def render(self) -> Text:
        return dos.preview(
            self._tube,
            max(24, self.size.width or 48),
            chosen=self._glow,
            scanlines=self._scanlines,
            sample=naming.preview_sample(_app_name(self)),
        )


class DiagnosticsPane(Vertical):
    """Health checks, and the paths this install is actually using."""

    def compose(self) -> ComposeResult:
        yield _head("DIAGNOSTICS — install health")
        yield RichLog(id="diagnostics-log", wrap=True, markup=True, highlight=False)
        yield _note("Full report:  curie doctor   ·   Live view:  curie doctor --live")

    def on_mount(self) -> None:
        log = self.query_one("#diagnostics-log", RichLog)
        for line in _read_diagnostics():
            log.write(line)


# ── Data readers ─────────────────────────────────────────────────────────
# Each one is best-effort and returns a plain answer on failure. A pane that
# raises takes the whole console down; a pane that says "could not read this"
# is honest and keeps the rest usable.


#: Columns the logbook table shows, in order. ``ID`` is last and is what the
#: selection handler reads back, so it must stay last.
LOGBOOK_COLUMNS = ("LAST ACTIVE", "TURNS", "MODEL", "SUBJECT", "ID")


def _read_sessions(
    limit: int = 300, sources: "Iterable[str] | None" = None
) -> list[tuple[str, str, str, str, str]]:
    """Past conversations, most recently active first.

    ``sources`` narrows the read to one area of the logbook (see
    :mod:`curie_cli.bench_ui.logbook`); the filter is the store's own, so
    each area gets its full ``limit`` rather than a share of one window that
    a busy scheduler would fill by itself.

    Not just the named ones. A session gets a title only when something names
    it, which for a chat someone just opened and typed into is never — so
    filtering on a title (which the CLI's own picker does, to keep its list
    short) hid the majority of real conversations from this pane. Here the
    list is the record of work, so an untitled session is listed under the
    opening line of the conversation instead of being dropped.
    """
    db = _session_db()
    if db is None:
        return []
    query: dict[str, Any] = {
        "limit": limit,
        "order_by_last_active": True,
        "compact_rows": True,
    }
    if sources is not None:
        query["sources"] = list(sources)
    try:
        rows = db.list_sessions_rich(**query)
    except Exception:
        return []

    out: list[tuple[str, str, str, str, str]] = []
    # The id is the table's row key, and a duplicate key raises rather than
    # being ignored — so one repeated id would take the whole pane down.
    # Compression chains are projected forward to their live tip, which is
    # exactly the shape that can surface the same id twice.
    seen: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("id") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        when = _when(row.get("last_active") or row.get("started_at"))
        turns = row.get("message_count")
        subject = (
            str(row.get("title") or "").strip()
            or str(row.get("preview") or "").strip()
            or "untitled"
        )
        out.append(
            (
                when,
                f"{turns:,}" if isinstance(turns, int) else "—",
                str(row.get("model") or "—"),
                " ".join(subject.split())[:64],
                sid,
            )
        )
    return out


def _session_counts() -> dict:
    """``{source: conversations}`` for the logbook's menu, or ``{}``.

    Counted the way the table lists — compression continuations, sub-agent
    runs and delegates left out — so an entry's number is the number of rows
    it opens onto. One grouped query, not a listing per area.
    """
    db = _session_db()
    if db is None:
        return {}
    counter = getattr(db, "session_count_by_source", None)
    if not callable(counter):
        return {}
    try:
        counts = counter(exclude_children=True)
    except Exception:
        return {}
    return dict(counts) if isinstance(counts, dict) else {}


def _when(value: Any) -> str:
    """Render a session timestamp as something a person can read.

    The stored value is whichever of the heartbeat, the newest message and the
    start time is freshest, and those are not all the same shape: rows carry
    epoch seconds in some places and an ISO string in others. Printed raw, an
    epoch float reaches the column as ``1788407323.60770``, which tells the
    reader nothing about when anything happened.
    """
    if value in (None, ""):
        return "—"
    try:
        stamp = datetime.fromtimestamp(float(value))
    except (TypeError, ValueError, OSError, OverflowError):
        # Not a number, or a number no calendar can hold — an out-of-range
        # epoch raises OSError/OverflowError rather than ValueError, and the
        # logbook is a readout: it shows what it found, it does not crash.
        text = str(value).strip().replace("T", " ")
        return text[:16] or "—"
    return stamp.strftime("%Y-%m-%d %H:%M")


def _session_db():
    """The shared session store, or None when it cannot be opened.

    The logbook is a read of state the rest of Curie owns; if the database is
    not there (first run, unwritable home) the pane says so rather than
    inventing rows.
    """
    try:
        from curie_state import SessionDB

        return SessionDB()
    except Exception:
        return None


def _read_runtime_settings() -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    try:
        from curie_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:
        return [("config", "could not be read")]

    model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    agent = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    approvals = cfg.get("approvals") if isinstance(cfg.get("approvals"), dict) else {}

    def add(label: str, value: Any, fallback: str = "not set") -> None:
        text = str(value).strip() if value not in (None, "") else ""
        rows.append((label, text or fallback))

    add("model", model.get("default") or model.get("model"))
    add("provider", model.get("provider"), "auto")
    add("base_url", model.get("base_url"), "provider default")
    add("context length", model.get("context_length"), "detected at runtime")
    add("reasoning effort", agent.get("reasoning_effort"), "provider default")
    add("max turns", agent.get("max_turns"))
    add("approvals mode", approvals.get("mode"), "smart")
    try:
        from curie_constants import get_curie_home

        rows.append(("curie home", str(get_curie_home())))
    except Exception:
        pass
    return rows


def _read_supply() -> Iterable[tuple[str, str, str]]:
    try:
        from curie_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:
        return []

    out: list[tuple[str, str, str]] = []

    toolsets = cfg.get("toolsets")
    if isinstance(toolsets, dict):
        for name, state in sorted(toolsets.items()):
            if isinstance(state, bool):
                out.append(("toolset", str(name), "enabled" if state else "disabled"))

    skills = cfg.get("skills")
    if isinstance(skills, dict):
        disabled = skills.get("disabled")
        if isinstance(disabled, list):
            for name in sorted(str(s) for s in disabled):
                out.append(("skill", name, "disabled"))

    servers = cfg.get("mcp_servers")
    if isinstance(servers, dict):
        for name in sorted(servers):
            out.append(("mcp server", str(name), "configured"))

    return out


def _read_skins() -> list[tuple[str, str, str]]:
    try:
        from curie_cli.skin_engine import get_active_skin, list_skins
    except Exception:
        return [("—", "—", "skin engine unavailable")]
    try:
        active = get_active_skin().name
    except Exception:
        active = ""
    rows: list[tuple[str, str, str]] = []
    try:
        entries = list_skins()
    except Exception:
        return [("—", "—", "could not list skins")]
    for entry in entries or []:
        if isinstance(entry, dict):
            name = str(entry.get("name", ""))
            source = str(entry.get("source", "") or "builtin")
            desc = str(entry.get("description", ""))
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            name, source, desc = (list(entry) + ["", ""])[:3]
            name, source, desc = str(name), str(source or "builtin"), str(desc)
        else:
            name, source, desc = str(entry), "builtin", ""
        marker = "▶ " if name == active else "  "
        rows.append((marker + name, source, desc))
    return rows


def _read_diagnostics() -> list[Text]:
    lines: list[Text] = []

    def row(label: str, value: str, ok: bool | None = None) -> None:
        text = Text()
        if ok is None:
            text.append("  ·  ", style="dim")
        else:
            text.append("  ✓  " if ok else "  ✗  ", style="green" if ok else "red")
        text.append(f"{label:<22}", style="bold")
        text.append(value)
        lines.append(text)

    try:
        from curie_constants import get_curie_home

        home = get_curie_home()
        row("curie home", str(home), home.exists())
        cfg = home / "config.yaml"
        row("config.yaml", str(cfg), cfg.exists())
        soul = home / "SOUL.md"
        if soul.exists():
            size = soul.stat().st_size
            row("SOUL.md", f"{size:,} bytes — the agent's voice", size > 0)
        else:
            row("SOUL.md", "not present — the built-in default applies", None)
    except Exception as exc:  # noqa: BLE001
        row("curie home", f"could not resolve: {exc}", False)

    try:
        import sys

        row("python", sys.version.split()[0], True)
        row("interpreter", sys.executable, True)
    except Exception:
        pass

    for var in ("CURIE_HOME", "CURIE_INFERENCE_MODEL", "CURIE_UI_POLARITY"):
        value = os.environ.get(var, "")
        row(var, value or "not set", None)

    legacy = [k for k in os.environ if k.startswith("HERMES_")]
    if legacy:
        row(
            "legacy env",
            f"{len(legacy)} HERMES_* variable(s) adopted as CURIE_* — "
            "rename them when convenient",
            None,
        )

    lines.append(Text(""))
    lines.append(Text("  Run `curie doctor` for the full report.", style="dim"))
    return lines


__all__ = [
    "BenchPane",
    "Composer",
    "DiagnosticsPane",
    "Entry",
    "Fold",
    "InstrumentsPane",
    "LogbookPane",
    "Masthead",
    "PanelButton",
    "PanelPane",
    "Pen",
    "PhosphorPreview",
    "SupplyPane",
    "ToggleSwitch",
    "Transcript",
]
