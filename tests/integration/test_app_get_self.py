"""``@app.get`` leaves the function it registers alone, also one whose first parameter is ``self``."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import Lauren, use_guards
from lauren.testing import TestClient


class Deny:
    async def can_activate(self, ctx: Any) -> bool:
        return False


async def with_self(self, item: int) -> dict:
    return {"item": item, "self": type(self).__name__}


def sync_with_self(self, item: int) -> dict:
    return {"item": item, "self": type(self).__name__}


async def without_self(item: int) -> dict:
    return {"item": item, "self": "_LaurenAppController"}


@pytest.mark.parametrize("function", [with_self, sync_with_self, without_self])
def test_registering_a_function_does_not_change_it(function: Any) -> None:
    before = (function.__name__, function.__qualname__, dict(function.__dict__))

    for _ in range(2):  # one function in two applications, on two routes of each
        app = Lauren()
        app.get("/a/{item}")(function)
        app.get("/b/{item}")(function)
        with TestClient(app) as client:
            for path in ("/a/1", "/b/1"):
                assert client.get(path).json() == {"item": 1, "self": "_LaurenAppController"}

    assert (function.__name__, function.__qualname__, dict(function.__dict__)) == before


def test_decorators_on_a_function_with_self_still_apply() -> None:
    app = Lauren()

    @app.get("/denied")
    @use_guards(Deny)
    async def denied(self) -> dict:
        return {}

    with TestClient(app) as client:
        assert client.get("/denied").status_code == 403
