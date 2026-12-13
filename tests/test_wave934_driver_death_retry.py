"""[wave-93.4 B3] Runner-side driver-death twin — a NARROW
``_is_driver_connect_failure`` wired into the retry-despite-traceback
disjunction in browser_service/scraper_runner.py.

The UC/seleniumbase driver is PRIVATE to the scraper subprocess (not the
shared CDP Chrome), so F2's connect_over_cdp/9223 anchors never match a
driver-port death. Today such a death rides a Python traceback → the
traceback veto suppresses the retry → the run is recorded failed with zero
in-process attempts and the cost lands downstream (a tester retest cycle).
The helper below carries ONLY the driver/loopback arms of the classifier's
``_TRANSPORT_DEATH_RE`` (relay arms excluded: relay staging declines are
pre-launch returns, already loud via wave-93.2 D1).

Deliberate non-changes pinned here:
- ``_CHROME_CRASH_MARKERS`` is UNTOUCHED (extending it would widen the
  nav-lane park vocabulary via server.py's chrome_crash 503 stamp);
- the tester lane's ``max_retries=1`` dispatch is UNTOUCHED (never retries).

Pure-python load (httpx stubbed) — same idiom as test_f2_cdp_retry.

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_driver_death_retry.py -q'
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_STUB = None


def _load_runner():
    global _STUB
    if _STUB is not None:
        return _STUB
    # stub httpx (only used inside _restart_scraper_chrome / run_scraper_script)
    httpx_stub = types.ModuleType("httpx")
    httpx_stub.post = lambda *a, **kw: types.SimpleNamespace(status_code=503, text="stub")
    sys.modules.setdefault("httpx", httpx_stub)
    spec = importlib.util.spec_from_file_location(
        "sr_test_w934", os.path.join(ROOT, "browser_service", "scraper_runner.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _STUB = mod
    return mod


# UC subprocess driver-death shapes — no connect_over_cdp / 9223 anywhere
# (the private driver is not the shared CDP Chrome F2 covers).
_DRIVER_DEATHS = [
    "Traceback (most recent call last):\n"
    "urllib3.exceptions.MaxRetryError: HTTPSConnectionPool("
    "host='127.0.0.1', port=9515): Max retries exceeded with url: "
    "/session/9d2f4a0c1e7b (Caused by NewConnectionError('<urllib3."
    "connection.HTTPConnection object at 0x7f8b>: Failed to establish a "
    "new connection: [Errno 111] Connection refused'))",
    "Traceback (most recent call last):\n"
    "ConnectionRefusedError: [Errno 111] Connection refused "
    "(127.0.0.1:9515)",
    "selenium.common.exceptions.WebDriverException: Message: cannot connect "
    "to the chromedriver",
    "selenium.common.exceptions.WebDriverException: Message: chrome not "
    "reachable",
    "selenium.common.exceptions.WebDriverException: Message: unknown error: "
    "DevToolsActivePort file doesn't exist",
    "chromedriver has exited unexpectedly with code 1",
]


class TestDriverConnectClassifier:
    def setup_method(self):
        self.m = _load_runner()

    def test_helper_exists(self):
        assert hasattr(self.m, "_is_driver_connect_failure"), (
            "_is_driver_connect_failure must exist in scraper_runner.py "
            "(the execution-lane twin of F2)"
        )

    def test_driver_death_shapes_match(self):
        for stderr in _DRIVER_DEATHS:
            assert self.m._is_driver_connect_failure(stderr) is True, (
                f"driver-death shape not matched: {stderr[:70]!r}"
            )

    def test_relay_staging_decline_not_matched(self):
        """Relay staging declines are PRE-LAUNCH returns, not subprocess
        deaths — already loud via wave-93.2 D1; the relay arms are
        deliberately excluded from this helper. (historical producer
        removed w93.5 — the string stays as an inert classifier fixture)"""
        for stderr in (
            "uc relay staging declined: SCRAPER_UC_TRANSPORT=0 (kill switch)",
            "uc relay preflight FAILED (port 9): upstream dead",
            "UcRelayUnavailable: uc relay unavailable: port 9 alive but upstream dead",
        ):
            assert self.m._is_driver_connect_failure(stderr) is False, (
                f"relay arm must not match the driver-death helper: {stderr[:60]!r}"
            )

    def test_site_connection_error_without_loopback_not_matched(self):
        # the F2 test :73 twin — a genuine code bug connecting to some dead
        # site host must stay False (no loopback/driver token on the line).
        stderr = (
            "Traceback ... requests.exceptions.ConnectionError: "
            "[Errno 111] Connection refused api.local\n"
        )
        assert self.m._is_driver_connect_failure(stderr) is False

    def test_plain_code_bug_not_matched(self):
        stderr = (
            "Traceback (most recent call last):\n"
            '  File "scraper_draft.py", line 10, in <module>\n'
            "NameError: name 'foo' is not defined\n"
        )
        assert self.m._is_driver_connect_failure(stderr) is False

    def test_empty_and_none(self):
        assert self.m._is_driver_connect_failure("") is False
        assert self.m._is_driver_connect_failure(None) is False


class TestRetryExpressionSourcePins:
    """The retry-despite-traceback disjunction gains the new disjunct as an
    APPEND — the two wave-pinned source lines stay byte-identical
    (tests/test_f2_cdp_retry.py::test_classification_expression pins them)."""

    def test_pinned_lines_byte_identical_and_new_disjunct_present(self):
        src = open(os.path.join(ROOT, "browser_service/scraper_runner.py")).read()
        assert "_is_cdp_connect_failure(stderr)  # F2: retry despite traceback" in src
        assert "_is_target_closed(stderr)  # F3 [job-140]: retry despite traceback" in src
        assert (
            "or _is_driver_connect_failure(stderr)  # W93.4: retry despite traceback"
            in src
        ), "the driver-death disjunct must be appended to the retry expression"

    def test_chrome_crash_markers_untouched(self):
        """Census pin: the nav-lane park vocabulary (server.py stamps 503
        chrome_crash from these) must not drift — B.3 deliberately does NOT
        extend this tuple."""
        m = _load_runner()
        assert m._CHROME_CRASH_MARKERS == (
            "Target page, has been closed",
            "Target closed",
            "Browser has been closed",
            "Browser closed",
            "connect ECONNREFUSED",
            "playwright._impl._api_types.Error: Target",
            "Page.goto: Target closed",
            "Execution context was destroyed",
        )


class TestTesterLaneNonRegression:
    """The tester lane dispatches max_retries=1 — the retry loop never
    retries from the tester regardless of markers (attempt < max_retries is
    immediately false). B.3 must not change that."""

    def test_tester_lane_dispatch_pins_max_retries_one(self):
        src = open(os.path.join(ROOT, "webapp/agents/tools/shell_tools.py")).read()
        assert '"max_retries": 1,' in src, (
            "the tester-lane /scrape dispatch must keep max_retries=1"
        )
