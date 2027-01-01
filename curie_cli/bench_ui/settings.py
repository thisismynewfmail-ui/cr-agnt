"""The console's own preferences, read from and written to ``config.yaml``.

What the bench console remembers between runs: which display mode it opens in
and, for the DOS one, the tube it draws with; which indicator set is on; and
whether it listens and speaks. They live in the same ``config.yaml`` as
everything else rather than in a private file, because a second settings store
is a second thing to find, back up and migrate — and because
``curie config set ui.indicators scope`` should work without this module being
involved at all.

Every read is total: a missing file, an unparseable one, or a value of the
wrong shape resolves to the documented default rather than raising. A console
that will not start because a preference is malformed is worse than one that
starts with the default set.
"""

from __future__ import annotations

import io
import os
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List

from agent.loop_detect import LoopSettings, read_loop_settings
from curie_cli.bench_ui import dos, naming
from curie_cli.bench_ui.model_catalog import model_target, read_recent
from curie_cli.bench_ui.chatter import VOICES as CHATTER_VOICES
from curie_cli.bench_ui.chatter import ChatterSettings, clamp_setting
from curie_cli.bench_ui.fonts import DEFAULT_ROWS, FontFace, clamp_rows, resolve_face
from curie_cli.bench_ui.indicators import DEFAULT_KIT, kit_names
from curie_cli.bench_ui.monitor_styles import DEFAULT_STYLE as DEFAULT_RESOURCE_STYLE
from curie_cli.bench_ui.monitor_styles import normalise_style
from curie_cli.bench_ui.typeface import CP437, DEFAULT_TYPEFACE

#: Where each preference lives. Dotted paths, so they can be set from the CLI.
KEY_INDICATORS = "ui.indicators"
KEY_VOICE_INPUT = "ui.voice_input"
KEY_SPEAK_REPLIES = "ui.speak_replies"

#: Which of the console's two skins it opens in — the bench panel, or the DOS
#: phosphor terminal. Deliberately *not* ``display.skin``: that key names the
#: colour scheme shared with the CLI and the TUI, and this one names which
#: interface the console draws. Setting one must never silently change the
#: other, which is what a single key would have done.
KEY_SKIN_MODE = "ui.skin_mode"

#: The DOS mode's own settings. All under one section, so a reader who does
#: not use the mode never has to scroll past them and ``curie config`` can
#: show them as a block.
KEY_DOS_PHOSPHOR = "ui.dos.phosphor"
KEY_DOS_GLOW = "ui.dos.glow"
KEY_DOS_SCANLINES = "ui.dos.scanlines"
KEY_DOS_BLOCK_CURSOR = "ui.dos.block_cursor"

#: The console's own reading preferences — what the chat window shows, rather
#: than what colour it shows it in. Under ``ui.`` beside the rest, so
#: ``curie config set ui.workings_open true`` works without this module.
KEY_WORKINGS_OPEN = "ui.workings_open"
KEY_SCROLLBARS = "ui.scrollbars"

#: How images reach the model — the PANEL's DIRECT IMAGES switch. Not a
#: ``ui.`` key: it is Curie's own ``agent.image_input_mode``, which the CLI,
#: the TUI and the gateway read too, so a choice made on the bench is the
#: choice everywhere. ``native`` sends the picture itself into the
#: conversation; ``text`` has the vision tool describe it in words; ``auto``
#: (the shipped default) picks by what the model is known to support.
KEY_IMAGE_INPUT_MODE = "agent.image_input_mode"

#: The three values ``agent.image_input_mode`` takes.
IMAGE_MODES = ("auto", "native", "text")

#: The lettering the console draws its display type with. ``default`` is the
#: built-in alphabet (see :mod:`curie_cli.bench_ui.typeface`); anything else
#: is a font: a path to a file, or the name of one in the platform's font
#: folders (see :mod:`curie_cli.bench_ui.fonts`). F1 puts ``default`` back.
KEY_TYPEFACE = "ui.typeface"

#: How many rows the lettered title plate takes. Only meaningful while a font
#: is set — the built-in plate is the height it always was.
KEY_TYPEFACE_ROWS = "ui.typeface_rows"

