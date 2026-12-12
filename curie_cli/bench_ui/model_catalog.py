"""The models the PANEL's MODEL list offers, and how picking one is asked for.

The list is the models this install already has set up — nothing is fetched,
so it fills instantly and an offline endpoint cannot stall it:

* **in force** — ``model.default`` on ``model.provider`` (and its
  ``model.base_url``), what every new conversation is built with;
* **named providers** — each ``providers:`` entry (and the legacy
  ``custom_providers:`` list), its default model and every model it lists,
  through the same normaliser the ``/model`` picker reads;
* **aliases** — ``model_aliases:`` and ``model.aliases``;
* **fallbacks** — the ``fallback_providers`` chain;
* **recent** — ``ui.recent_models``, the models picked here before, newest
  first. This is what keeps a bare custom endpoint (one that lives only in
  ``model:``) reachable after swapping away from it: without it, the model a
  reader came from could vanish from the list the moment they left it.

Picking one is not done here. :func:`switch_request` says how a row is
reached — through the same runtime resolver the console builds its agent
with at start-up, or, for an alias, through the ``/model`` pipeline that owns
an alias's own URL and key — so the console has no second idea of how a
model is reached, and a swapped agent is the agent a fresh start would build
from what the swap writes down.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, List, Mapping, Optional, Tuple

#: How many models ``ui.recent_models`` keeps.
RECENT_LIMIT = 8

#: The order sources are listed in, and the word each is shown with.
SOURCE_LABELS = {
    "current": "in force",
    "provider": "provider",
    "alias": "alias",
    "fallback": "fallback",
    "recent": "recent",
}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _url(value: Any) -> str:
    return _text(value).rstrip("/")


@dataclass(frozen=True)
class ModelChoice:
    """One row of the MODEL list.

    ``provider`` is what the row is resolved through: a provider slug
    (``openrouter``), a named provider's key (``local``), or ``custom`` for
    an endpoint that is only a URL. ``model`` is the model id — for an alias
    row, the model the alias names, with ``alias`` holding the alias itself.
    ``key_env`` names the environment variable a fallback entry reads its key
    from; a key itself is never held here.
    """

    provider: str
    model: str
    base_url: str = ""
    source: str = "current"
    where: str = ""
    alias: str = ""
    key_env: str = ""

    @property
    def identity(self) -> Tuple[str, str, str]:
        return (self.provider.lower(), self.model.lower(), _url(self.base_url).lower())

    def same_route(self, other: "ModelChoice") -> bool:
        """Whether two rows reach the same model the same way.

        A row without a URL matches one with: ``model.base_url`` is often
        left out for a named provider whose block carries the URL, and the
        two are one model, not two.
        """
        a, b = self.identity, other.identity
        if a[0] != b[0] or a[1] != b[1]:
            return False
        return not a[2] or not b[2] or a[2] == b[2]

    def as_recent(self) -> dict:
        """The row as ``ui.recent_models`` stores it — no credentials."""
        out = {"provider": self.provider, "model": self.model}
        if self.base_url:
            out["base_url"] = self.base_url
        return out

    def describe(self) -> str:
        """``model on provider`` — how the notice line names it."""
        return f"{self.model} on {self.provider}" if self.provider else self.model


# ── Reading the config ───────────────────────────────────────────────────


def model_target(config: Any) -> Tuple[str, str, str]:
    """``(provider, model, base_url)`` from the config's ``model:`` block."""
    cfg = config if isinstance(config, Mapping) else {}
    model_cfg = cfg.get("model")
    if isinstance(model_cfg, str):
        return ("", model_cfg.strip(), "")
    if not isinstance(model_cfg, Mapping):
        return ("", "", "")
    return (
        _text(model_cfg.get("provider")),
        _text(model_cfg.get("default")) or _text(model_cfg.get("model")),
        _url(model_cfg.get("base_url")),
    )


def read_recent(raw: Any) -> Tuple[dict, ...]:
    """``ui.recent_models`` made safe: only well-formed entries, capped."""
    if not isinstance(raw, (list, tuple)):
        return ()
    out: List[dict] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        provider, model = _text(entry.get("provider")), _text(entry.get("model"))
        if not provider or not model:
            continue
        row = {"provider": provider, "model": model}
        base_url = _url(entry.get("base_url"))
        if base_url:
            row["base_url"] = base_url
        out.append(row)
        if len(out) >= RECENT_LIMIT:
            break
    return tuple(out)


