"""Fail unless exactly the packages of an extra can be imported: ``python scripts/check_extras.py [pydantic|msgspec|full]``.

The ``extras-matrix`` job of ``.github/workflows/tests.yml`` runs it before the tests. Its other dependencies can bring in
a package that the job is meant to test without.
"""

from __future__ import annotations

import importlib
import sys

PACKAGES = ("pydantic", "msgspec", "orjson")
EXTRAS = {"": set(), "pydantic": {"pydantic"}, "msgspec": {"msgspec"}, "full": {"pydantic", "msgspec"}}


def _importable(name: str) -> bool:
    try:
        importlib.import_module(name)
    except ImportError:
        return False
    return True


def main(extra: str) -> int:
    expected = EXTRAS[extra]
    found = {name for name in PACKAGES if _importable(name)}
    print(f"extras={extra!r}: found {sorted(found)}, expected {sorted(expected)}")
    return 0 if found == expected else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