#: Whether the console paints the terminal's own margin — the strip of window
#: a terminal keeps around its character grid — in the colour of the
#: console's edge. See ``BenchConsole._paint_margin``.
KEY_FILL_MARGIN = "ui.fill_margin"

#: Whether the instrument stack carries the resource monitor under the
#: elapsed tape: CPU, memory, and every GPU the machine reports.
KEY_RESOURCE_MONITOR = "ui.resource_monitor"

#: Which style the resource monitor animates the machine in — one of
#: :data:`curie_cli.bench_ui.monitor_styles.STYLE_NAMES`.
KEY_RESOURCE_STYLE = "ui.resource_style"

#: Whether the console's conversations skip the dangerous-command approval
#: prompt — the console's own spelling of ``/unlock``, remembered.
KEY_UNLOCK = "ui.unlock"

#: Whether the console hands its stored sudo password to ``sudo``. The
#: password itself is a secret and lives in ``.env`` (see
#: :mod:`curie_cli.bench_ui.access`), never here.
KEY_SUDO_UNLOCK = "ui.sudo_unlock"

#: The skin, which the console shares with the CLI and the TUI rather than
#: keeping a second copy of. ``curie skin <name>`` writes the same key.
#: The Animal Crossing–style chatter (see :mod:`curie_cli.bench_ui.chatter`):
#: one section, so ``curie config`` shows it as a block.
KEY_CHATTER_ENABLED = "ui.chatter.enabled"
KEY_CHATTER_BOARD_SPEAKER = "ui.chatter.board_speaker"
KEY_CHATTER_VOICE = "ui.chatter.voice"
KEY_CHATTER_PITCH = "ui.chatter.pitch"
KEY_CHATTER_VOLUME = "ui.chatter.volume"
KEY_CHATTER_SPEED = "ui.chatter.speed"
KEY_CHATTER_MATCH_STREAM = "ui.chatter.match_stream"
KEY_CHATTER_WOBBLE = "ui.chatter.wobble"
KEY_CHATTER_THINKING = "ui.chatter.thinking"
KEY_CHATTER_TOOLS = "ui.chatter.tools"
KEY_CHATTER_WRITING = "ui.chatter.writing"

#: Loop Detect (see :mod:`agent.loop_detect`): one section, so
#: ``curie config`` shows it as a block. ``scheduled`` is read by the
#: scheduler too (:mod:`cron.loop_guard`). The two messages have no control
#: on the PANEL — each is a sentence, set here when the stock one will not do.
KEY_LOOP_ENABLED = "ui.loop_detect.enabled"
KEY_LOOP_SCHEDULED = "ui.loop_detect.scheduled"
KEY_LOOP_REPEATS = "ui.loop_detect.repeats"
KEY_LOOP_MIN_WORDS = "ui.loop_detect.min_words"
KEY_LOOP_RESUMES = "ui.loop_detect.resumes"
KEY_LOOP_MESSAGE = "ui.loop_detect.message"
KEY_LOOP_NUMBER_LEAKS = "ui.loop_detect.number_leaks"
KEY_LOOP_MAX_NUMBERS = "ui.loop_detect.max_numbers"
KEY_LOOP_ANY_STEP = "ui.loop_detect.any_step"
KEY_LOOP_NUMBER_MESSAGE = "ui.loop_detect.number_message"

KEY_SKIN = "display.skin"

#: SCHEDULE VIEW: show a scheduled task's run in the chat window, live, when
#: it starts — see :mod:`curie_cli.bench_ui.schedule_view`. Off by default:
#: the chat window changing by itself is something a reader asks for.
KEY_SCHEDULE_VIEW = "ui.schedule_view"

#: What the console calls the agent — see :mod:`curie_cli.bench_ui.naming`.
#: Display only; empty is the shipped name.
KEY_NAME = "ui.name"

#: The models picked on the PANEL's MODEL list, newest first — see
#: :mod:`curie_cli.bench_ui.model_catalog`. ``{provider, model, base_url}``
#: each; never a credential.
KEY_RECENT_MODELS = "ui.recent_models"