def remember(recent: Iterable[Mapping], choice: ModelChoice) -> List[dict]:
    """``ui.recent_models`` with ``choice`` moved to the front."""
    picked = choice.as_recent()
    kept = [picked]
    for entry in read_recent(list(recent or ())):
        other = ModelChoice(
            provider=entry["provider"],
            model=entry["model"],
            base_url=entry.get("base_url", ""),
        )
        if other.same_route(choice):
            continue
        kept.append(dict(entry))
        if len(kept) >= RECENT_LIMIT:
            break
    return kept


def _provider_entries(config: Mapping) -> Iterable[ModelChoice]:
    try:
        from curie_cli.config import get_compatible_custom_providers

        entries = get_compatible_custom_providers(dict(config))
    except Exception:
        return
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        key = _text(entry.get("provider_key")) or _text(entry.get("name"))
        base_url = _url(entry.get("base_url"))
        if not key:
            continue
        models: List[str] = []
        default = _text(entry.get("model"))
        if default:
            models.append(default)
        listed = entry.get("models")
        if isinstance(listed, Mapping):
            models.extend(str(m).strip() for m in listed if str(m).strip())
        elif isinstance(listed, (list, tuple)):
            models.extend(str(m).strip() for m in listed if isinstance(m, str) and m.strip())
        for model in dict.fromkeys(models):
            yield ModelChoice(
                provider=key,
                model=model,
                base_url=base_url,
                source="provider",
                where=f"providers.{key}",
            )


def _alias_entries(config: Mapping) -> Iterable[ModelChoice]:
    aliases = config.get("model_aliases")
    if isinstance(aliases, Mapping):
        for name, entry in aliases.items():
            if not isinstance(entry, Mapping):
                continue
            model = _text(entry.get("model"))
            if not model:
                continue
            yield ModelChoice(
                provider=_text(entry.get("provider")) or "custom",
                model=model,
                base_url=_url(entry.get("base_url")),
                source="alias",
                where=f"alias {str(name).strip().lower()}",
                alias=str(name).strip().lower(),
            )
    model_cfg = config.get("model")
    simple = model_cfg.get("aliases") if isinstance(model_cfg, Mapping) else None
    if not isinstance(simple, Mapping):
        return
    current = _text(model_cfg.get("provider")) if isinstance(model_cfg, Mapping) else ""
    for name, value in simple.items():
        alias = str(name).strip().lower()
        if not alias:
            continue
        if isinstance(value, Mapping):
            model = _text(value.get("model"))
            provider = _text(value.get("provider")) or current or "custom"
            base_url = _url(value.get("base_url"))
        elif isinstance(value, str) and value.strip():
            text = value.strip()
            provider, _, model = text.partition("/") if "/" in text else (current, "", text)
            provider, model, base_url = provider.strip() or current, model.strip(), ""
        else:
            continue
        if model:
            yield ModelChoice(
                provider=provider,
                model=model,
                base_url=base_url,
                source="alias",
                where=f"alias {alias}",
                alias=alias,
            )


def _fallback_entries(config: Mapping) -> Iterable[ModelChoice]:
    try:
        from curie_cli.fallback_config import get_fallback_chain

        chain = get_fallback_chain(dict(config))
    except Exception:
        return
    for index, entry in enumerate(chain or (), start=1):
        yield ModelChoice(
            provider=_text(entry.get("provider")),
            model=_text(entry.get("model")),
            base_url=_url(entry.get("base_url")),
            source="fallback",
            where=f"fallback #{index}",
            key_env=_text(entry.get("key_env") or entry.get("api_key_env")),
        )


