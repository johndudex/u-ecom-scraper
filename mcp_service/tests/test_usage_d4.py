"""D4 — usage accounting: every call is a row, mirror-first, eager-safe.

N calls (successful tools/calls + one deliberately FAILING call + one
tools/list) must produce EXACTLY N rows through the usage path, with the
closed field set (contract §5), the ``__list__`` row present, and eager
flush honored — rows are POSTed before the call's response returns, so no
sleeps are needed anywhere in this file.

Also pinned here:
  * the mirror log line's EXACT field set (batch-row fields + ts) and that
    it never carries credential material;
  * bounded retry (3 attempts) then drop+count when the seam is down, with
    mirror lines still written (dropped rows stay reconcilable);
  * endpoint-reported ``dropped > 0`` is logged, not just counted.
"""

from __future__ import annotations

import json
import logging

import httpx

from mcp_service.tests import server_harness as h

ROW_FIELDS = {"token_id", "tool", "ok", "error_class", "latency_ms", "call_id"}
MIRROR_FIELDS = ROW_FIELDS | {"ts"}


def _status_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/jobs/999999999"):
        return httpx.Response(
            404, json={"code": "not_found", "message": "Job 999999999 does not exist"}
        )
    return httpx.Response(200, json={"job_id": 1, "state": "inprogress"})


def _tokens() -> dict:
    return {h.TOK_A: h.active_body(42, ["get_job_status", "list_jobs"])}


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


async def _make_calls(server) -> None:
    async with server.client() as client:
        await server.initialize(client, h.TOK_A)
        ok1 = await server.rpc(
            client, "tools/call", {"name": "get_job_status", "arguments": {"job_id": 1}}, h.TOK_A
        )
        assert ok1.payload["result"]["isError"] is False
        ok2 = await server.rpc(
            client, "tools/list", {}, h.TOK_A
        )
        assert ok2.payload["result"]["tools"]
        ok3 = await server.rpc(
            client, "tools/call", {"name": "list_jobs", "arguments": {}}, h.TOK_A
        )
        assert ok3.payload["result"]["isError"] is False
        failing = await server.rpc(
            client,
            "tools/call",
            {"name": "get_job_status", "arguments": {"job_id": 999999999}},
            h.TOK_A,
        )
        # The deliberately failing call: partner 404 -> isError result.
        assert failing.payload["result"]["isError"] is True


async def test_rows_created_equals_calls_made() -> None:
    async with h.test_server(_tokens(), _status_handler, eager=True) as server:
        await _make_calls(server)
        rows = server.harness.usage_rows()

    # 3 tools/calls (2 ok + 1 failing) + 1 tools/list == 4 rows, exactly.
    assert len(rows) == 4, f"expected 4 usage rows, got {len(rows)}: {rows}"
    for row in rows:
        assert set(row) == ROW_FIELDS, f"field-set drift on row: {row}"
        assert row["token_id"] == 42
        assert isinstance(row["ok"], bool)
        assert isinstance(row["latency_ms"], int) and row["latency_ms"] >= 0
        assert isinstance(row["call_id"], str)

    list_rows = [r for r in rows if r["tool"] == "__list__"]
    assert len(list_rows) == 1  # the tools/list row (mandate W4)

    failed = [r for r in rows if r["ok"] is False]
    assert len(failed) == 1
    assert failed[0]["tool"] == "get_job_status"
    assert failed[0]["error_class"] == "upstream_error"

    ok_rows = [r for r in rows if r["ok"] is True]
    assert len(ok_rows) == 3  # two tool calls + the __list__ row
    assert all(r["error_class"] == "" for r in ok_rows)


async def test_eager_flush_posts_before_response_returns() -> None:
    # Eager mode is the e2e equality mechanism: by the time each call's HTTP
    # response is back, its row is already at the seam — no flush wait.
    async with h.test_server(_tokens(), _status_handler, eager=True) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_status", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
            assert resp.payload["result"]["isError"] is False
            assert len(server.harness.usage_rows()) == 1


