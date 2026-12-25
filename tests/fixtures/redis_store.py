"""The Redis code people copy from the guides and skills."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[2]


def documented(
    page: str, name: str, *, url: str = "redis://localhost:6379/0", **given: Any
) -> dict[str, Any]:
    """Run the Python block of ``page`` that defines the class ``name``; return everything it defines.

    The block connects to ``url`` instead of localhost. ``given`` are names the page takes for granted.
    """
    blocks = re.findall(
        r"^```python[^\n]*\n(.*?)\n```", (ROOT / page).read_text("utf-8"), re.DOTALL | re.MULTILINE
    )
    (block,) = [b for b in blocks if f"\nclass {name}:" in f"\n{b}"]
    names: dict[str, Any] = {"__name__": "documented", **given}
    source = re.sub(r"redis://localhost:6379(/0)?", url, block)
    exec(compile(source, f"{name} of {page}", "exec"), names)
    return names


def redis_store_class() -> Any:
    return documented("skills/redis-caching/SKILL.md", "RedisStore")["RedisStore"]