def configured_models(config: Any, recent: Any = None) -> List[ModelChoice]:
    """Every model this install has set up, in force first, without repeats.

    ``recent`` is ``ui.recent_models``; read from ``config`` when not given.
    A model reachable two ways is listed once, under the first source that
    names it — the order above — so the row says where it is configured,
    not merely where it was last seen.
    """
    cfg = config if isinstance(config, Mapping) else {}
    rows: List[ModelChoice] = []

    def add(choice: Optional[ModelChoice]) -> None:
        if choice is None or not choice.model or not choice.provider:
            return
        if any(row.same_route(choice) for row in rows):
            return
        rows.append(choice)

    provider, model, base_url = model_target(cfg)
    if model:
        add(ModelChoice(
            provider=provider or "auto",
            model=model,
            base_url=base_url,
            source="current",
            where="model.default",
        ))
    for choice in _provider_entries(cfg):
        add(choice)
    for choice in _alias_entries(cfg):
        add(choice)
    for choice in _fallback_entries(cfg):
        add(choice)
    if recent is None:
        ui_cfg = cfg.get("ui")
        recent = ui_cfg.get("recent_models") if isinstance(ui_cfg, Mapping) else None
    for entry in read_recent(recent):
        add(ModelChoice(
            provider=entry["provider"],
            model=entry["model"],
            base_url=entry.get("base_url", ""),
            source="recent",
            where="picked here",
        ))
    return rows


def in_force(rows: Iterable[ModelChoice], provider: Any, model: Any,
             base_url: Any, requested: Any = "") -> int:
    """The index of the row the agent is on now, or -1.

    The agent's ``provider`` is what it resolved to (``custom`` for every
    named endpoint) and ``requested`` is what it was asked for (``local``),
    so a row matches either.
    """
    names = {_text(provider).lower(), _text(requested).lower()} - {""}
    wanted_model = _text(model).lower()
    url = _url(base_url).lower()
    for index, row in enumerate(rows):
        r_provider, r_model, r_url = row.identity
        if r_model != wanted_model:
            continue
        if names and r_provider not in names and r_provider != "auto":
            continue
        if r_url and url and r_url != url:
            continue
        return index
    return -1


# ── Asking for it ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SwitchRequest:
    """How the console reaches the model a row names.

    An alias row is asked for by name through
    :func:`curie_cli.model_switch.switch_model` — the ``/model`` pipeline,
    which owns an alias's own URL and credential. Every other row is
    resolved with :func:`curie_cli.runtime_provider.resolve_runtime_provider`
    the way the console builds its agent at start-up
    (``agent_bridge._build_agent``): ``requested`` is the provider as config
    names it, ``base_url``/``api_key`` the explicit endpoint and key when the
    row carries them. So the agent a swap leaves on the bench is the agent a
    fresh start would build from what the swap writes down.

    ``persist_base_url`` is what ``model.base_url`` should hold afterwards:
    the URL for an endpoint that is nothing but a URL, and nothing when the
    provider's own block (or the built-in provider) supplies it.
    """

    model: str
    requested: str = ""
    base_url: str = ""
    api_key: str = ""
    alias: str = ""
    persist_base_url: str = ""


def switch_request(choice: ModelChoice) -> SwitchRequest:
    """How to reach ``choice`` — see :class:`SwitchRequest`."""
    if choice.alias:
        return SwitchRequest(model=choice.model, alias=choice.alias)
    provider = choice.provider.strip() or "auto"
    if choice.source == "current":
        # The configured default: the resolver reads ``model.base_url`` (and
        # ``model.api_key``) from config itself, exactly as at start-up.
        return SwitchRequest(
            model=choice.model,
            requested=provider,
            persist_base_url=choice.base_url,
        )
    if choice.source == "provider":
        # A named provider: its block supplies the URL, key and extra_body.
        return SwitchRequest(model=choice.model, requested=provider)
    # A fallback or a recent pick: its own URL, when it has one, and a
    # fallback's own key variable.
    return SwitchRequest(
        model=choice.model,
        requested=provider,
        base_url=choice.base_url,
        api_key=_entry_key(choice),
        persist_base_url=choice.base_url,
    )


def _entry_key(choice: ModelChoice) -> str:
    """The key a fallback entry names with ``key_env``, or "" to resolve."""
    if not choice.key_env:
        return ""
    try:
        from agent.secret_scope import get_secret

        return (get_secret(choice.key_env) or "").strip()
    except Exception:
        return ""


__all__ = [
    "ModelChoice",
    "RECENT_LIMIT",
    "SOURCE_LABELS",
    "SwitchRequest",
    "configured_models",
    "in_force",
    "model_target",
    "read_recent",
    "remember",
    "switch_request",
]
