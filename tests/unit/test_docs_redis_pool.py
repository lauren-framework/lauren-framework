"""No example shows ``redis.from_url``.

Since redis-py 8 its pool raises ``MaxConnectionsError`` from the 101st command at the same time.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_no_example_uses_the_default_pool_of_redis_py() -> None:
    pages = [ROOT / "README.md", *(p for d in ("docs", "skills", "lauren") for p in (ROOT / d).rglob("*"))]
    found = [
        f"{page.relative_to(ROOT)}: {line.strip()}"
        for page in pages
        if page.suffix in {".md", ".py", ".txt"}
        for line in page.read_text("utf-8").splitlines()
        if re.search(r"\b[Rr]edis\.from_url\(", line)
    ]
    assert found == []
