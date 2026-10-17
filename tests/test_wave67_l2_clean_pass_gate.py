"""[wave-67 L2] Clean-PASS-only escalation gate.

Prod proof: 1307 (lyko, 97.1 work-min, 79% waste) — the tester PASSed at
10:05:25 and the pipeline still ran 2 scraper_analyzer strategy-switch
cascades (http_navigation→playwright that never landed), 3 more writer
invocations and 3 more tester cycles before executing the SAME
http_navigation scraper at 10:40. The strategy never changed; the churn
re-derived an identical artifact for 35.2min.

Plan v2 (rewritten per the pass-rate critic's BLOCKER): strategy-switch
cascades gate on "no CLEAN PASS yet" only. PASS stays terminal exclusively
via the clean-PASS arm and the ground-truth override; every defective-PASS
fall-through keeps today's routing — field-PASS coverage downgrade
(locumtenens), phase1-untested rejection, CLI-contract remand (prod 1370's
pc=10), mutated-verdict-retest (prod 395 safety net). The gate is scoped to
classify_test_failure's strategy arm ONLY and sits BELOW those reasons.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_l2_clean_pass_gate.py -q'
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

graph = importlib.import_module("agents.graph")  # noqa: E402
rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402
field_conf = importlib.import_module("agents.nodes.field_confirmation")  # noqa: E402
state_mod = importlib.import_module("agents.state")  # noqa: E402

SLUG = "l2-gate-example-com"


def _pass_report(**over):
    """A defective PASS: verdict is PASS with a real extraction, but a
    high-severity flag + a strategy-class crash keep it out of the clean-PASS
    arm (the 1307 cycle-2 shape: 1 real item, below the 3-item override bar,
    Phase 1 discovery tested)."""
    report = {
        "overall_assessment": "PASS",
        "confidence_score": 0.85,
        "successful_extractions": 1,
        "issues": [
            {"severity": "high", "description": "sample extraction unstable"}
        ],
        "crash_error": "Playwright timeout after 1200s while navigating",
        "phases_tested": {"phase1_discovery": True},
        "ready_for_execution": True,
    }
    report.update(over)
    return report


def _l2_env(tmp_path, monkeypatch):
    """Hermetic route_after_testing harness: the fixture slug has no
    workspace/output files under PROJECT_ROOT (ground-truth veto holds), and
    cascade rows are captured instead of hitting the DB."""
    rows: list[tuple[str, str]] = []
    monkeypatch.setattr(
        rat, "_log_cascade", lambda state, action, reason: rows.append((action, reason))
    )
    return rows


def _l2_state(**over):
    st = {
        "job_id": 0,
        "site_slug": SLUG,
        "input_mode": "navigation",
        "test_retry_count": 0,
        "scraper_analysis": {"strategy": "playwright"},
        "test_report": _pass_report(),
    }
    st.update(over)
    return st


class TestGuardPins:
    """The critic's named guards: L2 must NOT change these routings."""

    def test_clean_pass_is_terminal_no_cascade(self, tmp_path, monkeypatch):
        """A clean PASS (all gates green) routes field_confirmation — terminal,
        no cascade row."""
        rows = _l2_env(tmp_path, monkeypatch)
        st = _l2_state(
            test_report={
                "overall_assessment": "PASS",
                "confidence_score": 0.92,
                "successful_extractions": 3,
                "issues": [],
                "phases_tested": {"phase1_discovery": True},
                "ready_for_execution": True,
            },
        )
        assert rat.route_after_testing(st) == "field_confirmation"
        assert rows == [], "a clean PASS must not log a cascade row"

    def test_field_pass_cov_downgrade_still_reachable_after_pass(
        self, tmp_path, monkeypatch
    ):
        """PASS + insufficient discovery coverage falls through to the strategy
        cascade EVEN with the latch set — the coverage gate's precedence sits
        ABOVE the clean-pass gate (locumtenens: 38 real vs 3733 missed)."""
        _l2_env(tmp_path, monkeypatch)
        st = _l2_state(
            clean_pass_seen=True,
            test_report=_pass_report(
                discovery_coverage={
                    "ran_phase1": True,
                    "stop_reason": "navigate_error",
                    "found": 0,
                    "discovered_urls": 0,
                },
            ),
        )
        assert rat.route_after_testing(st) == "scraper_analyzer", (
            "field-PASS coverage downgrade keeps today's routing"
        )

    def test_contract_remand_fires_after_pass_1370_shape(self, tmp_path, monkeypatch):
        """PASS + CLI-contract violation remands to code_writer even with the
        latch set — the remand prod 1370 needed for pc=10."""
        rows = _l2_env(tmp_path, monkeypatch)
        st = _l2_state(
            clean_pass_seen=True,
            test_report=_pass_report(
                deterministic_gate={"violation_kind": "transport_rewrite"},
                crash_error="",
            ),
        )
        assert rat.route_after_testing(st) == "code_writer", (
            "the contract remand outranks the clean-pass gate"
        )
        assert not any(a == "strategy-ladder" for a, _ in rows)

    def test_phase1_untested_keeps_routing_after_pass(self, tmp_path, monkeypatch):
        """PASS on a navigation job whose Phase 1 discovery was never tested is
        rejected to scraper_analyzer — above and unaffected by the gate."""
        _l2_env(tmp_path, monkeypatch)
        st = _l2_state(
            clean_pass_seen=True,
            test_report={
                "overall_assessment": "PASS",
                "confidence_score": 0.92,
                "successful_extractions": 3,
                "issues": [],
                "phases_tested": {"phase1_discovery": False},
                "ready_for_execution": True,
            },
        )
        assert rat.route_after_testing(st) == "scraper_analyzer"

    def test_mutated_verdict_retest_exempt(self, tmp_path, monkeypatch):
        """PASS on a draft that mutated mid-test re-tests (wave-24/prod-395
        safety net) — not a strategy switch, untouched by the gate."""
        _l2_env(tmp_path, monkeypatch)
        st = _l2_state(clean_pass_seen=True, draft_mutated_during_test=True)
        assert rat.route_after_testing(st) == "code_tester"