async def test_mirror_log_line_field_set_and_no_credentials() -> None:
    logger = logging.getLogger("mcp.usage")
    capture = _LogCapture()
    logger.addHandler(capture)
    try:
        async with h.test_server(_tokens(), _status_handler, eager=True) as server:
            await _make_calls(server)
    finally:
        logger.removeHandler(capture)

    mirror_lines = []
    for message in capture.records:
        try:
            parsed = json.loads(message)
        except ValueError:
            continue  # prose notices (drop counts) — not mirror lines
        if isinstance(parsed, dict):
            mirror_lines.append(parsed)
    assert len(mirror_lines) >= 4  # one per call row
    for line in mirror_lines:
        assert set(line) == MIRROR_FIELDS, f"mirror line field drift: {line}"
        # Credential discipline: neither the synthetic upstream key nor any
        # raw bearer may appear in a log line.
        serialized = json.dumps(line)
        assert h.UPSTREAM_KEY not in serialized
        assert h.TOK_A not in serialized


async def test_bounded_retry_then_drop_counted_and_reconcilable() -> None:
    # Seam answers 500 to every usage POST: 3 attempts, then the batch is
    # dropped + counted; the mirror lines were written BEFORE the POSTs, so
    # every dropped row remains reconcilable from the log.
    logger = logging.getLogger("mcp.usage")
    capture = _LogCapture()
    logger.addHandler(capture)
    try:
        dead = [httpx.Response(500)] * 4
        async with h.test_server(
            _tokens(),
            _status_handler,
            usage_responses=dead,
            eager=True,
            retry_delays=(0.0, 0.0),
        ) as server:
            async with server.client() as client:
                await server.initialize(client, h.TOK_A)
                resp = await server.rpc(
                    client,
                    "tools/call",
                    {"name": "get_job_status", "arguments": {"job_id": 1}},
                    h.TOK_A,
                )
                assert resp.payload["result"]["isError"] is False
            assert server.harness.usage_attempts == 3  # bounded retry
    finally:
        logger.removeHandler(capture)

    stack_drop_notices = [m for m in capture.records if "dropped" in m]
    assert stack_drop_notices, "middleware must LOG dropped rows, not just count them"
    mirror_lines = []
    for message in capture.records:
        try:
            parsed = json.loads(message)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            mirror_lines.append(parsed)
    assert mirror_lines, "mirror lines must exist even when every POST failed"


async def test_endpoint_reported_drops_are_logged() -> None:
    logger = logging.getLogger("mcp.usage")
    capture = _LogCapture()
    logger.addHandler(capture)
    try:
        partial = [httpx.Response(200, json={"accepted": 0, "dropped": 1})]
        async with h.test_server(
            _tokens(), _status_handler, usage_responses=partial, eager=True
        ) as server:
            async with server.client() as client:
                await server.initialize(client, h.TOK_A)
                await server.rpc(
                    client,
                    "tools/call",
                    {"name": "get_job_status", "arguments": {"job_id": 1}},
                    h.TOK_A,
                )
    finally:
        logger.removeHandler(capture)

    assert any("dropped" in m for m in capture.records), (
        "endpoint-reported dropped>0 must be logged (not just a counter)"
    )


async def test_shutdown_flushes_buffered_rows() -> None:
    # Non-eager buffering: rows wait in the buffer and the final flush runs
    # at shutdown (aclose) — nothing is silently lost on a clean stop.
    async with h.test_server(
        _tokens(), _status_handler, eager=False, flush_count=10_000, flush_interval_s=10_000.0
    ) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_status", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
        assert server.harness.usage_rows() == []  # still buffered
    # Server exited -> shutdown flush posted the buffered row.
    assert len(server.harness.usage_rows()) == 1


async def test_batches_never_exceed_the_seam_cap() -> None:
    # The seam 413s batches > 500 (contract §5); the middleware must chunk.
    from mcp_service.middleware import UsageAuditMiddleware

    posts: list[list] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        posts.append(body["calls"])
        return httpx.Response(200, json={"accepted": len(body["calls"]), "dropped": 0})

    middleware = UsageAuditMiddleware(
        usage_url=h.SEAM_BASE + h.USAGE_PATH,
        service_secret="synthetic-service-secret",
        transport=httpx.MockTransport(handler),
        eager=False,
        flush_count=10_000,
        flush_interval_s=10_000.0,
    )
    try:
        for i in range(600):
            await middleware.record(
                {
                    "token_id": 1,
                    "tool": "get_job_status",
                    "ok": True,
                    "error_class": "",
                    "latency_ms": 1,
                    "call_id": f"row-{i}",
                }
            )
        await middleware.aclose()  # shutdown flush + client close
    finally:
        pass
    assert [len(batch) for batch in posts] == [500, 100]
    assert sum(len(b) for b in posts) == 600
