"""[wave-93.4 B1] Driver/relay TRANSPORT death in a test report is
environment, not code — deterministic classifier arm.

Prod 2579 cycles 1-3: the UC driver died ~72s in on a refused driver port
(urllib3 MaxRetryError vs 127.0.0.1 on the /session/ wire endpoint); the
relay family (UcRelayUnavailable / uc relay preflight FAILED / staging
declines) rode wave-93.2 D1's loud texts. Both shapes carry Python
tracebacks or un-suffixed exception names, so ``_TRACEBACK_RE`` said
"scraper" (or the zero-item arms said "strategy") and the pipeline burned a
writer/strategy cycle per dead driver. The wave-71 launch arm already
proved the medicine for environment deaths: a budget-free capped-2 retest.

Contract (mirrors tests/test_wave71_launch_failure_classifier.py):
- ``_TRANSPORT_DEATH_RE`` (module-level compiled block, sibling of
  ``_LAUNCH_FAILURE_RE``) matches loopback/driver/relay-SPECIFIC anchors
  only; ``re.IGNORECASE``;
- the bare ``InvalidSessionIdException`` is deliberately NOT matched
  (driver-quit-then-use is a DRAFT bug — it must keep a writer cycle);
- the arm sits immediately AFTER the wave-71 launch arm and BEFORE the
  selector arm; it is items-blind like launch; it fires BEFORE the
  wave-20 tester-diagnosis promotion; two-arg callers keep working; the
  arm carries no env gate (wave-71 parity);
- the report-level mixed rule is untouched: a mixed report still
  cascade-judges and never parks via this family.

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_transport_death_classifier.py -q'
"""
from __future__ import annotations

import importlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402
from agents.tools.browser_http import report_is_infra_blocked  # noqa: E402


def _report(crash, **over):
    rep = {"overall_assessment": "FAIL", "confidence_score": 0.3,
           "crash_error": crash}
    rep.update(over)
    return rep


# Prod-2579 / wave-93.2-D1 verbatim shapes. NO bare InvalidSessionIdException
# positive — that family is deliberately excluded (draft bug, see negatives).
_TRANSPORT_CRASHES = [
    # cycle 1: urllib3 pool hitting the webdriver WIRE endpoint on the
    # refused driver port (the exact prod 2579 shape)
    "Traceback (most recent call last):\n"
    "urllib3.exceptions.MaxRetryError: HTTPSConnectionPool("
    "host='127.0.0.1', port=9515): Max retries exceeded with url: "
    "/session/9d2f4a0c1e7b (Caused by NewConnectionError('<urllib3.connection."
    "HTTPConnection object at 0x7f8b>: Failed to establish a new connection: "
    "[Errno 111] Connection refused'))",
    # selenium's own chrome-not-reachable death text
    "selenium.common.exceptions.WebDriverException: Message: "
    "chrome not reachable",
    # driver-port refused with the loopback named on the line
    "ConnectionRefusedError: [Errno 111] Connection refused "
    "(127.0.0.1:9515)",
    # driver-binary death phrasing
    "selenium.common.exceptions.WebDriverException: Message: cannot connect "
    "to the chromedriver",
    # devtools handoff file never appeared
    "selenium.common.exceptions.WebDriverException: Message: unknown error: "
    "DevToolsActivePort file doesn't exist",
    # wave-93.2 D1 template raise (no Error suffix — _TRACEBACK_RE misses it)
    "__main__.UcRelayUnavailable: uc relay unavailable: port 9 alive but "
    "upstream dead",
    # runner/template preflight declines
    "uc relay preflight FAILED (port 9): upstream answered 'HTTP/1.1 502 "
    "Bad Gateway' — declining to stage",
    # runner staging declines (historical producer removed w93.5 — the
    # decline-arm string stays as an inert classifier fixture)
    "uc relay staging declined: SCRAPER_UC_TRANSPORT=0 (kill switch) — the "
    "uc draft cannot run",
    "uc relay staging unavailable: import failed ModuleNotFoundError: No "
    "module named 'uc_relay'",
]


class TestTransportDeathRegex:
    def test_regex_module_attr_exists(self):
        assert hasattr(rat, "_TRANSPORT_DEATH_RE"), (
            "_TRANSPORT_DEATH_RE must exist at module level in the compiled "
            "block (sibling of _LAUNCH_FAILURE_RE)"
        )

    @pytest.mark.parametrize("crash", _TRANSPORT_CRASHES)
    def test_transport_signatures_match(self, crash):
        assert rat._TRANSPORT_DEATH_RE.search(crash), (
            f"transport signature not matched: {crash[:70]!r}"
        )

    @pytest.mark.parametrize(
        "crash",
        [
            # a draft's Connection refused to the TARGET SITE is a
            # code/strategy signal — no loopback/driver/relay token anywhere
            "requests.exceptions.ConnectionError: HTTPSConnectionPool("
            "host='www.example.com', port=443): Max retries exceeded with "
            "url: /products/1 (Caused by NewConnectionError('<urllib3."
            "connection.HTTPConnection object at 0x7f8b>: Failed to "
            "establish a new connection: [Errno 111] Connection refused'))",
            # Playwright site-side navigation failure (underscored token)
            "net::ERR_CONNECTION_REFUSED at https://www.example.com/pdp/1",
            # plain draft bugs keep their classes
            "NameError: name 'jsonld' is not defined",
            "TimeoutError: failed to find element [data-testid=price]",
            # site-side block / plain navigation wait
            "Access denied | trained on Cloudflare",
            "Timeout 30000ms exceeded.",
            # EXPLICIT NEGATIVE (master §P2 §B.1 amendment): a bare
            # InvalidSessionIdException is a driver-quit-then-use DRAFT bug
            # — it must ride the writer cycle, never a budget-free retest.
            "selenium.common.exceptions.InvalidSessionIdException: Message: "
            "invalid session id",
        ],
    )
    def test_non_transport_text_does_not_match(self, crash):
        assert not rat._TRANSPORT_DEATH_RE.search(crash), (
            f"non-transport text must not match: {crash[:70]!r}"
        )


