"""The ``RedisStore`` people copy from ``skills/redis-caching/SKILL.md``."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

SKILL = Path(__file__).parents[2] / "skills" / "redis-caching" / "SKILL.md"


def redis_store_class() -> Any:
    block = re.search(r"## RedisStore\n\n```python\n(.*?)\n```", SKILL.read_text("utf-8"), re.DOTALL)
    assert block is not None, "the skill has no RedisStore"
    names: dict[str, Any] = {"__name__": "redis_store"}
    exec(compile(block[1], "RedisStore of the skill", "exec"), names)
    return names["RedisStore"]