#: The model every surface builds its agent with. Not ``ui.`` keys: picking a
#: model on the PANEL is the same act as ``/model --global`` anywhere else,
#: and is written the same way (see :func:`write_model_target`).
KEY_MODEL_DEFAULT = "model.default"
KEY_MODEL_PROVIDER = "model.provider"
KEY_MODEL_BASE_URL = "model.base_url"

#: Reasoning effort and preserved thinking — the PANEL's THINKING block.
#: Curie's own ``agent.`` keys, which the CLI, the TUI, the gateway and the
#: scheduler read too, so a level chosen on the bench is the level everywhere.
#: A model with its own entry in ``agent.reasoning_overrides`` is set there
#: instead, since that entry is what decides it (see
#: :func:`reasoning_write_key`).
KEY_REASONING_EFFORT = "agent.reasoning_effort"
KEY_REASONING_OVERRIDES = "agent.reasoning_overrides"
KEY_PRESERVE_THINKING = "agent.preserve_thinking"

#: The levels the THINKING block offers, as ``agent.reasoning_effort`` spells
#: them, beside the label each button wears. ``none`` is "off": the spelling
#: every reader of the key takes as thinking disabled — a quoted ``"off"``
#: would be read as an unknown level and quietly fall back to the default.
REASONING_LEVELS = (
    ("none", "OFF"),
    ("low", "LOW"),
    ("high", "HIGH"),
    ("xhigh", "XHIGH"),
)

#: TTS keys the console shares with the rest of Curie rather than duplicating.
#: Picking a voice here is the same act as picking one in ``config.yaml``.
KEY_TTS_PROVIDER = "tts.provider"
KEY_PIPER_VOICE = "tts.piper.voice"
KEY_PIPER_VOICES_DIR = "tts.piper.voices_dir"

#: Piper writes a model and its metadata side by side; a voice is only usable
#: when both are there, so both are what the console looks for.
VOICE_SUFFIX = ".onnx"
VOICE_METADATA_SUFFIX = ".onnx.json"


