"""Number leaks: noticing a model that has started counting and cannot stop.

A model writes a number and then the next one, and the next: "they were on
lines 218, 232, 246, 260, 274 …" and on past eleven thousand, in a file with
nine hundred lines. It is not a loop — no passage ever comes round, every
number is new — so :class:`agent.loop_detect.LoopDetector` rightly has nothing
to say about it, and it is stuck all the same. This module is the part of Loop
Detect that recognises it. :class:`agent.loop_detect.LoopWatch` feeds it beside
the loop detector, and whoever acts on a loop acts on this the same way.

What counts as counting:

* **Each number moves on from the last by the same step**, up or down. That is
  what tells counting from writing numbers down: prices, measurements, dates
  and line numbers that were really looked up move by uneven amounts. ANY STEP
  relaxes it to "keeps rising" (or keeps falling), for a model that counts
  unevenly — at the cost of also seeing a long sorted list.
* **Nothing new comes between them.** Punctuation, brackets and line breaks are
  set aside, and the words between one number and the next have to be the words
  that were between the last two: ``1, 2, 3`` and ``Line 1 / Line 2 / Line 3``
  are counting, and a numbered list whose items say something is not.
* **Numbers that take turns are followed in turn.** In ``1: 0, 2: 0, 3: 0`` or
  ``192.168.0.1, 192.168.0.2`` only one number in two, or in four, is moving;
  each place is compared with itself (see :data:`PERIODS`), and what is counted
  is how far the count has got, not how many numbers were written.
* **Long.** A model asked for the numbers from 1 to 50, or writing a lookup
  table, counts quite properly. Only a run that goes on past ``limit`` is a
  leak, and the limit is generous — far more than a loop is allowed repeats.

Unlike the loop detector this one reads code blocks too: a model can get stuck
counting inside one as easily as outside, and the limit is what protects an
honest table of values there.

The work per streamed piece is one pass over that piece. Nothing grows with the
reply: the last few numbers are remembered, and no more.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple, Union

#: How many numbers may take turns before the counting one comes round again:
#: 1 is plain counting, 2 is ``1: 0, 2: 0``, 4 is an IP address.
PERIODS = (1, 2, 3, 4)

#: The most text between two numbers that still joins them into one run. A
#: sentence's worth: past it, whatever the numbers do, something is being said.
MAX_GAP = 160

#: Digits a number can have and still be one somebody is counting with. An
#: endless string of digits is not a number, and is never turned into one.
MAX_DIGITS = 18

#: Characters of an unfinished ``1,2,3,4…`` held back before its finished
#: numbers are read. Longer than any single number written with separators.
_MAX_OPEN = 64

#: Numbers quoted from each end of a run.
_QUOTED = 4

#: Digits, with the separators that can sit *inside* a number — which one they
#: are (``10,053`` or ``10,11``) is worked out once the whole of it has come.
_NUMBER = re.compile(r"[0-9]+(?:[.,][0-9]+)*")
_GROUPED = re.compile(r"[0-9]{1,3}(?:,[0-9]{3}){1,4}(?:\.[0-9]+)?")
_DECIMAL = re.compile(r"[0-9]+\.[0-9]+")
_WORD = re.compile(r"[^\W\d_]+")

Number = Union[int, float]


@dataclass(frozen=True)
class NumberRun:
    """A count that has gone on longer than it was allowed to."""

    #: How far it has counted.
    count: int
    #: Its two ends, as written: ``218, 232, 246 … 4404, 4418, 4432``.
    sample: str


def _value(raw: str) -> Optional[Number]:
    """A number as written, as a value — or None if nobody counts with it."""
    digits = raw.replace(",", "")
    if len(digits) > MAX_DIGITS:
        return None
    return float(digits) if "." in digits else int(digits)


def _same(step: Number, before: Number, scale: Number) -> bool:
    """Whether two steps are equal, give or take what floats cannot hold."""
    return step == before or abs(step - before) <= 1e-9 * max(1.0, abs(scale))


def _sign(step: Number) -> int:
    return (step > 0) - (step < 0)


class NumberLeakDetector:
    """Follows the numbers in one stream and says when they are only counting.

    Fed the stream piece by piece, like the loop detector beside it;
    :meth:`feed` returns a :class:`NumberRun` the moment a count goes past
    ``limit``, and ``None`` otherwise.
    """

    def __init__(self, limit: int = 300, any_step: bool = False) -> None:
        self.limit = max(2, int(limit))
        self.any_step = bool(any_step)
        self.reset()

    def configure(self, limit: int, any_step: bool) -> None:
        """New settings. A count under way is kept while it is still one."""
        self.limit = max(2, int(limit))
        if bool(any_step) != self.any_step:
            # What makes a run has changed, so the one so far may not be one.
            self.any_step = bool(any_step)
            self._forget_run()

    def reset(self) -> None:
        #: A number at the very end of the stream, which may not be finished.
        self._open = ""
        #: Whether ``_open`` carries on a ``1,2,3…`` already partly read, so
        #: its commas are known to be between numbers and not inside one.
        self._joined = False
        #: The text since the last number; None once it is too long to matter.
        self._gap: Optional[str] = ""
        self._forget_run()

    def _forget_run(self) -> None:
        #: The last few numbers: (words before it, value, as written).
        self._recent: Deque[Tuple[str, Number, str]] = deque(maxlen=2 * PERIODS[-1] + 1)
        self._steps: Dict[int, int] = dict.fromkeys(PERIODS, 0)
        self._still: Dict[int, int] = dict.fromkeys(PERIODS, 0)
        self._heads: Dict[int, List[str]] = {}

    # ── Reading the stream ───────────────────────────────────────────────

    def feed(self, text: str) -> Optional[NumberRun]:
        if not text:
            return None
        stream = self._open + text if self._open else text
        self._open = ""
        at = 0
        for match in _NUMBER.finditer(stream):
            start, end = match.span()
            self._between(stream[at:start])
            at = start
            rest = len(stream) - end
            if rest == 0 or (rest == 1 and stream[end] in ".,"):
                # It may go on in the next piece: "14" of "1418", or the
                # "10," of "10,053".
                return self._hold(stream[start:])
            at = end
            found = self._token(match.group())
            if found is not None:
                return found
        self._between(stream[at:])
        return None

    def _between(self, text: str) -> None:
        if self._gap is None or not text:
            return
        self._gap += text
        if len(self._gap) > MAX_GAP:
            self._gap = None

    def _hold(self, unfinished: str) -> Optional[NumberRun]:
        """Keep a number that may not be finished — but only so much of it."""
        if len(unfinished) <= _MAX_OPEN:
            self._open = unfinished
            return None
        cut = max(unfinished.rfind(mark, 0, len(unfinished) - 1) for mark in ".,")
        if cut > 0:
            # 1,2,3,4,… with no space in it anywhere: too long to be one
            # number, so read the finished ones and wait for the last.
            self._joined = True
            found = self._numbers(re.split(r"[.,]", unfinished[:cut]))
            if found is not None:
                return found
            unfinished = unfinished[cut + 1:]
        self._open = unfinished[: 2 * MAX_DIGITS]
        return None

    def _token(self, raw: str) -> Optional[NumberRun]:
        """One finished run of digits and separators: a number, or several."""
        joined, self._joined = self._joined, False
        if not joined and (_GROUPED.fullmatch(raw) or _DECIMAL.fullmatch(raw)):
            return self._numbers([raw])
        return self._numbers(re.split(r"[.,]", raw))

    def _numbers(self, raws: List[str]) -> Optional[NumberRun]:
        for raw in raws:
            gap, self._gap = self._gap, ""
            found = self._number(raw, gap)
            if found is not None:
                return found
        return None

    # ── Following the count ──────────────────────────────────────────────

    def _number(self, raw: str, gap: Optional[str]) -> Optional[NumberRun]:
        value = _value(raw)
        if value is None or gap is None:
            self._forget_run()
        if value is None:
            return None
        words = " ".join(_WORD.findall(gap or "")).casefold()
        recent = self._recent
        recent.append((words, value, raw))
        for period in PERIODS:
            if len(recent) <= 2 * period:
                break
            now, last, before = recent[-1], recent[-1 - period], recent[-1 - 2 * period]
            step, previous = now[1] - last[1], last[1] - before[1]
            goes_on = now[0] == last[0] and (
                _sign(step) == _sign(previous)
                if self.any_step
                else _same(step, previous, value)
            )
            self._still[period] = self._still[period] + 1 if not step else 0
            if not goes_on or self._still[period] >= period:
                # Broken — or every place is standing still, which is the
                # same numbers over and over and not a count of anything.
                self._steps[period] = 0
                continue
            if not self._steps[period]:
                self._heads[period] = [item[2] for item in recent][-1 - 2 * period:]
            self._steps[period] += 1
            count = (self._steps[period] + 2 * period) // period
            if count > self.limit:
                return NumberRun(count, self._sample(period))
        return None

    def _sample(self, period: int) -> str:
        head = self._heads[period][:_QUOTED]
        tail = [item[2] for item in self._recent][-_QUOTED:]
        return f"{', '.join(head)} … {', '.join(tail)}"


__all__ = ["MAX_GAP", "NumberLeakDetector", "NumberRun", "PERIODS"]
