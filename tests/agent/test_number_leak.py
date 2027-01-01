"""A model that has started counting, and what honest text looks like beside it.

Reported with a screenshot: a model's thinking listed the lines some calls had
been on — "218, 240, 251, 267, 281, 295 …" — settled into adding fourteen, and
was past eleven thousand when it was stopped. Nothing in it ever repeats, so
the loop detector has nothing to count. What gives it away is the pattern:
numbers moving by the same step with nothing new between them, for far longer
than anyone writes them on purpose.
"""

from __future__ import annotations

import random

import pytest

from agent.loop_detect import (
    DEFAULT_MESSAGE,
    DEFAULT_NUMBER_MESSAGE,
    NUMBERS,
    PASSAGE,
    LoopSettings,
    LoopWatch,
    read_loop_settings,
)
from agent.number_leak import MAX_GAP, NumberLeakDetector

LIMIT = 300

#: As the screenshot has it: a few uneven numbers, then +14 without end.
REPORTED = (
    "From my earlier read at 210:\n```\n    210|    /// ...\n```\n"
    "I need the actual text. Let me grep for the exact lines.\n\n"
    "The `adult()` calls in deeds.rs are gone now (they were on lines "
    "218, 240, 251, 267, 281, 295, 309, 323, 337, "
    + ", ".join(str(n) for n in range(351, 11_832, 14))
    + ", "
)


def _stream(text, *, seed=0, largest=9, limit=LIMIT, any_step=False):
    """Feed ``text`` in random pieces. Returns (characters fed, run)."""
    detector = NumberLeakDetector(limit, any_step)
    rnd = random.Random(seed)
    position = 0
    while position < len(text):
        piece = text[position: position + rnd.randint(1, largest)]
        position += len(piece)
        run = detector.feed(piece)
        if run is not None:
            return position, run
    return position, None


def _joined(numbers, between=", "):
    return between.join(str(n) for n in numbers) + between


# ── Counting ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("largest", [1, 9, 400])
def test_the_reported_leak_is_caught_however_the_stream_is_cut(seed, largest):
    fed, run = _stream(REPORTED, seed=seed, largest=largest)
    assert run is not None and run.count == LIMIT + 1
    # It never had to reach the thousands it was found at: the steady count
    # starts at 267, and the limit is counted from there.
    assert run.sample == "267, 281, 295 … 4425, 4439, 4453, 4467"
    assert fed < len(REPORTED) // 2


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_joined(range(1, 900)), id="by-one"),
        pytest.param(_joined(range(9_000, 0, -7)), id="downwards"),
        pytest.param(_joined(range(1, 900), "\n"), id="a-line-each"),
        pytest.param(_joined(range(1, 900), ","), id="no-spaces"),
        pytest.param(_joined(range(100, 1_000), ","), id="no-spaces-three-digits"),
        pytest.param(_joined(f"{n:,}" for n in range(9_000, 20_000, 14)), id="thousands"),
        pytest.param(_joined(f"{n / 10:.1f}" for n in range(1, 900)), id="decimals"),
        pytest.param("".join(f"{n}. " for n in range(1, 900)), id="list-markers"),
        pytest.param("".join(f"Line {n}:\n" for n in range(1, 900)), id="same-words-between"),
        pytest.param("".join(f"{n}: 0\n" for n in range(1, 900)), id="one-number-in-two"),
        pytest.param("".join(f"v1.2.{n}, " for n in range(1, 900)), id="versions"),
        pytest.param(
            "".join("| " + " | ".join(str(r * 10 + c) for c in range(10)) + " |\n"
                    for r in range(90)),
            id="table-rows",
        ),
        pytest.param("```\n" + _joined(range(1, 900)) + "\n```", id="inside-a-code-block"),
    ],
)
def test_counting_is_caught_however_it_is_written(text):
    results = {_stream(text, seed=seed)[1] for seed in range(4)}
    assert len(results) == 1, "the pieces a stream arrives in must not matter"
    run = results.pop()
    assert run is not None and run.count == LIMIT + 1


def test_the_limit_is_how_many_are_let_through():
    assert _stream(_joined(range(1, LIMIT + 1)))[1] is None
    assert _stream(_joined(range(1, LIMIT + 2)))[1].count == LIMIT + 1
    assert _stream(_joined(range(1, 52)), limit=50)[1].count == 51


# ── Not counting ─────────────────────────────────────────────────────────


def _uneven(count, seed=3):
    rnd = random.Random(seed)
    numbers = [1]
    while len(numbers) < count:
        numbers.append(numbers[-1] + rnd.randint(1, 40))
    return numbers


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_joined(range(256)), id="a-byte-table"),
        pytest.param(
            "".join(f"{n}. Item {chr(97 + n % 26)}{chr(97 + n // 26 % 26)} does its own thing\n"
                    for n in range(1, 900)),
            id="a-numbered-list-that-says-something",
        ),
        pytest.param(
            "Of 7 tests 3 failed in 2024, then 12 more; see lines 40, 52, 61 and 88. " * 300,
            id="prose-with-numbers-in",
        ),
        pytest.param(_joined([0] * 3_000), id="the-same-number"),
        pytest.param(_joined([1, 2, 3] * 1_000), id="the-same-few-numbers"),
        pytest.param(_joined(_uneven(900)), id="a-sorted-list-of-real-numbers"),
        pytest.param(_joined(random.Random(5).choices(range(9_999), k=3_000)), id="measurements"),
        pytest.param("3." + "14159265358979" * 2_000, id="a-long-decimal"),
        pytest.param("0123456789" * 4_000, id="a-blob-of-digits"),
        pytest.param(
            "".join(f"{n} {'word ' * (MAX_GAP // 4)}" for n in range(1, 900)),
            id="paragraphs-between",
        ),
    ],
)
def test_honest_numbers_are_left_alone(text):
    assert _stream(text, largest=60)[1] is None


