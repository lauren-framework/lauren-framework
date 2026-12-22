"""End-to-end request-log tests through the Lauren TestClient."""

from __future__ import annotations

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient

from lauren.middlewares import request_id, request_log


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}


class _Sink:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def __call__(self, record: dict) -> None:
        self.records.append(record)


class TestRequestLogIntegration:
    def test_request_emits_log_record(self):
        sink = _Sink()

        @module(controllers=[Api])
        class App:
            pass

        client = TestClient(LaurenFactory.create(App, global_middlewares=[request_log(emit=sink)]))
        r = client.get("/ping")
        assert r.status_code == 200
        assert len(sink.records) == 1
        rec = sink.records[0]
        assert rec["method"] == "GET"
        assert rec["path"] == "/ping"
        assert rec["status"] == 200

    def test_request_id_appears_in_log_when_paired(self):
        sink = _Sink()

        @module(controllers=[Api])
        class App:
            pass

        client = TestClient(
            LaurenFactory.create(
                App,
                # Order matters: request_id must run BEFORE request_log so
                # the log middleware can read the ID off request.state.
                global_middlewares=[request_id(), request_log(emit=sink)],
            )
        )
        client.get("/ping")
        # The log record sees the rid because request_id stamped state first.
        assert len(sink.records) == 1
        assert sink.records[0]["request_id"] != "-"
