"""What the bench console calls the agent.

``ui.name`` in ``config.yaml`` — set on the PANEL pane, under NAME — replaces
"Curie" wherever the console names the one answering: the speaker label on
its replies, the title plate, the copied chat, the samples the PANEL draws
its lettering and tubes with, and the sentences that say "another Curie
window". Empty means the shipped name.

Display only. The agent's own system prompt is not touched — that would
rewrite the cached prefix of every conversation the moment the name changed,
which is the one thing a long conversation must never have done to it — and
the program is still ``curie`` on the command line.

Everything here is a pure function of the name, so a label drawn in one
place cannot disagree with the same label drawn in another.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Tuple

from rich.cells import cell_len

#: The name the console ships with.
DEFAULT_NAME = "Curie"

#: The longest name kept. Long enough for a first and last name; short enough
#: that the title plate still has room to say what the console is.
MAX_NAME = 24

#: The speaker gutter's width: the shipped name's, and the most a longer one
#: may take from the reading column before it is cut short with an ellipsis.
#: Eight fits "▮ CURIE" with a space after it (see ``.entry-gutter``).
GUTTER_MIN = 8
GUTTER_MAX = 18

#: The glyph and the word that end a title-plate line — kept apart from the
#: name so every rung of the title ladder is built the same way.
_TITLE_TAIL = " AGENT — BENCH TERMINAL"
_TITLE_MID = " AGENT"


def normalise_name(value: Any) -> str:
    """A stored name made safe to draw: trimmed, one line, printable, capped.

    Control characters (a pasted newline, an escape sequence) are dropped
    rather than drawn, because the label is painted straight into the
    terminal. Runs of whitespace become one space. Anything that leaves
    nothing — empty, blank, not a string — is the shipped name.
    """
    if not isinstance(value, str):
        return DEFAULT_NAME
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in value
        if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    text = re.sub(r"\s+", " ", kept).strip()
    if not text:
        return DEFAULT_NAME
    return text[:MAX_NAME].rstrip()


def is_default(name: Any) -> bool:
    """Whether ``name`` is the shipped one (so ``ui.name`` can stay empty)."""
    return normalise_name(name) == DEFAULT_NAME


def stencil(name: Any) -> str:
    """The name as the console's stencilled labels letter it: capitals."""
    return normalise_name(name).upper()


def speaker_label(glyph: str, name: Any) -> str:
    """The reply's gutter label: the speaker's glyph, then the name."""
    return f"{glyph} {stencil(name)}"


def with_name(marks: Dict[str, Tuple[str, str, str]], name: Any) -> Dict[str, Tuple[str, str, str]]:
    """A speaker-marks table with the reply's label carrying ``name``.

    ``marks`` is ``kind → (full label, narrow glyph, palette role)`` — the
    shape both skins' tables share. The narrow form *is* the glyph, so the
    full label is rebuilt from it. For the shipped name the table itself is
    returned, not a copy: nothing about it changes, and callers that compare
    a table by identity keep working.
    """
    if is_default(name) or "reply" not in marks:
        return marks
    _full, glyph, role = marks["reply"]
    return {**marks, "reply": (speaker_label(glyph, name), glyph, role)}


def gutter_width(name: Any, glyph: str = "▮") -> int:
    """Columns the speaker gutter takes for this name.

    The same for every entry in the transcript, whoever is speaking, so the
    reader's lines and the agent's start at one edge — which is what the
    gutter is for. Never narrower than the shipped one, and never wider than
    :data:`GUTTER_MAX`; a name longer than that is drawn with an ellipsis.
    """
    # Cells, not characters: a wide glyph in a name takes two columns.
    wanted = cell_len(speaker_label(glyph, name)) + 1
    return max(GUTTER_MIN, min(GUTTER_MAX, wanted))


def masthead_titles(name: Any) -> Tuple[str, ...]:
    """The title plate's ladder, longest first, padded the way the DOS frame
    sets a title into its rule. Each rung is a whole title: a window too
    narrow for one gets the next, never a title cut in half."""
    caps = stencil(name)
    return (
        f" {caps}{_TITLE_TAIL} ",
        f" {caps}{_TITLE_MID} ",
        f" {caps} ",
    )


def plate_title(name: Any) -> str:
    """The bench mode's plate: the full title, unpadded."""
    return masthead_titles(name)[0].strip()


def app_title(name: Any) -> str:
    """The application's own title — ``Curie Agent`` for the shipped name."""
    return f"{normalise_name(name)} Agent"


def preview_sample(name: Any) -> str:
    """What the DOS tube preview writes on each row."""
    return f"{stencil(name)} ─ READY"


__all__ = [
    "DEFAULT_NAME",
    "app_title",
    "GUTTER_MAX",
    "GUTTER_MIN",
    "MAX_NAME",
    "gutter_width",
    "is_default",
    "masthead_titles",
    "normalise_name",
    "plate_title",
    "preview_sample",
    "speaker_label",
    "stencil",
    "with_name",
]
