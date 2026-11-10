"""[wave-71 W1(iii)] Browser launch/death failures are environment, not code.

Prod 1637 (truesociety) seq 195/197/201: the test harness died with
``pthread_create ... Resource temporarily unavailable (11)`` — a browser
LAUNCH/THREAD failure of OUR environment. ``_INFRA_MARKERS``
(browser_http.py:344-349) has no launch signatures and the Error-shaped
spill text matches ``_TRACEBACK_RE`` — so the classifier said "scraper"
and the router burned fix budget on code that was fine. Seq 205's own
router text said "environment, not code" — and still consumed budget.

Contract:
- ``_LAUNCH_FAILURE_RE`` (module-level, before ``classify_test_failure``)
  matches: failed-to-launch, pthread_create/resource exhaustion, target
  crashed/closed, browser closed, missing executable, and
  LAUNCH-anchored timeouts ("... during browserType.launch");
- the arm fires FIRST in ``classify_test_failure`` — before the
  selector-crash arm — and returns the budget-free ``("retest", …)``
  class (same consumer as wave-22's forced retest, capped at 2);
- negative pins: plain navigation timeouts and selector crashes keep
  today's classification;
- the classifier stays state-independent (two-arg caller at graph.py
  inherits the arm).

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave71_launch_failure_classifier.py -q"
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


def _report(crash, **over):
    rep = {"overall_assessment": "FAIL", "confidence_score": 0.3,
           "crash_error": crash}
    rep.update(over)
    return rep


# The REAL 1637 texts (seq 195/197/201) + the canonical Playwright forms.
_LAUNCH_CRASHES = [
    # 1637 seq 197 — thread exhaustion at browser launch (the exact prod text)
    "browserType.launch: Failed to launch chromium because Error: "
    "spawn ENOMEM\npthread_create (0x7f9c000bd700) failed: Resource "
    "temporarily unavailable (11)",
    # bare resource-exhaustion form (no launch prefix — the launch context
    # is implied by the crash site; keep the classifier conservative)
    "pthread_create failed: Resource temporarily unavailable",
    # target/browser death mid-test (Chrome killed by the OS OOM reaper)
    "Error: Target page, context or browser has been closed",
    "Target closed",
    # missing browser binary
    "browserType.launch: Executable doesn't exist at "
    "/ms-playwright/chromium-1140/chrome-linux/chrome",
    # LAUNCH-anchored timeout (distinct from a navigation wait)
    "browserType.launch: Timeout 30000ms exceeded during browserType.launch.",
    "Timeout 30000ms exceeded during browserType.launch",
]


class TestLaunchFailureRegex:
    def test_regex_module_attr_exists(self):
        assert hasattr(rat, "_LAUNCH_FAILURE_RE"), (
            "_LAUNCH_FAILURE_RE must exist at module level (before "
            "classify_test_failure, sibling of _SELECTOR_CRASH_RE)"
        )

    @pytest.mark.parametrize("crash", _LAUNCH_CRASHES)
    def test_launch_signatures_match(self, crash):
        assert rat._LAUNCH_FAILURE_RE.search(crash), (
            f"launch signature not matched: {crash[:70]!r}"
        )

    @pytest.mark.parametrize(
        "crash",
        [
            # plain navigation wait — the strategy-timeout arm owns it
            "Timeout 30000ms exceeded.",
            "Timeout 30000ms exceeded while waiting for selector",
            # selector bugs stay code bugs
            "TimeoutError: failed to find element [data-testid=price]",
            # a Python bug in the draft
            "NameError: name 'jsonld' is not defined",
            # site-side block
            "Access denied | trained on Cloudflare",
        ],
    )
    def test_non_launch_text_does_not_match(self, crash):
        assert not rat._LAUNCH_FAILURE_RE.search(crash), (
            f"non-launch text must not match: {crash[:70]!r}"
        )


class TestClassifierRouting:
    @pytest.mark.parametrize("crash", _LAUNCH_CRASHES)
    def test_launch_failure_routes_budget_free_retest(self, crash):
        action, reason = rat.classify_test_failure(_report(crash), "http_requests")
        assert action == "retest", (
            f"launch/death must route to the budget-free retest class, got "
            f"{action!r} for {crash[:70]!r}"
        )
        assert "environment" in reason.lower(), (
            "the reason must say this is environment, not code (1637 seq 205: "
            "the router SAID it and still burned budget)"
        )

    def test_arm_fires_before_selector_crash(self):
        """Ordering pin: a crash text carrying BOTH a launch-death token and
        a selector token routes retest (the browser died before any selector
        could be evaluated)."""
        crash = (
            "Error: Target page, context or browser has been closed — "
            "failed to find element [data-testid=price]"
        )
        action, _ = rat.classify_test_failure(_report(crash), "playwright")
        assert action == "retest"

    def test_plain_timeout_keeps_strategy_classification(self):
        action, _ = rat.classify_test_failure(
            _report("Timeout 30000ms exceeded."), "playwright"
        )
        assert action != "retest", (
            "plain navigation timeouts must keep today's classification"
        )

    def test_selector_crash_keeps_scraper_classification(self):
        action, _ = rat.classify_test_failure(
            _report("TimeoutError: failed to find element [data-testid=price]"),
            "playwright",
        )
        assert action != "retest"

    def test_classifier_stays_two_arg_caller_compatible(self):
        """graph.py:6125 calls (report, strategy) — the arm must not need
        state."""
        action, _ = rat.classify_test_failure(
            _report("pthread_create failed: Resource temporarily unavailable"),
            "http_requests",
        )
        assert action == "retest"


class TestSourcePins:
    def test_arm_is_first_in_classifier(self):
        src = open(
            os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
        ).read()
        launch = src.find("if _LAUNCH_FAILURE_RE.search(crash)")
        selector = src.find("if is_selector_crash:")
        assert launch != -1, "the launch arm must exist in classify_test_failure"
        assert selector != -1
        assert launch < selector, (
            "the launch arm must fire BEFORE the selector-crash arm — a dead "
            "browser proves nothing about any selector"
        )

    def test_no_env_gate_on_the_arm(self):
        """D3 ships always-on (critique #12: a switch adds no bound — the
        retest consumer is already capped at 2 with backoff)."""
        src = open(
            os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
        ).read()
        seg = src[src.find("if _LAUNCH_FAILURE_RE.search(crash)"):][:400]
        assert "os.environ" not in seg and "environ.get" not in seg, (
            "the launch arm must not be env-gated"
        )