class TestClassifierRouting:
    @pytest.mark.parametrize("crash", _TRANSPORT_CRASHES)
    def test_transport_death_routes_budget_free_retest(self, crash):
        action, reason = rat.classify_test_failure(_report(crash), "http_requests")
        assert action == "retest", (
            f"transport death must route to the budget-free retest class, "
            f"got {action!r} for {crash[:70]!r}"
        )
        assert "environment" in reason.lower(), (
            "the reason must say this is environment, not code (wave-71 "
            "reason-word pin convention)"
        )

    def test_arm_fires_before_tester_diagnosis_promotion(self):
        """[wave-20 T1] precedence: the tester panicked and set
        remediation.target="scraper" with a concrete diagnosis on a
        transport-dead run — the unproven-run guards outrank the promotion
        (the transport arm sits BEFORE _remediation_scraper_diagnosis)."""
        rep = _report(
            "selenium.common.exceptions.WebDriverException: Message: "
            "chrome not reachable",
            remediation={
                "target": "scraper",
                "reason": "fix the driver wait loop in get_browser()",
            },
            issues=[
                {"issue_type": "crash",
                 "message": "scraper crashed: chrome not reachable"},
            ],
        )
        action, _ = rat.classify_test_failure(rep, "seleniumbase_uc")
        assert action == "retest", (
            "a transport death must stay a retest even when the tester "
            "diagnosis names the scraper (promotion at :872-874 yields to "
            "unproven-run guards)"
        )

    def test_items_blind_like_launch(self):
        """A driver death mid-run invalidates coverage claims regardless of
        rows banked before death (documented decision, P2 §B.1 F.1)."""
        rep = _report(
            "urllib3.exceptions.MaxRetryError: HTTPSConnectionPool("
            "host='127.0.0.1', port=9515): Max retries exceeded with url: "
            "/session/9d2f4a0c1e7b",
        )
        rep["successful_extractions"] = 5
        action, _ = rat.classify_test_failure(rep, "http_requests")
        assert action == "retest"

    def test_classifier_stays_two_arg_caller_compatible(self):
        """graph.py's _decide_strategy calls (report, strategy) — the arm
        must not need state."""
        action, _ = rat.classify_test_failure(
            _report("uc relay preflight FAILED (port 9): upstream dead"),
            "seleniumbase_uc",
        )
        assert action == "retest"


class TestSourcePins:
    def test_arm_fires_after_launch_before_selector(self):
        src = open(
            os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
        ).read()
        launch = src.find("if _LAUNCH_FAILURE_RE.search(crash)")
        transport = src.find("if _TRANSPORT_DEATH_RE.search(crash)")
        selector = src.find("if is_selector_crash:")
        assert launch != -1, "the launch arm must exist"
        assert transport != -1, "the transport arm must exist in classify_test_failure"
        assert selector != -1
        assert launch < transport < selector, (
            "the transport arm must sit immediately AFTER the wave-71 launch "
            "arm and BEFORE the selector arm"
        )

    def test_no_env_gate_on_the_transport_arm(self):
        """B.1 ships always-on (wave-71 parity: a switch adds no bound — the
        retest consumer is already capped at 2 with backoff)."""
        src = open(
            os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
        ).read()
        seg = src[src.find("if _TRANSPORT_DEATH_RE.search(crash)"):][:400]
        assert "os.environ" not in seg and "environ.get" not in seg, (
            "the transport arm must not be env-gated"
        )


class TestReportLevelStillCascades:
    """The transport arm is a CLASSIFY-side verdict; the report-level park
    census (_INFRA_MARKERS) is a different family. Mixed reports must keep
    cascade-judging; the pure gateway-5xx report is B.2's park family."""

    def test_mixed_report_still_cascades_not_parks(self):
        rep = {
            "issues": [
                {"issue_type": "wrong_type", "message": "price is a string"},
                {"issue_type": "crash",
                 "message": "Scraper run failed (fatal): browser_service "
                            "returned HTTP 502 after 3 attempt(s)"},
            ],
            "crash_error": "",
            "discovery_coverage": {},
        }
        assert report_is_infra_blocked(rep) is None, (
            "one real defect ⇒ mixed report — cascade judges it, never parks"
        )

    def test_pure_gateway_502_report_parks(self):
        rep = {
            "issues": [
                {"issue_type": "crash",
                 "message": "Scraper run failed (fatal): browser_service "
                            "returned HTTP 502 after 3 attempt(s)"},
            ],
            "crash_error": "",
            "discovery_coverage": {},
        }
        reason = report_is_infra_blocked(rep)
        assert reason and "browser_service returned HTTP 502" in reason, (
            "a report whose ONLY failure signal is the client's own "
            "gateway-5xx emission is a browser-service outage (B.2 park "
            "family) — today it cascades into a strategy switch"
        )
