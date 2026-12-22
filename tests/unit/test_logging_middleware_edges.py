"""Edge-case unit tests for the request-logging middleware.

The integration tests in ``test_middleware.py`` drive a real Lauren app
through ``TestClient``. Those cover the happy paths. Here we exercise the
defensive / fallback branches of ``dispatch`` directly — ``state.set``
failure, ``call_next`` raising, header-echo edge cases, and
``extra_extractor`` failures — by driving the middleware with lightweight
fakes. The framework's ``@middleware`` decorator only marks the class (it
returns it unchanged), so the class returned by ``request_logging()`` can
be instantiated and dispatched directly.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren.logging import LogLevel, clear_context, get_context
from lauren.logging.middleware import request_logging


class _FakeHeaders:
    def __init__(self, initial: dict | None = None) -> None:
        self._d = dict(initial or {})

    def get(self, key: str, default: str | None = None):
        return self._d.get(key, default)


class _FakeState:
    def __init__(self, *, fail_set: bool = False, fail_setattr: bool = False) -> None:
        self._fail_set = fail_set
        self._fail_setattr = fail_setattr
        self._d: dict = {}

    def set(self, key: str, value: str) -> None:
        if self._fail_set:
            raise RuntimeError("state.set unavailable")
        self._d[key] = value

    def __setattr__(self, key: str, value: object) -> None:
        if key.startswith("_"):
            object.__setattr__(self, key, value)
        else:
            if self._fail_setattr:
                raise RuntimeError("setattr unavailable")
            self._d[key] = value


class _FakeRequest:
    def __init__(
        self,
        *,
        headers: dict | None = None,
        fail_state_set: bool = False,
        fail_state_setattr: bool = False,
    ) -> None:
        self.method = "GET"
        self.path = "/ping"
        self.headers = _FakeHeaders(headers)
        self.state = _FakeState(fail_set=fail_state_set, fail_setattr=fail_state_setattr)


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict | None = None,
        fail_with_header: bool = False,
    ) -> None:
        self.status = status
        self.headers = _FakeHeaders(headers)
        self._fail_with_header = fail_with_header

    def with_header(self, key: str, value: str) -> _FakeResponse:
        if self._fail_with_header:
            raise RuntimeError("with_header unavailable")
        self.headers._d[key] = value
        return self


class _FakeLog:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def _emit(self, level: str, message: str, **fields: object) -> None:
        self.calls.append((level, message, fields))

    def debug(self, message: str, **fields: object) -> None:
        self._emit("debug", message, **fields)

    def verbose(self, message: str, **fields: object) -> None:
        self._emit("verbose", message, **fields)

    def info(self, message: str, **fields: object) -> None:
        self._emit("info", message, **fields)

    def warn(self, message: str, **fields: object) -> None:
        self._emit("warn", message, **fields)

    def error(self, message: str, **fields: object) -> None:
        self._emit("error", message, **fields)

    def critical(self, message: str, **fields: object) -> None:
        self._emit("critical", message, **fields)


async def _ok(value: object) -> object:
    return value


def _run(coro) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# state.set fallback
# ---------------------------------------------------------------------------


class TestStateFallback:
    def setup_method(self) -> None:
        clear_context()

    def teardown_method(self) -> None:
        clear_context()

    def test_state_set_failure_falls_back_to_setattr(self):
        mw = request_logging()(_FakeLog())
        req = _FakeRequest(fail_state_set=True)
        resp = _FakeResponse()
        out = _run(mw.dispatch(req, lambda r: _ok(resp)))
        assert out is resp
        # The id was still recorded via the attribute-assignment fallback.
        assert req.state._d["request_id"]
        assert get_context() == {}

    def test_state_set_and_setattr_both_fail_are_swallowed(self):
        mw = request_logging()(_FakeLog())
        req = _FakeRequest(fail_state_set=True, fail_state_setattr=True)
        resp = _FakeResponse()
        out = _run(mw.dispatch(req, lambda r: _ok(resp)))
        # Neither write worked, but dispatch must not blow up.
        assert out is resp
        assert req.state._d == {}
        assert get_context() == {}


# ---------------------------------------------------------------------------
# Exception path (call_next raises)
# ---------------------------------------------------------------------------


class TestCallNextException:
    def setup_method(self) -> None:
        clear_context()

    def teardown_method(self) -> None:
        clear_context()

    async def _boom(self, request) -> None:
        raise ValueError("explode")

    def test_exception_logs_error_summary_and_reraises(self):
        log = _FakeLog()
        mw = request_logging()(log)
        with pytest.raises(ValueError, match="explode"):
            _run(mw.dispatch(_FakeRequest(), self._boom))
        assert len(log.calls) == 1
        level, message, fields = log.calls[0]
        assert level == "error"
        assert message == "request"
        assert fields["status"] == 500
        assert fields["method"] == "GET"
        assert fields["path"] == "/ping"
        assert isinstance(fields["duration_ms"], float)
        # Context is cleared even when the handler blows up.
        assert get_context() == {}

    def test_exception_extra_extractor_failure_marks_extra_error(self):
        log = _FakeLog()

        def bad_extractor(request, response, duration):
            raise RuntimeError("extractor boom")

        mw = request_logging(extra_extractor=bad_extractor)(log)
        with pytest.raises(ValueError):
            _run(mw.dispatch(_FakeRequest(), self._boom))
        assert log.calls[0][2]["extra_error"] is True

    def test_exception_path_with_log_summary_disabled(self):
        log = _FakeLog()
        mw = request_logging(log_summary=False)(log)
        with pytest.raises(ValueError, match="explode"):
            _run(mw.dispatch(_FakeRequest(), self._boom))
        # No summary emitted, but the exception still propagates.
        assert log.calls == []
        assert get_context() == {}


# ---------------------------------------------------------------------------
# Response header echo edge cases
# ---------------------------------------------------------------------------


class TestHeaderEcho:
    def setup_method(self) -> None:
        clear_context()

    def teardown_method(self) -> None:
        clear_context()

    def test_existing_response_header_is_not_overridden(self):
        mw = request_logging()(_FakeLog())
        resp = _FakeResponse(headers={"x-request-id": "pre-existing"})
        out = _run(mw.dispatch(_FakeRequest(), lambda r: _ok(resp)))
        assert out.headers.get("x-request-id") == "pre-existing"

    def test_with_header_failure_is_swallowed(self):
        mw = request_logging()(_FakeLog())
        resp = _FakeResponse(fail_with_header=True)
        out = _run(mw.dispatch(_FakeRequest(), lambda r: _ok(resp)))
        assert out is resp
        assert out.headers.get("x-request-id") is None


# ---------------------------------------------------------------------------
# Summary level selection + extra_extractor failure (success path)
# ---------------------------------------------------------------------------


class TestSummaryLevels:
    def setup_method(self) -> None:
        clear_context()

    def teardown_method(self) -> None:
        clear_context()

    def test_summary_uses_warn_level_for_4xx(self):
        log = _FakeLog()
        mw = request_logging()(log)
        _run(mw.dispatch(_FakeRequest(), lambda r: _ok(_FakeResponse(status=404))))
        level, _message, fields = log.calls[0]
        assert level == "warn"
        assert fields["status"] == 404

    def test_summary_uses_error_level_for_5xx(self):
        log = _FakeLog()
        mw = request_logging()(log)
        _run(mw.dispatch(_FakeRequest(), lambda r: _ok(_FakeResponse(status=503))))
        level, _message, fields = log.calls[0]
        assert level == "error"
        assert fields["status"] == 503

    def test_custom_4xx_level_is_honoured(self):
        log = _FakeLog()
        mw = request_logging(summary_level_4xx=LogLevel.CRITICAL)(log)
        _run(mw.dispatch(_FakeRequest(), lambda r: _ok(_FakeResponse(status=404))))
        assert log.calls[0][0] == "critical"

    def test_extra_extractor_failure_in_success_path_marks_extra_error(self):
        log = _FakeLog()

        def bad_extractor(request, response, duration):
            raise RuntimeError("boom")

        mw = request_logging(extra_extractor=bad_extractor)(log)
        out = _run(mw.dispatch(_FakeRequest(), lambda r: _ok(_FakeResponse())))
        assert out.status == 200
        assert log.calls[0][2]["extra_error"] is True