def test_any_step_follows_a_count_that_climbs_unevenly():
    assert _stream(_joined(_uneven(900)))[1] is None
    assert _stream(_joined(_uneven(900)), any_step=True)[1].count == LIMIT + 1
    shuffled = random.Random(5).choices(range(9_999), k=9_000)
    assert _stream(_joined(shuffled), any_step=True, largest=60)[1] is None


def test_something_said_in_between_starts_the_count_again():
    half = _joined(range(1, 200))
    said = "and that is the first batch; the second one begins over here "
    assert _stream(half + said + _joined(range(200, 399)))[1] is None
    assert _stream(half + _joined(range(200, 399)))[1] is not None


def test_what_is_held_on_to_does_not_grow_with_the_stream():
    for text in ("9" * 200_000, "1,2," * 50_000, "no numbers here at all " * 9_000):
        detector = NumberLeakDetector(10**9)
        for start in range(0, len(text), 500):
            detector.feed(text[start:start + 500])
            assert len(detector._open) <= 64
            assert len(detector._gap or "") <= MAX_GAP
            assert len(detector._recent) <= 9


# ── As part of Loop Detect ───────────────────────────────────────────────


def test_the_watch_reports_a_leak_beside_a_loop():
    watch = LoopWatch(LoopSettings())
    leak = watch.feed("reasoning", REPORTED)
    assert (leak.kind, leak.where, leak.count) == (NUMBERS, "thinking", 301)
    assert leak.summary() == "the model counted through 301 numbers in the thinking"
    line = "the same thing said again in exactly the same words\n"
    loop = watch.feed("delta", line * 3)
    assert (loop.kind, loop.where) == (PASSAGE, "answer")
    assert loop.summary() == "the same passage came round 3 times in the answer"


def test_each_kind_is_answered_in_its_own_words():
    settings = LoopSettings()
    leak = LoopWatch(settings).feed("delta", REPORTED)
    loop = LoopWatch(settings).feed("delta", "one two three four five six seven eight\n" * 3)
    assert settings.resume_message(leak) == DEFAULT_NUMBER_MESSAGE
    assert settings.resume_message(loop) == DEFAULT_MESSAGE
    assert settings.is_resume(DEFAULT_MESSAGE) and settings.is_resume(DEFAULT_NUMBER_MESSAGE)
    assert not settings.is_resume("count to three hundred")


def test_the_two_streams_and_each_response_are_counted_apart():
    watch = LoopWatch(LoopSettings())
    half = _joined(range(1, 200))
    rest = _joined(range(200, 399))
    assert watch.feed("reasoning", half) is None
    assert watch.feed("delta", rest) is None
    watch.reset()  # a tool call, or a new turn
    assert watch.feed("reasoning", rest) is None


def test_off_numbers_are_never_looked_at_and_loops_still_are():
    watch = LoopWatch(LoopSettings(number_leaks=False))
    watch.numbers = {}  # anything that looked would raise
    assert watch.feed("reasoning", REPORTED) is None
    assert watch.feed("reasoning", "one two three four five six seven eight\n" * 3)


def test_switched_on_mid_reply_it_counts_from_there():
    off, on = LoopSettings(number_leaks=False), LoopSettings()
    watch = LoopWatch(off)
    watch.feed("reasoning", _joined(range(1, 290)))
    watch.configure(on)
    assert watch.feed("reasoning", _joined(range(290, 400))) is None
    assert watch.feed("reasoning", _joined(range(400, 700))) is not None


def test_a_dial_moved_mid_reply_keeps_the_count():
    watch = LoopWatch(LoopSettings())
    watch.feed("reasoning", _joined(range(1, 200)))
    watch.configure(LoopSettings(max_numbers=225))
    assert watch.feed("reasoning", _joined(range(200, 240))).count == 226


def test_settings_are_read_clamped_and_total():
    settings = read_loop_settings({
        "number_leaks": "off", "max_numbers": 10**9, "any_step": "yes",
        "number_message": "  Stop   counting. ",
    })
    assert settings.number_leaks is False and settings.any_step is True
    assert settings.max_numbers == 2_000
    assert settings.number_message == "Stop counting."
    for broken in (None, {"max_numbers": "lots", "number_message": 7, "any_step": []}):
        assert read_loop_settings(broken) == LoopSettings()
    # A section written before there was such a thing keeps what it says.
    older = read_loop_settings({"enabled": False, "repeats": 5})
    assert (older.enabled, older.repeats, older.number_leaks) == (False, 5, True)
