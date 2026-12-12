"""[wave-93.4 P1 §2e] The TERMINAL CLASS suffix — `_diagnose_no_execution`.

The cascade-exhaustion headline now carries the complaint class BETWEEN the
verdict sentence and the issue sentence (master BUILDER NOTES item 6: the
BETWEEN placement — a 2000-char truncation can never cut the class), gated
on ``complaint_routing_enabled()`` (the lazy import the base plan called
"not needed" is superseded — seam 4 keys on the helper, not stamp presence).

Token contract preserved verbatim (site_history.py:73/_CASCADE_EXHAUSTED_TOKEN
Class A wall evidence + the wave-22 pins): the "testing cascade exhausted"
prefix and the "First high-severity issue:" suffix are untouched; the class
clause sits before the issue sentence so the discriminator's issue-text
parse is unchanged.

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_terminal_class.py -q'
"""
from __future__ import annotations

import importlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

import src.artifacts as artifacts  # noqa: E402

tasks = importlib.import_module("scraper.tasks")  # noqa: E402
site_history = importlib.import_module("agents.site_history")  # noqa: E402
rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402


@pytest.fixture()
def report_env(tmp_path, monkeypatch):
    """Workspace with PROJECT_ROOT pointed at tmp; FM artifacts mocked OFF so
    the workspace copy is the one read (the test_wave22_terminal_verdict
    idiom, ``raising=False``)."""
    ws = tmp_path / "workspace" / "example-com"
    ws.mkdir(parents=True)
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(artifacts, "exists", lambda key: False, raising=False)
    return ws


def _stamped_wall_report(ws, checkpoint_urls: int = 128) -> dict:
    """A wall report stamped via the REAL derivation, persisted to the
    workspace (the seam's write-back shape)."""
    report = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.35,
        "issues": [
            {
                "severity": "high",
                "message": "Phase 1 discovery returned 0 URLs (403 on all tiers)",
            }
        ],
        "crash_error": "Cloudflare 403 on all tiers",
        "discovery_coverage": {
            "ran_phase1": True, "stop_reason": "all_tiers_blocked", "found": 0,
        },
        "remediation": {
            "target": "scraper",
            "reason": "discovery logic is proven — the wall blocked the window",
        },
    }
    stamped = rat.stamp_complaint_classes(
        report, workspace_dir=str(ws), checkpoint_urls=checkpoint_urls
    )
    (ws / "test_report.json").write_text(json.dumps(stamped))
    return stamped


class TestClassSuffix:
    def test_class_suffix_appended_tokens_intact(self, report_env):
        """4.1 — all three segments in one string, both pinned anchors
        verbatim, class BEFORE the issue sentence (BETWEEN placement)."""
        _stamped_wall_report(report_env)
        msg = tasks._diagnose_no_execution("example-com", 2665)
        assert "testing cascade exhausted" in msg, "prefix anchor intact"
        assert "First high-severity issue:" in msg, "suffix anchor intact"
        assert (
            "Complaint class: wall (writer-fixable: no; "
            "checkpoint banked: 128 URLs)" in msg
        ), msg
        i_class = msg.index("Complaint class:")
        i_issue = msg.index("First high-severity issue:")
        i_verdict = msg.index("latest test verdict:")
        assert i_verdict < i_class < i_issue, (
            "the class clause sits BETWEEN the verdict sentence and the issue "
            "sentence — a 2000-char truncation can never cut it"
        )
        assert len(msg) <= 2000

    def test_class_suffix_fixable_yes(self, report_env):
        """The yes/no half tracks has_fixable_issues (mixed shape → yes)."""
        report = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.55,
            "issues": [
                {
                    "severity": "high",
                    "field": "price",
                    "message": "price selector returned None on 3 of 5 items",
                }
            ],
            "results": {"successful_extractions": 2},
        }
        stamped = rat.stamp_complaint_classes(
            report, workspace_dir=str(report_env), checkpoint_urls=-1
        )
        (report_env / "test_report.json").write_text(json.dumps(stamped))
        msg = tasks._diagnose_no_execution("example-com", 1)
        assert "Complaint class: code (writer-fixable: yes;" in msg
        assert "checkpoint banked: -1 URLs" in msg

    def test_suffix_vocabulary_site_history_safe(self, report_env):
        """4.2 — a wall-class cascade row still classifies Class A via
        row_is_block (the suffix vocabulary contains no _NON_WALL_ISSUE_TOKENS
        substring and sits OUTSIDE the discriminator's issue-text window)."""
        _stamped_wall_report(report_env)
        msg = tasks._diagnose_no_execution("example-com", 2665)
        assert site_history.row_is_block(
            "https://example.com/", "failed", msg
        ) is True, (
            "the class suffix must not demote a genuine wall cascade row from "
            "Class A evidence"
        )

    def test_unstamped_report_terminal_identical(self, report_env):
        """4.3 — an unstamped report (or the switch off) → HEAD-identical
        string: no class clause, both anchors, issue quoted."""
        report = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.35,
            "issues": [
                {
                    "severity": "high",
                    "message": "price extraction returns empty on 21/21 "
                               "sampled items",
                }
            ],
        }
        (report_env / "test_report.json").write_text(json.dumps(report))
        msg = tasks._diagnose_no_execution("example-com", 338)
        assert "Complaint class" not in msg
        assert "testing cascade exhausted" in msg
        assert "First high-severity issue: price extraction returns empty" in msg

    def test_kill_switch_off_suffix_suppressed(self, report_env, monkeypatch):
        """Seam 4 keys on the HELPER: a STAMPED report with the switch off
        renders the legacy terminal text."""
        _stamped_wall_report(report_env)
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        msg = tasks._diagnose_no_execution("example-com", 2665)
        assert "Complaint class" not in msg
        assert "First high-severity issue:" in msg

    def test_finalize_completed_conversion(self, report_env, tmp_path):
        """4.4 — the level-(b) ladder assertion (base §6b): a final_state
        carrying execution_status + a real output file → STATUS_COMPLETED,
        "" (the wall lane's COMPLETED door — the report never reaches
        _diagnose_no_execution); and the never-executed shape keeps the
        FAILED + class-suffix conversion."""
        out = tmp_path / "workspace" / "example-com" / "output_final.json"
        out.write_text(json.dumps(
            {"products": [{"title": "Thing", "price": "1.00"}]}
        ))
        status, diag = tasks._final_status_ladder(
            {"execution_status": "SUCCESS"},
            already_terminal=False,
            was_cancelled=False,
            error_message="",
            output_file=str(out),
        )
        assert status == tasks.ScrapeJob.STATUS_COMPLETED and diag == ""
        # and the never-executed arm keeps the honest FAILED + class suffix
        _stamped_wall_report(report_env)
        status2, diag2 = tasks._final_status_ladder(
            {},
            already_terminal=False,
            was_cancelled=False,
            error_message="",
            output_file="",
            diagnose_no_execution=lambda: tasks._diagnose_no_execution(
                "example-com", 2665
            ),
        )
        assert status2 == tasks.ScrapeJob.STATUS_FAILED
        assert "Complaint class: wall" in diag2
        assert "testing cascade exhausted" in diag2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