@dataclass(frozen=True)
class BenchSettings:
    """Everything the console reads at start-up, already made safe."""

    indicators: str = DEFAULT_KIT
    voice_input: bool = False
    speak_replies: bool = False
    tts_provider: str = ""
    piper_voice: str = ""
    piper_voices_dir: str = ""
    skin: str = ""
    skin_mode: str = dos.MODE_BENCH
    dos_phosphor: str = dos.DEFAULT_PHOSPHOR
    dos_glow: int = dos.DEFAULT_GLOW
    dos_scanlines: bool = True
    dos_block_cursor: bool = True
    #: Whether a turn's workings — reasoning and tool calls — open with the
    #: drawer already down. Off by default: the fold exists because the
    #: workings bury the answer they belong to, and a console that opened
    #: every one of them would be the console the fold was built to fix.
    workings_open: bool = False
    #: Whether the chat window carries a scroll bar. On by default: it is the
    #: only thing on the pane that says how much conversation is above the
    #: reader, and a window that can scroll with nothing to say so has been
    #: known to read as a window that cannot.
    scrollbars: bool = True
    #: ``agent.image_input_mode``: ``auto``, ``native`` or ``text``. See
    #: :data:`KEY_IMAGE_INPUT_MODE`.
    image_input_mode: str = "auto"
    #: The console's display lettering, as stored: ``default``, a path to a
    #: font file, or the name of one in the font folders. Kept as written
    #: rather than resolved, because resolving touches the disk and this
    #: object is built on every repaint of the settings pane; :meth:`face`
    #: is where a caller asks what it actually resolves to.
    typeface: str = DEFAULT_TYPEFACE
    #: How many rows the lettered plate takes, when a font is set.
    typeface_rows: int = DEFAULT_ROWS
    #: Whether the terminal's margin is painted in the console's edge colour.
    #: On by default: the alternative is a strip of the terminal's own
    #: background along the bottom of the window that no cell of the console
    #: can reach. Off is the escape hatch for a terminal that mishandles it.
    fill_margin: bool = True
    #: Whether the resource monitor sits under the elapsed tape. On by
    #: default, so the meters say what the machine is doing as well as what
    #: the turn is.
    resource_monitor: bool = True
    #: The style the resource monitor draws the machine in.
    resource_style: str = DEFAULT_RESOURCE_STYLE
    #: Whether dangerous commands run without the approval prompt. Off by
    #: default, for the same reason ``/unlock`` is: the prompt is the default.
    unlock: bool = False
    #: Whether the stored sudo password is handed to ``sudo``. Off by default.
    sudo_unlock: bool = False
    #: The chatter's settings, all of ``ui.chatter``. Off by default.
    chatter: ChatterSettings = ChatterSettings()
    #: Loop Detect's settings, all of ``ui.loop_detect``. On by default.
    loop_detect: LoopSettings = LoopSettings()
    #: What the console calls the agent, normalised (``ui.name``).
    name: str = naming.DEFAULT_NAME
    #: ``agent.preserve_thinking``. Off by default.
    preserve_thinking: bool = False
    #: The reasoning level in force for the configured model, as
    #: :func:`reasoning_level` reads it: ``none``, a level, or "" for unset
    #: (the provider's own default).
    reasoning: str = ""
    #: The configured model, ``(provider, model, base_url)`` — what a new
    #: conversation is built with, and what another window swapping the
    #: model changes.
    model_target: tuple = ("", "", "")
    #: ``ui.recent_models``.
    recent_models: tuple = ()
    #: ``ui.schedule_view``. Off by default.
    schedule_view: bool = False
    #: Whether the indicator set differs from the one Curie ships with.
    #:
    #: Deliberately not "is written down in config.yaml": the config layer
    #: merges ``DEFAULT_CONFIG`` under every read, so a key nobody has ever
    #: touched arrives with the same shape as one someone set to that exact
    #: value. "Unset" is therefore not a state this can see, and the honest
    #: reading of what it *can* see is "still on the shipped default".
    #:
    #: The DOS mode uses it for one decision — whether to offer its own native
    #: figure when it is switched on — and that decision is right under this
    #: reading: a console still on the panel's own set is one nobody has
    #: chosen a set for, and the moment the mode swaps it, the value stops
    #: being the default and the swap never happens again.
    indicators_explicit: bool = False

    @property
    def dos_mode(self) -> bool:
        """Whether the console opens as a phosphor terminal."""
        return self.skin_mode == dos.MODE_DOS

    @property
    def direct_images(self) -> bool:
        """Whether images go to the model itself (DIRECT IMAGES on)."""
        return self.image_input_mode == "native"

    def face(self) -> FontFace:
        """The lettering face this names — loaded, or saying why it is not.

        Touches the disk: it opens the font. Callers that repaint often hold
        the result rather than asking again (see the console's ``_face``).
        """
        return resolve_face(self.typeface, builtin_title=CP437.title)

    def optics(self) -> dos.Optics:
        """The DOS mode's rendering parameters, as one object."""
        return dos.Optics(
            mode=self.skin_mode,
            phosphor=self.dos_phosphor,
            glow=self.dos_glow,
            scanlines=self.dos_scanlines,
            block_cursor=self.dos_block_cursor,
        )


@dataclass(frozen=True)
class PiperVoice:
    """One voice model found on disk."""

    name: str
    path: Path
    megabytes: float
    ready: bool

    @property
    def state(self) -> str:
        """What the settings table says about it, in one word."""
        return "ready" if self.ready else "no metadata"


# ── Reading ──────────────────────────────────────────────────────────────


def _config() -> dict:
    try:
        from curie_cli.config import load_config_readonly

        config = load_config_readonly()
    except Exception:
        return {}
    return config if isinstance(config, dict) else {}


def read_config() -> dict:
    """The config as every reader here sees it — total, never raises.

    Public for the agent block (:mod:`curie_cli.bench_ui.agent_controls`),
    which resolves a reasoning level for the model on the bench rather than
    for the configured one, and lists the configured models.
    """
    try:
        return _config()
    except Exception:
        return {}


