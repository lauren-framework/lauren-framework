"""Contextvars-based logging context."""

from __future__ import annotations

import asyncio

import pytest

from lauren.logging import (
    bind_context,
    clear_context,
    get_context,
    reset_context,
    scope,
)


class TestBindAndGet:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_initial_context_is_empty(self):
        assert get_context() == {}

    def test_bind_adds_keys(self):
        bind_context(a=1, b=2)
        assert get_context() == {"a": 1, "b": 2}

    def test_bind_is_additive(self):
        bind_context(a=1)
        bind_context(b=2)
        assert get_context() == {"a": 1, "b": 2}

    def test_bind_overwrites_same_key(self):
        bind_context(a=1)
        bind_context(a=2)
        assert get_context() == {"a": 2}

    def test_get_context_returns_a_copy(self):
        bind_context(a=1)
        snap = get_context()
        snap["a"] = "tampered"
        assert get_context() == {"a": 1}

    def test_clear_empties_everything(self):
        bind_context(a=1, b=2, c=3)
        clear_context()
        assert get_context() == {}

    def test_clear_is_idempotent(self):
        clear_context()
        clear_context()
        assert get_context() == {}


class TestResetToken:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_reset_unwinds_one_bind(self):
        bind_context(a=1)
        token = bind_context(b=2)
        assert get_context() == {"a": 1, "b": 2}
        reset_context(token)
        assert get_context() == {"a": 1}

    def test_nested_resets(self):
        t1 = bind_context(a=1)
        t2 = bind_context(b=2)
        t3 = bind_context(c=3)
        reset_context(t3)
        assert get_context() == {"a": 1, "b": 2}
        reset_context(t2)
        assert get_context() == {"a": 1}
        reset_context(t1)
        assert get_context() == {}


class TestScope:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_scope_binds_and_restores(self):
        bind_context(outer=1)
        with scope(inner=2):
            assert get_context() == {"outer": 1, "inner": 2}
        assert get_context() == {"outer": 1}

    def test_scope_restores_on_exception(self):
        bind_context(outer=1)
        with pytest.raises(RuntimeError), scope(inner=2):
            raise RuntimeError("boom")
        # The inner binding rolled back even though the block raised.
        assert get_context() == {"outer": 1}


class TestAsyncIsolation:
    """Contextvars must not leak between asyncio tasks.

    This is the whole point of contextvars; if it ever broke we'd
    have request_ids cross-pollinating between concurrent requests.
    """

    @pytest.mark.asyncio
    async def test_tasks_have_independent_contexts(self):
        seen: dict[str, dict] = {}

        async def worker(name: str, value: int) -> None:
            bind_context(worker=name, value=value)
            await asyncio.sleep(0)  # yield so the other task runs
            seen[name] = get_context()

        await asyncio.gather(worker("a", 1), worker("b", 2))
        assert seen["a"] == {"worker": "a", "value": 1}
        assert seen["b"] == {"worker": "b", "value": 2}

    @pytest.mark.asyncio
    async def test_parent_bind_visible_in_child_task(self):
        # contextvars copies the parent context when a task starts.
        clear_context()
        bind_context(req="parent")
        seen = {}

        async def child():
            seen["ctx"] = get_context()

        # Use ensure_future so the task picks up the current context.
        await asyncio.create_task(child())
        assert seen["ctx"] == {"req": "parent"}
        clear_context()
