"""``Cache-Control`` directives: validation, serialization and ``Vary`` merging.

The directive vocabulary is RFC 9111 §5.2 plus ``immutable`` (RFC 8246) and
``stale-while-revalidate`` / ``stale-if-error`` (RFC 5861). Keyword names are
the directive names with ``-`` written ``_`` (``max_age`` is ``max-age``).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Iterable, Mapping

#: Serialization order of the valueless directives and the delta-seconds ones.
_FLAGS: tuple[str, ...] = (
    "public",
    "private",
    "no_cache",
    "no_store",
    "must_revalidate",
    "proxy_revalidate",
    "immutable",
    "no_transform",
)
_AGES: tuple[str, ...] = ("max_age", "s_maxage", "stale_while_revalidate", "stale_if_error")
_ORDER: tuple[str, ...] = (
    "public",
    "private",
    "no_cache",
    "no_store",
    "max_age",
    "s_maxage",
    "stale_while_revalidate",
    "stale_if_error",
    "must_revalidate",
    "proxy_revalidate",
    "immutable",
    "no_transform",
)
DIRECTIVES: frozenset[str] = frozenset(_ORDER)

#: Freshness directives that contradict ``no-store`` ("never keep a copy").
_FRESHNESS = ("max_age", "s_maxage", "stale_while_revalidate", "stale_if_error", "immutable", "public")


def _name(key: str) -> str:
    return key.replace("_", "-")


def normalize_directives(directives: Mapping[str, Any]) -> dict[str, Any]:
    """Validate ``directives`` and return the canonical mapping (flags ``True``, ages ``int``).

    Raises :class:`ValueError` for an unknown name, a wrong type, a negative
    age or a contradictory combination (``public`` with ``private``,
    ``no-store`` with a freshness directive). ``False`` / ``None`` values drop
    the directive, so a layer can switch one off (``immutable=False``).
    """
    out: dict[str, Any] = {}
    for key, value in directives.items():
        if key not in DIRECTIVES:
            raise ValueError(
                f"unknown Cache-Control directive {key!r}; use one of: {', '.join(sorted(DIRECTIVES))}"
            )
        if value is None or value is False:
            continue
        if key in _FLAGS:
            if value is not True:
                raise ValueError(f"Cache-Control {_name(key)} takes True or False, got {value!r}")
            out[key] = True
            continue
        if isinstance(value, timedelta):
            value = int(value.total_seconds())
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Cache-Control {_name(key)} takes whole seconds (an int), got {value!r}")
        if value < 0:
            raise ValueError(f"Cache-Control {_name(key)} must not be negative, got {value}")
        out[key] = value
    if "public" in out and "private" in out:
        raise ValueError("Cache-Control cannot be both public and private")
    if "no_store" in out:
        clash = [_name(key) for key in _FRESHNESS if key in out]
        if clash:
            raise ValueError(f"Cache-Control no-store contradicts {', '.join(clash)}")
    return out


def serialize_directives(directives: Mapping[str, Any]) -> str:
    """Render already-normalized ``directives`` as a ``Cache-Control`` value (stable order)."""
    parts: list[str] = []
    for key in _ORDER:
        value = directives.get(key)
        if value is None:
            continue
        parts.append(_name(key) if value is True else f"{_name(key)}={value}")
    return ", ".join(parts)


def build_cache_control(directives: Mapping[str, Any]) -> str:
    """Validate and serialize ``directives``; raises :class:`ValueError` when none remain."""
    normalized = normalize_directives(directives)
    if not normalized:
        raise ValueError("Cache-Control needs at least one directive")
    return serialize_directives(normalized)


def has_directive(value: str | None, directive: str) -> bool:
    """Whether the ``Cache-Control`` field ``value`` carries ``directive`` (case-insensitive)."""
    if not value:
        return False
    target = directive.lower()
    return any(part.strip().split("=", 1)[0].strip().lower() == target for part in value.split(","))


def merge_vary(existing: Iterable[str], names: Iterable[str]) -> str:
    """Merge ``Vary`` field names: case-insensitive, de-duplicated, first spelling kept.

    ``*`` (the response varies on everything) absorbs every other name.
    """
    seen: dict[str, str] = {}
    for line in (*existing, *names):
        for token in str(line).split(","):
            token = token.strip()
            if token:
                seen.setdefault(token.lower(), token)
    if "*" in seen:
        return "*"
    return ", ".join(seen.values())