def _dig(config: Any, *path: str) -> Any:
    node: Any = config
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def read_settings() -> BenchSettings:
    """Resolve every console preference, with defaults for anything unusable.

    Total by construction. This runs before the first frame is drawn, so
    anything it can raise is a console that will not start — and the reasons
    it could are all outside the user's sight: a config file mid-edit, an
    unreadable home, a value of a shape nothing here expects.
    """
    try:
        config = _config()
    except Exception:
        config = {}
    indicators = _dig(config, "ui", "indicators")
    known = isinstance(indicators, str) and indicators.strip().lower() in kit_names()
    if not known:
        indicators = DEFAULT_KIT
    explicit = known and str(indicators).strip().lower() != DEFAULT_KIT
    return BenchSettings(
        indicators=str(indicators).strip().lower(),
        indicators_explicit=explicit,
        voice_input=_flag(_dig(config, "ui", "voice_input")),
        speak_replies=_flag(_dig(config, "ui", "speak_replies")),
        tts_provider=_text(_dig(config, "tts", "provider")),
        piper_voice=_text(_dig(config, "tts", "piper", "voice")),
        piper_voices_dir=_text(_dig(config, "tts", "piper", "voices_dir")),
        skin=_text(_dig(config, "display", "skin")),
        skin_mode=dos.normalise_mode(_dig(config, "ui", "skin_mode")),
        dos_phosphor=dos.get_phosphor(_dig(config, "ui", "dos", "phosphor")).name,
        dos_glow=dos.clamp_glow(_dig(config, "ui", "dos", "glow")),
        # Both default to on: they are what makes the mode look like the thing
        # it is named after, and a reader who does not want them is one who
        # went looking for the switch.
        dos_scanlines=_flag(_dig(config, "ui", "dos", "scanlines"), default=True),
        dos_block_cursor=_flag(
            _dig(config, "ui", "dos", "block_cursor"), default=True
        ),
        # Off out of the box, on the fold's own argument; the switch on PANEL
        # is for the reader who wants to watch the work as it happens.
        workings_open=_flag(_dig(config, "ui", "workings_open"), default=False),
        # On out of the box: hiding the bar is the deliberate act.
        scrollbars=_flag(_dig(config, "ui", "scrollbars"), default=True),
        image_input_mode=image_mode(_dig(config, "agent", "image_input_mode")),
        # Stored verbatim rather than resolved to a known name: a font is
        # named by a path or by whatever the file is called, and neither is a
        # value this module can have a list of. What it *cannot* resolve is
        # reported by the console instead of being silently swapped for the
        # default, which would have looked like a font that loaded and then
        # did nothing.
        typeface=_text(_dig(config, "ui", "typeface")) or DEFAULT_TYPEFACE,
        typeface_rows=clamp_rows(_dig(config, "ui", "typeface_rows")),
        fill_margin=_flag(_dig(config, "ui", "fill_margin"), default=True),
        resource_monitor=_flag(_dig(config, "ui", "resource_monitor"), default=True),
        # A style that is not one of the six — a typo, one from a later
        # version — draws as the default rather than refusing to draw.
        resource_style=normalise_style(_dig(config, "ui", "resource_style")),
        # Both off out of the box: skipping an approval and handing over a
        # password are things a reader does on purpose, never by default.
        unlock=_flag(_dig(config, "ui", "unlock"), default=False),
        sudo_unlock=_flag(_dig(config, "ui", "sudo_unlock"), default=False),
        chatter=read_chatter(_dig(config, "ui", "chatter")),
        loop_detect=read_loop_settings(_dig(config, "ui", "loop_detect")),
        name=naming.normalise_name(_dig(config, "ui", "name")),
        # ``is True``, exactly as the agent reads it (agent_init), so the
        # switch never shows a state the agent is not in.
        preserve_thinking=_dig(config, "agent", "preserve_thinking") is True,
        reasoning=reasoning_level(config),
        model_target=model_target(config),
        recent_models=read_recent(_dig(config, "ui", "recent_models")),
        schedule_view=_flag(_dig(config, "ui", "schedule_view"), default=False),
    )