class TestCleanPassGate:
    def test_gate_downgrades_strategy_switch_after_clean_pass(
        self, tmp_path, monkeypatch
    ):
        """THE L2 DELTA: with a PASS already shipped this job, a later
        strategy-class verdict on a defective PASS downgrades to a targeted
        code-fix instead of abandoning the proven strategy (1307: two
        post-PASS strategy-switch cascades re-derived the identical
        http_navigation artifact for 35min)."""
        rows = _l2_env(tmp_path, monkeypatch)
        st = _l2_state(clean_pass_seen=True)
        out = rat.route_after_testing(st)
        assert out == "code_writer", (
            "the proven strategy stays; the fix is targeted at the draft"
        )
        assert any(
            a == "code-fix" and "clean-pass gate" in r for a, r in rows
        ), f"the gate must be visible in the cascade log: {rows}"
        assert not any(a == "strategy-ladder" for a, _ in rows)

    def test_no_clean_pass_yet_keeps_strategy_cascade(self, tmp_path, monkeypatch):
        """Without the latch, today's routing verbatim: strategy-class →
        scraper_analyzer."""
        rows = _l2_env(tmp_path, monkeypatch)
        st = _l2_state()
        assert rat.route_after_testing(st) == "scraper_analyzer"
        assert any(a == "strategy-ladder" for a, _ in rows)

    def test_gate_never_fires_on_fail_verdicts(self, tmp_path, monkeypatch):
        """The gate is a PASS-verdict shape guard: an honest FAIL (no clean
        pass shipped) keeps the full ladder even if a stale latch lingers."""
        _l2_env(tmp_path, monkeypatch)
        st = _l2_state(
            clean_pass_seen=True,
            test_report={
                "overall_assessment": "FAIL",
                "confidence_score": 0.2,
                "successful_extractions": 0,
                "issues": [],
                "crash_error": "Playwright timeout after 1200s while navigating",
            },
        )
        assert rat.route_after_testing(st) == "scraper_analyzer"


class TestPassTerminalLatch:
    def _fc_state(self, **over):
        st = {
            "job_id": 0,
            "site_slug": SLUG,
            "skip_approvals": True,
            "test_retry_count": 0,
            "test_report": {"overall_assessment": "PASS", "confidence_score": 0.9},
        }
        st.update(over)
        return st

    def test_field_confirmation_approval_latches_clean_pass(
        self, tmp_path, monkeypatch
    ):
        """A budgeted arrival at field_confirmation IS a PASS-terminal route
        (clean-PASS arm or ground-truth override — the only arms that route
        here with fix budget remaining) → latch clean_pass_seen."""
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("X = 1\n")
        monkeypatch.setattr(field_conf, "_get_project_root", lambda: str(tmp_path))
        monkeypatch.setattr(field_conf, "_persist_field_confirmation_sample", lambda *a, **k: None)
        out = field_conf.field_confirmation(self._fc_state())
        update = getattr(out, "update", None) or {}
        assert update.get("clean_pass_seen") is True
        assert getattr(out, "goto", None) == "run_execution"

    def test_mercy_ship_does_not_latch(self, tmp_path, monkeypatch):
        """The exhausted mercy arms also route field_confirmation — at MAX
        retries there is no PASS-terminal verdict to latch (budget spent)."""
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("X = 1\n")
        monkeypatch.setattr(field_conf, "_get_project_root", lambda: str(tmp_path))
        monkeypatch.setattr(field_conf, "_persist_field_confirmation_sample", lambda *a, **k: None)
        out = field_conf.field_confirmation(self._fc_state(test_retry_count=2))
        update = getattr(out, "update", None) or {}
        assert not update.get("clean_pass_seen"), (
            "a mercy ship at exhausted budget is not a clean pass"
        )

    def test_state_field_declared(self):
        assert "clean_pass_seen" in state_mod.ScrapeState.__annotations__, (
            "the latch rides ScrapeState like every other cross-node channel"
        )


class TestL2SourcePins:
    def test_gate_sits_in_the_strategy_arm_only(self):
        with open(os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")) as fh:
            src = fh.read()
        node = src[src.index("def route_after_testing") :]
        i_gate = node.index("clean-pass gate")
        i_strat_arm = node.index('if _action == "strategy":')
        i_classify = node.index("classify_test_failure(report, _strategy, state)")
        assert i_classify < i_gate < i_strat_arm, (
            "the gate sits between classify_test_failure's cascade and the "
            "strategy arm — scoped to the strategy route only"
        )
        assert i_strat_arm < node.index('if _action == "scraper":', i_strat_arm), (
            "the downgraded action falls through to the targeted code-fix arm"
        )

    def test_cov_reason_guards_the_gate(self):
        with open(os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")) as fh:
            src = fh.read()
        node = src[src.index("def route_after_testing") :]
        i_gate = node.index("clean-pass gate")
        guard = node.rindex("_cov_reason", i_gate - 400, i_gate)
        assert guard > 0, (
            "the field-PASS coverage downgrade's precedence is spelled at the gate"
        )
