"""[wave-93.4 P1 §3] The WRITER BRIEF — NOT-YOURS partition + class-aware
retry directive + index-based partition + writer-priority ordering.

Mixed reports (a wall/infra/harness complaint alongside a genuinely fixable
one) spent writer effort on complaints no code change can fix: the HIGH list
rendered every issue and the CLI relay relayed harness argparse exits as
draft-bug instructions. The brief now strips the proven non-code issues into
an explicit NOT YOURS section, renders the fixable issues in writer-priority
order (highest affected-sample frequency first — list-safe per master R2
GAP 1: the prompt schema types affected_samples as a LIST), and makes the
retry directive class-aware.

Kill-switch contract (master BUILDER NOTES, ADV-1 B4): seam 3 keys on
``complaint_routing_enabled()`` — NOT stamp presence. A STAMPED report with
SCRAPER_COMPLAINT_ROUTING=off renders the legacy brief byte-identically,
and an unstamped report renders legacy byte-identically with the switch on.

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_writer_brief.py -q'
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

subagents = importlib.import_module("agents.subagents")  # noqa: E402
graph = importlib.import_module("agents.graph")  # noqa: E402
rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402


def _stamp(report: dict, checkpoint_urls: int, tmp_path) -> dict:
    ws = tmp_path / "no-write-here"
    ws.mkdir(exist_ok=True)
    return rat.stamp_complaint_classes(
        report, workspace_dir=str(ws), checkpoint_urls=checkpoint_urls
    )


GOLDEN_LEGACY = (
    "### Previous Test Results (Retry Cycle 2)\n"
    "- **Assessment:** NEEDS_FIXES\n"
    "- **Confidence:** 35%\n"
    "\n**HIGH severity (1):**\n"
    "  - `price`: price selector returned None on 3 of 5 items\n"
    "    Fix: use the JSON-LD offers block\n"
    "    Evidence: HTTP 200 on all samples\n"
    "\n**MEDIUM severity (1):**\n"
    "  - `rating`: rating missing on 2 of 5 items\n"
    "\n**✅ WHAT TO PRESERVE (proven working in the failed run):**\n"
    "  - 5 sample item(s) extracted successfully — the run mechanics "
    "(fetch → parse → output) work. Fix ONLY the listed issues; keep the "
    "fetching/parsing structure intact.\n"
    "\n*1 previous attempt(s) failed.*"
)


def _mixed_state(tmp_path, *, stamp: bool = True) -> dict:
    """Mixed shape: a proven INFRA complaint (transport death in details) +
    a mapping complaint + a code complaint, items on the table. The infra
    issue is not-yours; price/rating are the writer's job. (A WALL complaint
    cannot coexist with a fixable mapping complaint: wall_proven demotes
    remediation-named fields to wall too — step 4b — so the mixed fixture
    uses the infra family.)"""
    report = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.55,
        "issues": [
            {
                "severity": "high",
                "message": "discovery returned no URLs this window",
                "details": "uc relay preflight FAILED (port 9): upstream "
                           "answered 'HTTP/1.1 502 Bad Gateway' — declining "
                           "to stage",
            },
            {
                "severity": "high",
                "field": "price",
                "message": "price selector returned None on 3 of 5 items",
                "details": "HTTP 200 on all samples",
            },
            {
                "severity": "medium",
                "field": "rating",
                "message": "rating missing on 2 of 5 items",
            },
        ],
        "results": {"successful_extractions": 2},
        "discovery_coverage": {"ran_phase1": True, "stop_reason": "", "found": 0},
        "remediation": {"target": "mapping", "fields": ["price"]},
    }
    if stamp:
        _stamp(report, -1, tmp_path)
    return {
        "test_retry_count": 1,
        "site_slug": "example-com",
        "test_report": report,
    }


class TestNotYoursPartition:
    def test_not_yours_section_renders_and_fixable_only_in_high_list(
        self, tmp_path
    ):
        """3.1 — the infra complaint moves to the NOT-YOURS section; the
        HIGH list renders only the fixable issues."""
        out = subagents._summarize_test_report(_mixed_state(tmp_path))
        assert "NOT YOURS" in out
        assert "infra" in out
        assert "do NOT attempt" in out
        # the infra issue's text must NOT render in the HIGH list
        high_block = out.split("**HIGH severity (1):**")[1].split(
            "**MEDIUM severity"
        )[0]
        assert "uc relay preflight" not in high_block, (
            "the infra complaint must not render as a fixable HIGH issue"
        )
        assert "price selector returned None" in high_block
        # the fixable-only HIGH list has exactly the mapping complaint
        assert "**HIGH severity (1):**" in out

    def test_legacy_report_byte_identical(self):
        """3.2 — an UNSTAMPED report (switch on) renders byte-identically to
        HEAD (golden-string compare)."""
        state = {
            "test_retry_count": 1,
            "site_slug": "example-com",
            "test_report": {
                "overall_assessment": "NEEDS_FIXES",
                "confidence_score": 0.35,
                "issues": [
                    {
                        "severity": "high",
                        "field": "price",
                        "message": "price selector returned None on 3 of 5 items",
                        "details": "HTTP 200 on all samples",
                        "suggested_fix": "use the JSON-LD offers block",
                    },
                    {
                        "severity": "medium",
                        "field": "rating",
                        "message": "rating missing on 2 of 5 items",
                    },
                ],
                "results": {"successful_extractions": 5, "failed_extractions": 0},
            },
        }
        assert subagents._summarize_test_report(state) == GOLDEN_LEGACY

    def test_kill_switch_off_with_stamped_report_renders_legacy(
        self, tmp_path, monkeypatch
    ):
        """R2 GAP 4 / ADV-1 B4 — seam 3 keys on the HELPER: a STAMPED report
        with SCRAPER_COMPLAINT_ROUTING=off renders the legacy brief."""
        st = _mixed_state(tmp_path, stamp=True)  # stamp while the switch is on
        assert "complaint_classes" in st["test_report"]
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        out = subagents._summarize_test_report(st)
        assert "NOT YOURS" not in out
        legacy_state = _mixed_state(tmp_path, stamp=False)
        assert subagents._summarize_test_report(legacy_state) == (
            subagents._summarize_test_report(st)
        )

    def test_duplicate_issue_dicts_partition_by_index(
        self, tmp_path
    ):
        """master §3.1 — the partition is INDEX-based: two identical issue
        dicts with different stamped classes must not collapse (dict-equality
        partitioning would strip both)."""
        report = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.5,
            "issues": [
                {"severity": "high", "field": "price",
                 "message": "identical twin issue A"},
                {"severity": "high", "field": "price",
                 "message": "identical twin issue B"},
            ],
            "results": {"successful_extractions": 2},
        }
        _stamp(report, 128, tmp_path)
        # force the classes: first twin fixable (code), second twin wall
        issues = report["issues"]
        issues[0]["complaint_class"] = "code"
        issues[1]["complaint_class"] = "wall"
        state = {"test_retry_count": 0, "site_slug": "example-com",
                 "test_report": report}
        out = subagents._summarize_test_report(state)
        high_block = out.split("**HIGH severity (1):**")[1].split(
            "**NOT YOURS"
        )[0]
        assert "twin issue A" in high_block
        assert "twin issue B" not in high_block
        assert "twin issue B" in out.split("**NOT YOURS")[1]

    def test_cli_contract_harness_not_relayed(self, tmp_path):
        """3.3 — an argparse exit-2 caused by an unstaged seed (harness) is
        NOT relayed as a code-fix instruction; a genuine draft argparse bug
        (class code) still is."""
        harness = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.3,
            "issues": [
                {
                    "severity": "high",
                    "message": "CLI CONTRACT VIOLATION — draft invoked with "
                               "an unknown flag",
                    "details": "input_urls.json: No such file or directory "
                               "(FileNotFoundError) — the run started with NO seed",
                }
            ],
            "results": {"successful_extractions": 0},
        }
        _stamp(harness, -1, tmp_path)
        assert harness["issues"][0]["complaint_class"] == "harness"
        out = subagents._summarize_test_report({
            "test_retry_count": 0, "site_slug": "example-com",
            "test_report": harness,
        })
        assert "CLI CONTRACT VIOLATION — targeted argparse fix" not in out, (
            "a harness-seed argparse exit must not be relayed as a draft-bug "
            "instruction (prod-2579 c4)"
        )
        code_cli = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.3,
            "issues": [
                {
                    "severity": "high",
                    "message": "CLI CONTRACT VIOLATION — draft invoked with "
                               "an unknown flag --discvr",
                }
            ],
            "results": {"successful_extractions": 0},
        }
        _stamp(code_cli, -1, tmp_path)
        assert code_cli["issues"][0]["complaint_class"] == "code"
        out2 = subagents._summarize_test_report({
            "test_retry_count": 0, "site_slug": "example-com",
            "test_report": code_cli,
        })
        assert "CLI CONTRACT VIOLATION — targeted argparse fix" in out2

    def test_repair_policy_untouched_by_stripping(self, tmp_path):
        """3.4 — wave-70 parity: the brief change never mutates
        ``remediation``; the repair-policy gate still reads target=mapping →
        patch."""
        st = _mixed_state(tmp_path)
        subagents._summarize_test_report(st)
        rem = st["test_report"].get("remediation")
        assert rem == {"target": "mapping", "fields": ["price"]}
        assert graph._derive_repair_policy(
            w24_fix=True, eow_active=True, remediation=rem
        ) == "patch"

    def test_priority_order_highest_frequency_first(self, tmp_path):
        """master §3.2 — fixable issues render in writer-priority order:
        highest affected_samples frequency first (list-safe), severity rank
        as the tiebreak. The legacy order (issues array order) would put the
        2-sample issue first."""
        report = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.5,
            "issues": [
                {"severity": "high", "field": "rating",
                 "message": "AAA low-frequency rating gap",
                 "affected_samples": [4]},
                {"severity": "high", "field": "price",
                 "message": "BBB high-frequency price gap",
                 "affected_samples": [0, 1, 2]},
                {"severity": "medium", "field": "brand",
                 "message": "CCC mid medium", "affected_samples": [0, 1]},
            ],
            "results": {"successful_extractions": 5},
        }
        _stamp(report, -1, tmp_path)
        out = subagents._summarize_test_report({
            "test_retry_count": 0, "site_slug": "example-com",
            "test_report": report,
        })
        high_block = out.split("**HIGH severity (2):**")[1].split(
            "**MEDIUM severity"
        )[0]
        i_bbb = high_block.index("BBB high-frequency")
        i_aaa = high_block.index("AAA low-frequency")
        assert i_bbb < i_aaa, (
            "the 3-sample price issue must render before the 1-sample rating "
            "issue (writer-priority order)"
        )


# ═════════════════════════════════════════════════════════════════════════
# §3b — the class-aware retry directive
# ═════════════════════════════════════════════════════════════════════════


def _retry_section(state: dict) -> str:
    msgs = subagents.build_code_writer_message(state)
    human = [m for m in msgs if getattr(m, "type", "") == "human"
             or m.__class__.__name__ == "HumanMessage"]
    text = "\n".join(str(m.content) for m in human)
    return text


class TestRetryDirective:
    def test_mixed_report_directive_names_not_yours(self, tmp_path):
        """§3b fixable branch — the directive points ONLY at the
        writer-fixable HIGH issues and names the NOT YOURS marking."""
        st = _mixed_state(tmp_path)
        st["url"] = "https://example.com/"
        st["search_criteria"] = "widget"
        text = _retry_section(st)
        assert "Focus ONLY on the writer-fixable HIGH issues above." in text
        assert "NOT YOURS" in text

    def test_no_fixable_brief_hedges(self, tmp_path):
        """3.5 — an all-unfixable stamped report that still reaches a writer
        window gets the hedge directive, not a pointer at unfixable issues."""
        report = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.35,
            "issues": [dict({
                "severity": "high",
                "message": "Phase 1 discovery returned 0 URLs "
                           "(Cloudflare 403 on all tiers)",
            })],
            "crash_error": "Cloudflare 403 on all tiers",
            "results": {"successful_extractions": 0},
            "discovery_coverage": {"ran_phase1": True,
                                   "stop_reason": "all_tiers_blocked",
                                   "found": 0},
            "remediation": {"target": "scraper",
                            "reason": "discovery logic is proven"},
        }
        _stamp(report, 128, tmp_path)
        st = {
            "test_retry_count": 1, "site_slug": "example-com",
            "url": "https://example.com/", "search_criteria": "widget",
            "test_report": report,
        }
        text = _retry_section(st)
        assert "Every complaint in this report is non-code" in text
        assert "(wall)" in text
        assert "Do NOT regenerate the scraper" in text

    def test_legacy_retry_directive_byte_identical(self, tmp_path):
        """An unstamped report keeps the HEAD directive line verbatim."""
        st = _mixed_state(tmp_path, stamp=False)
        st["url"] = "https://example.com/"
        st["search_criteria"] = "widget"
        text = _retry_section(st)
        assert (
            "Focus on the HIGH severity issues above. Do NOT change parts "
            "that work." in text
        )
        assert "NOT YOURS" not in text

    def test_kill_switch_off_directive_legacy_with_stamped_report(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        st = _mixed_state(tmp_path, stamp=True)
        st["url"] = "https://example.com/"
        st["search_criteria"] = "widget"
        text = _retry_section(st)
        assert (
            "Focus on the HIGH severity issues above. Do NOT change parts "
            "that work." in text
        )
        assert "NOT YOURS" not in text


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