def reasoning_level(config: Any, model: str = "") -> str:
    """The reasoning level the agent resolves for ``model``, as one word.

    Through :func:`curie_constants.resolve_reasoning_config` — the one
    chokepoint every surface resolves it with, per-model override first —
    so the PANEL shows exactly what the agent will send. ``none`` when
    thinking is off, the level when one is set, "" when nothing is (the
    provider's own default). ``model`` defaults to the configured one.
    """
    try:
        from curie_constants import resolve_reasoning_config

        resolved = resolve_reasoning_config(config if isinstance(config, dict) else {}, model)
    except Exception:
        return ""
    if not isinstance(resolved, dict):
        return ""
    if resolved.get("enabled") is False:
        return "none"
    return str(resolved.get("effort") or "").strip().lower()


def reasoning_write_key(config: Any, model: str) -> str:
    """The ``agent.reasoning_overrides`` key that decides ``model``, or "".

    "" means the global ``agent.reasoning_effort`` decides it, and that is
    the key the THINKING block writes. A model with an override of its own
    is written there instead: writing the global key would change nothing
    the model ever sees.
    """
    try:
        from curie_constants import matching_reasoning_override_key

        overrides = _dig(config, "agent", "reasoning_overrides")
        return matching_reasoning_override_key(model, overrides) or ""
    except Exception:
        return ""


def image_mode(value: Any) -> str:
    """``agent.image_input_mode`` normalised; anything unknown reads ``auto``.

    The same reading the agent gives it (``agent.image_routing``), so the
    switch never shows a state the agent is not in.
    """
    text = str(value or "").strip().lower()
    return text if text in IMAGE_MODES else "auto"


def read_chatter(node: Any) -> ChatterSettings:
    """``ui.chatter``, every field defaulted or clamped into range."""
    node = node if isinstance(node, dict) else {}
    defaults = ChatterSettings()
    voice = _text(node.get("voice")).lower()
    return ChatterSettings(
        enabled=_flag(node.get("enabled"), default=defaults.enabled),
        board_speaker=_flag(node.get("board_speaker"), default=defaults.board_speaker),
        voice=voice if voice in CHATTER_VOICES else defaults.voice,
        pitch=clamp_setting("pitch", node.get("pitch", defaults.pitch)),
        volume=clamp_setting("volume", node.get("volume", defaults.volume)),
        speed=clamp_setting("speed", node.get("speed", defaults.speed)),
        match_stream=_flag(node.get("match_stream"), default=defaults.match_stream),
        wobble=clamp_setting("wobble", node.get("wobble", defaults.wobble)),
        thinking=_flag(node.get("thinking"), default=defaults.thinking),
        tools=_flag(node.get("tools"), default=defaults.tools),
        writing=_flag(node.get("writing"), default=defaults.writing),
    )


def restore_active_skin(settings: BenchSettings | None = None) -> str:
    """Load the saved skin into the skin engine. Returns the name in force.

    The console is reached through ``curie ui``, which does not go through the
    classic CLI's start-up — and the skin engine is initialised from config
    *there*, in ``cli.py``. So the console began every run on the built-in
    default no matter what had been chosen, and a skin picked on the PANEL
    pane lasted exactly as long as the process did: applied, saved, and then
    ignored on the way back in.

    Total, like every other read here: an unreadable config, a skin that has
    since been deleted, or a skin engine that will not import all resolve to
    "whatever is already active" rather than stopping the console.
    """
    settings = settings if settings is not None else read_settings()
    try:
        from curie_cli.skin_engine import get_active_skin_name, set_active_skin
    except Exception:
        return ""
    wanted = settings.skin.strip()
    if not wanted:
        try:
            return str(get_active_skin_name() or "")
        except Exception:
            return ""
    try:
        set_active_skin(wanted)
        return wanted
    except Exception:
        # A skin that was removed since it was chosen. The console keeps the
        # default rather than refusing to start over an appearance setting.
        try:
            return str(get_active_skin_name() or "")
        except Exception:
            return ""


