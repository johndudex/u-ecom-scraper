"""Shared fixtures for the repo-root test suite (tests/).

The webapp suite has webapp/conftest.py (django); this root suite runs
pure-unit tests against ``webapp`` sources via PYTHONPATH, so it needs its
own conftest for cross-test process hygiene.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disarm_invocation_cancel():
    """No test may leak the invocation-cancel latch to its neighbours.

    [job-329 wall] The writer deadline guard latches a process-global cancel
    flag that — by design — survives ``clear_tool_context`` (the node's
    finally runs while the zombie thread lives) and is only re-armed by the
    NEXT ``set_tool_context``. Any test exercising a wall-clock abandon path
    can therefore latch the flag and poison every later tool-using test in
    the same pytest process (seen live: tests/test_skills_guards.py refusing
    writes with ``[invocation-cancelled]`` after an unrelated timeout test).

    Re-arm on BOTH sides of every test: setup protects against pollution from
    earlier files, teardown protects later ones. Production semantics are
    untouched — this only constrains the pytest process.

    [wave-24 W24-1] The latch gained a per-invocation cancelled-id set that
    ``set_tool_context`` deliberately never resets — purge it too, via the
    dedicated test-support reset.

    [2026-11-05 gate RCA] The tool deadline is part of the same process-global
    hygiene: ``_invoke_agent_with_timeout`` stamps ``set_tool_deadline()`` for
    every invocation and production clears it via the node's ``finally:
    clear_tool_context()`` — which a direct ``ag._invoke_agent_with_timeout``
    call in a unit test bypasses. A stale deadline leaves run_scraper's
    job-81 skip guard reading "needs ~600s, ~0s left" for every later
    browser-dispatch test.
    """
    from agents.tools.context import (
        is_invocation_cancelled,
        reset_invocation_latches,
        set_tool_context,
        set_tool_deadline,
    )

    def _rearm():
        if is_invocation_cancelled():
            set_tool_context({}, agent_name="")
        reset_invocation_latches()
        set_tool_deadline(None)

    _rearm()
    yield
    _rearm()


@pytest.fixture(autouse=True)
def _stub_browser_health_gates(request, monkeypatch):
    """No test may hit the live browser_service /health endpoint.

    [2026-11-05 gate #3] Both gates (``browser_service_healthy`` and
    ``browser_service_strict_ok``) do a live ``httpx.get`` with no cache.
    In an idle environment a live poll answers 200 fast, which is why
    unpatched consumer paths passed small batches — but under full-suite
    load the polls ReadTimeout and every health-gated consumer path flips
    to "browser_service unhealthy" (21 of gate #3's 27 failures).

    Stub both gates to True for every test. Tests that exercise the gates
    themselves mark ``@pytest.mark.real_health_gates`` to opt out, and
    tests that need a gate to read False re-patch it in the test body
    (later ``monkeypatch.setattr`` on the same target wins).

    Mirrored in webapp/conftest.py — the two suites share one module
    object (single process-global store), so both need the stub.
    """
    if request.node.get_closest_marker("real_health_gates"):
        return
    from agents.tools import browser_http as bh

    monkeypatch.setattr(bh, "browser_service_healthy", lambda: True)
    monkeypatch.setattr(bh, "browser_service_strict_ok", lambda: True)