def _flag(value: Any, default: bool = False) -> bool:
    """A stored switch position, with a documented default when it is unset.

    ``default`` matters because not every switch is off out of the box:
    reading a missing scanline preference as "off" would open the DOS mode
    with the one effect its name promises already disabled.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
        return default
    if value is None:
        return default
    return False


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


# ── Writing ──────────────────────────────────────────────────────────────


def write_setting(dotted_key: str, value: Any) -> str:
    """Persist one preference. Returns "" on success, or why it could not.

    A string rather than an exception because every caller is a keypress: the
    console has one place it puts a failure (the notice line) and no use for
    a traceback. A managed install, a read-only home and a config file
    someone is editing by hand all land here as a sentence.
    """
    try:
        from curie_cli.config import load_config, save_config
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        return f"config unavailable ({type(exc).__name__})"

    try:
        config = load_config()
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        return f"config could not be read ({type(exc).__name__}: {exc})"

    node = config if isinstance(config, dict) else {}
    parts = dotted_key.split(".")
    for key in parts[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[parts[-1]] = value

    # A managed install and a stripped managed key both make ``save_config``
    # print, and the console is occupying the alternate screen — a stray line
    # of stdout lands in the middle of the panel and stays there until the
    # next full repaint. Captured, and reported through the notice line like
    # everything else.
    said = io.StringIO()
    try:
        with redirect_stdout(said), redirect_stderr(said):
            # merge_existing keeps sections this console never looked at: the
            # console writes three keys and must not be the reason a
            # hand-edited gateway block disappears.
            save_config(config, merge_existing=True)
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        return f"could not be saved ({type(exc).__name__}: {exc})"
    spoke = " ".join(said.getvalue().split())
    if spoke and "managed" in spoke.lower():
        return spoke[:200]
    return ""


def write_model_target(
    provider: str,
    model: str,
    base_url: str = "",
    recent: "list | None" = None,
) -> "tuple[str, str]":
    """Persist the model new conversations start on.

    Returns ``(problem, warning)``: why it could not be saved ("" when it
    was), and anything the writer had to say about it — the cron-drift
    warning that unpinned scheduled jobs will now refuse to run, which the
    console shows rather than loses.

    The same three targeted writes ``/model --global`` makes on the TUI
    (``tui_gateway.server._persist_model_switch``): ``model.default``,
    ``model.provider`` and ``model.base_url``, each written in place by the
    round-trip YAML writer so comments, ordering and every sibling key under
    ``model:`` survive (#48305). A switch to a provider with no URL of its
    own clears ``model.base_url`` rather than leaving the previous host
    there to route the new model at. ``recent``, when given, is written as
    ``ui.recent_models`` in the same pass, by the same writer — so a model
    swap leaves the user's comments and ordering exactly as it found them.
    Output from the writer's cron-drift
    warning is captured, like :func:`write_setting`'s, because the console
    is occupying the screen it would print to.
    """
    try:
        from curie_constants import get_curie_home
        from utils import atomic_roundtrip_yaml_update
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        return f"config unavailable ({type(exc).__name__})", ""

    path = get_curie_home() / "config.yaml"
    said = io.StringIO()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with redirect_stdout(said), redirect_stderr(said):
            writes = [
                (KEY_MODEL_DEFAULT, model),
                (KEY_MODEL_PROVIDER, provider),
                (KEY_MODEL_BASE_URL, base_url or None),
            ]
            if recent is not None:
                writes.append((KEY_RECENT_MODELS, [dict(entry) for entry in recent]))
            for key, value in writes:
                atomic_roundtrip_yaml_update(path, key, value)
            try:
                os.chmod(path, 0o600)
            except (OSError, NotImplementedError):
                pass
            try:
                from curie_cli.config import (
                    warn_unpinned_cron_jobs_after_model_config_change,
                )

                warn_unpinned_cron_jobs_after_model_config_change(
                    KEY_MODEL_DEFAULT, model
                )
                warn_unpinned_cron_jobs_after_model_config_change(
                    KEY_MODEL_PROVIDER, provider
                )
            except Exception:
                pass
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        return f"could not be saved ({type(exc).__name__}: {exc})", ""
    return "", " ".join(said.getvalue().split())[:400]


# ── Piper voices ─────────────────────────────────────────────────────────


def piper_voices_dir(settings: BenchSettings | None = None) -> Path:
    """The folder Piper voices are kept in, honouring an explicit override.

    Resolved without importing ``tools.tts_tool``: that module pulls in the
    whole synthesis stack, which is several seconds and a pile of optional
    dependencies to answer a question about a directory listing.
    """
    settings = settings if settings is not None else read_settings()
    if settings.piper_voices_dir:
        return Path(settings.piper_voices_dir).expanduser()
    try:
        from curie_constants import get_curie_dir

        return Path(get_curie_dir("cache/piper-voices", "piper_voices_cache"))
    except Exception:
        return Path.home() / ".curie" / "cache" / "piper-voices"


def list_piper_voices(settings: BenchSettings | None = None) -> List[PiperVoice]:
    """Every voice model in the folder, newest-looking name order.

    Recursive, because ``piper.download_voices`` will happily nest by
    language, and a voice the user can see in the folder but not in the
    settings table would read as a bug in the console.
    """
    folder = piper_voices_dir(settings)
    try:
        if not folder.is_dir():
            return []
        found = sorted(folder.rglob(f"*{VOICE_SUFFIX}"))
    except Exception:
        # An unreadable folder is an empty list with a reason the caller can
        # show; it is never a crash on the settings pane.
        return []

    voices: List[PiperVoice] = []
    for path in found:
        try:
            size = path.stat().st_size
        except Exception:
            size = 0
        metadata = path.with_name(path.name + ".json")
        voices.append(
            PiperVoice(
                name=path.name[: -len(VOICE_SUFFIX)],
                path=path,
                megabytes=round(size / (1024 * 1024), 1),
                ready=metadata.exists(),
            )
        )
    return voices


__all__ = [
    "BenchSettings",
    "IMAGE_MODES",
    "KEY_MODEL_BASE_URL",
    "KEY_MODEL_DEFAULT",
    "KEY_MODEL_PROVIDER",
    "KEY_NAME",
    "KEY_PRESERVE_THINKING",
    "KEY_REASONING_EFFORT",
    "KEY_REASONING_OVERRIDES",
    "KEY_RECENT_MODELS",
    "KEY_SCHEDULE_VIEW",
    "REASONING_LEVELS",
    "read_config",
    "reasoning_level",
    "reasoning_write_key",
    "write_model_target",
    "KEY_IMAGE_INPUT_MODE",
    "image_mode",
    "KEY_CHATTER_BOARD_SPEAKER",
    "KEY_CHATTER_ENABLED",
    "KEY_CHATTER_MATCH_STREAM",
    "KEY_CHATTER_PITCH",
    "KEY_CHATTER_SPEED",
    "KEY_CHATTER_THINKING",
    "KEY_CHATTER_TOOLS",
    "KEY_CHATTER_VOICE",
    "KEY_CHATTER_VOLUME",
    "KEY_CHATTER_WOBBLE",
    "KEY_DOS_BLOCK_CURSOR",
    "KEY_DOS_GLOW",
    "KEY_DOS_PHOSPHOR",
    "KEY_DOS_SCANLINES",
    "KEY_FILL_MARGIN",
    "KEY_INDICATORS",
    "KEY_LOOP_ANY_STEP",
    "KEY_LOOP_ENABLED",
    "KEY_LOOP_MAX_NUMBERS",
    "KEY_LOOP_MESSAGE",
    "KEY_LOOP_MIN_WORDS",
    "KEY_LOOP_NUMBER_LEAKS",
    "KEY_LOOP_NUMBER_MESSAGE",
    "KEY_LOOP_REPEATS",
    "KEY_LOOP_RESUMES",
    "KEY_LOOP_SCHEDULED",
    "KEY_RESOURCE_MONITOR",
    "KEY_RESOURCE_STYLE",
    "KEY_SUDO_UNLOCK",
    "KEY_UNLOCK",
    "KEY_SKIN",
    "KEY_SKIN_MODE",
    "KEY_PIPER_VOICE",
    "KEY_PIPER_VOICES_DIR",
    "KEY_SPEAK_REPLIES",
    "KEY_TTS_PROVIDER",
    "KEY_VOICE_INPUT",
    "PiperVoice",
    "list_piper_voices",
    "piper_voices_dir",
    "read_chatter",
    "read_settings",
    "restore_active_skin",
    "write_setting",
]
