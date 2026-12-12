"""[wave-93.4 P1 §2a/§2b] The WALL LANE + the retest-conversion gate.

A report whose every issue is wall/infra/harness (nothing the writer can
fix), zero items this run, no ban-abort, never re-enters the writer ladder:
bounded same-draft re-tests first (walls DO clear — the existing
``test_retest_count`` cap of 2, budget untouched, NO sleep), then the
access-wall terminal trio (park / cleanup / human_approval).

Amendments under test (master §2a as amended):
- override set is ONLY the writer-consuming verdicts ``("scraper",
  "refine")`` — a "strategy" verdict is NEVER intercepted (the deployed
  wave-93 site-history uc flip rides classify strategy → scraper_analyzer);
- the disk-evidence precondition ``not _scraper_has_real_items(state,
  min_count=1)`` protects the exhausted-gate intake rescue: a mixed cycle
  that banked rows then hit a wall report keeps today's rescue;
- the ban-abort belt is the NAMED ``_carries_ban_abort(report, _reason)``
  call (reads script_checks) plus the top-level crash_error sentinel scan;
- the lane terminal wraps the wave-26 belt (``_exhausted_cleanup_redirect``,
  structurally unreachable while the disk precondition stands) OUTERMOST
  after ``_terminal_after_retest_check``;
- the retest-budget-exhausted conversion (:4425+) gains the D3 guards
  (assessment != PASS, non-empty classes) so PASS verdicts and vacuous
  stamps keep the legacy conversion byte-identically.

Stamps come from the REAL ``derive_complaint_classes`` — never hand-written.

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_router_wall_lane.py -q'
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

rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402
graph = importlib.import_module("agents.graph")  # noqa: E402


def _stamp(report: dict, checkpoint_urls: int, tmp_path) -> dict:
    """Stamp via the REAL derivation (never hand-written stamps), without
    touching any workspace file (the write-back tolerates a missing file)."""
    ws = tmp_path / "no-write-here"
    ws.mkdir(exist_ok=True)
    return rat.stamp_complaint_classes(
        report, workspace_dir=str(ws), checkpoint_urls=checkpoint_urls
    )


def _state(report: dict, **over) -> dict:
    st = {
        "job_id": 0,
        "site_slug": over.pop("slug", "w934-lane-example-com"),
        "url": "https://example.com/",
        "input_mode": "url_list",
        "test_retry_count": 0,
        "test_retest_count": 0,
        "skip_approvals": True,
        "scraper_analysis": {"strategy": "playwright"},
        "test_report": report,
    }
    st.update(over)
    return st


def _drive(state: dict, monkeypatch):
    """Drive route_after_testing with _log_cascade captured."""
    rows: list[tuple[str, str]] = []
    monkeypatch.setattr(
        rat, "_log_cascade", lambda s, a, r: rows.append((a, r)), raising=True
    )
    dest = rat.route_after_testing(state)
    return dest, [a for a, _r in rows]


_WALL_ISSUE = {
    "severity": "high",
    "message": "Phase 1 discovery returned 0 URLs (Cloudflare 403 on all tiers)",
}


def _wall_report(**over) -> dict:
    rep = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.35,
        "issues": [dict(_WALL_ISSUE)],
        "crash_error": "Cloudflare 403 on all tiers",
        "results": {"successful_extractions": 0},
        "discovery_coverage": {
            "ran_phase1": True, "stop_reason": "all_tiers_blocked", "found": 0,
        },
        "remediation": {
            "target": "scraper",
            "reason": "discovery logic is proven — the wall blocked the window",
        },
    }
    rep.update(over)
    return rep


def _flagship_report() -> dict:
    """The REAL 2665 c3 shape (verifier R2 advisory G): issues CARRY field
    keys so steps 4/4b classify wall; remediation.fields alone would make
    the narrow concrete bar True — the wall_proven guard must disarm it."""
    return _wall_report(
        issues=[
            {
                "severity": "high",
                "field": "description",
                "message": "description empty on every row — Phase 1 discovery "
                           "returned 0 URLs (403 on all proxy tiers)",
            },
            {
                "severity": "high",
                "field": "category",
                "message": "category empty on every row — Phase 1 discovery "
                           "returned 0 URLs (403 on all proxy tiers)",
            },
        ],
        remediation={
            "target": "scraper",
            "fields": ["description", "category"],
            "reason": "discovery logic is proven — the wall blocked the window",
        },
    )


@pytest.fixture()
def killswitch_on(monkeypatch):
    monkeypatch.delenv("SCRAPER_COMPLAINT_ROUTING", raising=False)


# ═════════════════════════════════════════════════════════════════════════
# The wall lane
# ═════════════════════════════════════════════════════════════════════════


class TestWallLane:
    def test_wall_only_zero_items_retests_same_draft(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.1 — wall-only unfixable zero-item report + classify 'scraper' →
        the SAME draft is re-tested (code_tester), never a writer window,
        no sleep, budget untouched; the cascade row says wall-retest."""
        report = _flagship_report()
        _stamp(report, 128, tmp_path)
        dest, actions = _drive(_state(report), monkeypatch)
        assert dest == "code_tester"
        assert actions == ["wall-retest"]

    def test_wall_lane_retest_cap_then_terminal(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.2 — retest cap hit → the honest terminal: cleanup under
        skip_approvals, human_approval otherwise."""
        report = _flagship_report()
        _stamp(report, 128, tmp_path)
        dest, actions = _drive(
            _state(report, test_retest_count=2, skip_approvals=True), monkeypatch
        )
        assert dest == "cleanup"
        assert "wall-terminal" in actions
        dest2, actions2 = _drive(
            _state(report, test_retest_count=2, skip_approvals=False,
                   slug="w934-lane-cap2-com"),
            monkeypatch,
        )
        assert dest2 == "human_approval"

    def test_infra_only_terminal_parks(self, tmp_path, monkeypatch, killswitch_on):
        """2.3 — classes == {infra} at the cap → park (beat-resume), NOT a
        terminal cleanup. The infra vocabulary rides the issue DETAILS (the
        report-level infra park arm reads messages only, so the mixed rule
        keeps this shape OUT of the arm-1 park and INTO the lane)."""
        report = _wall_report(
            crash_error=(
                "Traceback (most recent call last):\nValueError: discovery "
                "ended with no rows"
            ),
            discovery_coverage={
                "ran_phase1": True, "stop_reason": "", "found": 0,
            },
            remediation=None,
            issues=[
                {
                    "severity": "high",
                    "message": "discovery returned no URLs this window",
                    "details": "uc relay preflight FAILED (port 9): upstream "
                               "answered 'HTTP/1.1 502 Bad Gateway' — declining "
                               "to stage",
                }
            ],
        )
        _stamp(report, -1, tmp_path)
        assert report["complaint_classes"]["classes_present"] == ["infra"]
        dest, actions = _drive(
            _state(report, test_retest_count=2), monkeypatch
        )
        assert dest == "park_browser_unavailable"

    def test_all_throttled_walls_park_at_cap(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.3b — a wall-only report on an all-tiers-THROTTLED window parks
        too (our-side outage → beat-resume, not a cleanup)."""
        report = _flagship_report()
        _stamp(report, 128, tmp_path)
        dest, _ = _drive(
            _state(report, test_retest_count=2, access_wall_all_throttled=True),
            monkeypatch,
        )
        assert dest == "park_browser_unavailable"

    def test_strategy_verdict_never_intercepted(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.4 (RENAMED per master BUILDER NOTES 7) — BOTH halves asserted
        POSITIVELY: a plain "blocked" wall-only fixture AND an all-tiers
        fixture with a classify "strategy" verdict route to
        scraper_analyzer. The deployed wave-93 site-history uc flip rides
        the strategy ladder; intercepting it would starve yeti-class
        COMPLETED conversions."""
        plain = _wall_report(
            crash_error="site blocked the crawler",
            discovery_coverage={"ran_phase1": True, "stop_reason": "", "found": 0},
            remediation=None,
        )
        _stamp(plain, 128, tmp_path)
        dest_a, _ = _drive(_state(plain, slug="w934-strat-plain-com"), monkeypatch)
        assert dest_a == "scraper_analyzer", (
            "a plain 'blocked' strategy verdict keeps the strategy ladder"
        )
        alltiers = _wall_report(remediation=None)
        _stamp(alltiers, 128, tmp_path)
        dest_b, _ = _drive(_state(alltiers, slug="w934-strat-tiers-com"), monkeypatch)
        assert dest_b == "scraper_analyzer", (
            "even all-tiers evidence must not intercept a strategy verdict"
        )

    def test_ban_abort_beats_lane_crash_none_no_raise(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.5a (belt-alive, master BUILDER NOTES 8) — crash_error=None +
        wall stamp must NOT raise (the sentinel belt scans
        ``str(report.get('crash_error') or '')``), and the legacy verdict
        stands."""
        rep = _wall_report(
            crash_error=None,
            discovery_coverage={
                "ran_phase1": True, "stop_reason": "empty_render", "found": 0,
            },
            remediation=None,
        )
        _stamp(rep, -1, tmp_path)
        st = _state(rep, slug="w934-belt-none-com")
        dest_stamped, _ = _drive(st, monkeypatch)
        st_legacy = dict(st)
        st_legacy["test_report"] = {
            k: v for k, v in rep.items() if k != "complaint_classes"
        }
        for i in st_legacy["test_report"]["issues"]:
            i.pop("complaint_class", None)
        dest_legacy, _ = _drive(st_legacy, monkeypatch)
        assert dest_stamped == dest_legacy == "scraper_analyzer"

    def test_ban_abort_sentinel_in_script_checks_arms(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.5b (belt-alive) — the sentinel ONLY in
        script_checks.crash_error must still arm the ban-abort exclusion
        (proving the named ``_carries_ban_abort(report, _reason)`` call is
        live: the helper reads script_checks, the belt conjunct does not),
        and the classify ban-abort verdict keeps its arms."""
        rep = _wall_report(
            crash_error=None,
            remediation=None,
            script_checks={
                "crash_error": (
                    "BAN-ABORT: blocked after 5 consecutive bans "
                    "(last=https://example.com/p/1)"
                )
            },
        )
        _stamp(rep, 128, tmp_path)
        dest, actions = _drive(_state(rep, slug="w934-belt-sc-com"), monkeypatch)
        assert "wall-retest" not in actions
        assert dest == "scraper_analyzer", (
            "the ban-abort strategy verdict (sentinel + 0 rows) keeps its arms"
        )

    def test_disk_evidence_precondition_blocks_the_lane(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2a.2 (ADV-1 B2 / RS D2) — wall stamp + REAL disk output items →
        the lane must NOT fire: the exhausted-gate intake rescue that reads
        workspace output files keeps working (a mixed cycle that banked rows
        then hit a wall report converts today's COMPLETED into FAILED without
        this). Contrast: the same fixture WITHOUT the disk file enters the
        lane."""
        slug = "w934-disk-evidence-com"
        ws = tmp_path / "workspace" / slug
        ws.mkdir(parents=True)
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        draft = ws / "scraper_draft.py"
        draft.write_text("# draft")
        os.utime(draft, (1_000_000_000, 1_000_000_000))
        (ws / "output_20261212_090000.json").write_text(json.dumps({
            "products": [
                {"title": "Real Widget", "price": "9.99",
                 "url": "https://example.com/p/1"}
            ]
        }))
        report = _flagship_report()
        _stamp(report, 128, tmp_path)
        dest, actions = _drive(_state(report, slug=slug), monkeypatch)
        assert "wall-retest" not in actions, (
            "disk ground truth outranks the wall stamp — the lane must not fire"
        )
        assert dest in ("field_confirmation", "code_writer"), (
            f"the working-scraper rescue keeps its legacy destinations "
            f"(got {dest})"
        )
        # contrast: without the disk output the same fixture enters the lane
        slug2 = "w934-disk-evidence-bare-com"
        ws2 = tmp_path / "workspace" / slug2
        ws2.mkdir(parents=True)
        d2 = ws2 / "scraper_draft.py"
        d2.write_text("# draft")
        os.utime(d2, (1_000_000_000, 1_000_000_000))
        report2 = _flagship_report()
        _stamp(report2, 128, tmp_path)
        dest2, actions2 = _drive(_state(report2, slug=slug2), monkeypatch)
        assert dest2 == "code_tester" and "wall-retest" in actions2

    def test_mixed_report_keeps_fix_ladder(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.6 — wall+mapping mixed (2665 c1) → the lane is inert
        (has_fixable) → the mapping remap arm keeps its destination."""
        rep = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.55,
            "issues": [
                {"severity": "high",
                 "message": "Phase 1 discovery returned 0 urls"},
                {"severity": "high", "field": "price",
                 "message": "price missing on the sampled row"},
            ],
            "results": {"successful_extractions": 1},
            "discovery_coverage": {"ran_phase1": True, "stop_reason": "",
                                   "found": 0},
            "remediation": {"target": "mapping", "fields": ["price"]},
        }
        _stamp(rep, 128, tmp_path)
        dest, actions = _drive(_state(rep, slug="w934-mixed-com"), monkeypatch)
        assert dest == "product_analyzer"
        assert "wall-retest" not in actions

    def test_items_positive_never_enters_lane(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.7 — the 2482/W93.1-4b shape (items=12, navigate_error,
        reason-only target=scraper) → legacy writer cycle."""
        rep = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.8,
            "issues": [
                {"severity": "high",
                 "message": "discovery truncated — 12/12 rows extracted but "
                            "pagination stopped early"}
            ],
            "results": {"successful_extractions": 12},
            "discovery_coverage": {"ran_phase1": True,
                                   "stop_reason": "navigate_error", "found": 12},
            "remediation": {
                "target": "scraper",
                "reason": "fix the draft's discovery truncation, do NOT "
                          "switch strategy",
            },
        }
        _stamp(rep, -1, tmp_path)
        dest, _ = _drive(_state(rep, slug="w934-items-com"), monkeypatch)
        assert dest == "code_writer"

    def test_rs_d7_guard_zero_item_code_bug_stays_legacy(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """RS-D7 (master §1c item 5, router half) — a zero-item code bug
        described with blocked vocabulary, NO checkpoint (-1), no wall
        stop_reason → class code, has_fixable → legacy code_writer."""
        rep = _wall_report(
            issues=[
                {
                    "severity": "high",
                    "field": "user_agent",
                    "message": "all requests blocked by the draft's missing "
                               "User-Agent header",
                }
            ],
            crash_error="ValueError: all requests failed",
            discovery_coverage={"ran_phase1": True, "stop_reason": "", "found": 0},
        )
        _stamp(rep, -1, tmp_path)
        assert rep["complaint_classes"]["classes_present"] == ["code"]
        dest, actions = _drive(_state(rep, slug="w934-rsd7-com"), monkeypatch)
        assert dest == "code_writer"
        assert "wall-retest" not in actions

    def test_marimekko_pin_still_green(self, tmp_path, monkeypatch, killswitch_on):
        """2.10 — the wave-20 prod fixture through the full router → fix
        ladder (parity at router level)."""
        rep = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.8,
            "ready_for_execution": False,
            "results": {"successful_extractions": 1},
            "crash_error": "",
            "discovery_coverage": {
                "ran_phase1": True, "stop_reason": "all_tiers_blocked",
                "discovered_urls": 0, "probe_scope": "discover_only",
            },
            "remediation": {
                "target": "scraper",
                "field": "discovery",
                "fix": "mode gate lets input_urls.json override --fresh-discovery",
            },
            "issues": [
                {"severity": "high",
                 "message": "Phase 1: SKIPPED (url_list mode with 1 seed URLs)"}
            ],
        }
        dest, _ = _drive(_state(rep, slug="w934-marimekko-com"), monkeypatch)
        assert dest == "code_writer"

    def test_pass_verdict_routing_byte_identical(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.11 — PASS fixtures with and without the stamp route identically
        (the lane and conversion override are both PASS-blind)."""
        pass_rep = {
            "overall_assessment": "PASS",
            "confidence_score": 0.9,
            "ready_for_execution": True,
            "results": {"successful_extractions": 5},
            "issues": [],
            "phases_tested": {"phase1_discovery": True, "phase2_extraction": True},
        }
        st = _state(dict(pass_rep), slug="w934-pass-com")
        dest_plain, _ = _drive(st, monkeypatch)
        stamped = dict(pass_rep)
        _stamp(stamped, -1, tmp_path)
        dest_stamped, _ = _drive(_state(stamped, slug="w934-pass2-com"), monkeypatch)
        assert dest_plain == dest_stamped

    def test_access_wall_counter_source_untouched(self):
        """2.12 — the access-wall counter is untouched by this wave: no
        complaint vocabulary inside ``_access_wall_update``."""
        src = open(
            os.path.join(ROOT, "webapp", "agents", "graph.py"), encoding="utf-8"
        ).read()
        i = src.index("def _access_wall_update")
        block = src[i:src.find("\ndef ", i + 10)]
        assert "complaint" not in block.lower()
        assert "_ACCESS_WALL_STOP_REASONS" in block


# ═════════════════════════════════════════════════════════════════════════
# §2b — the retest-budget-exhausted conversion gate
# ═════════════════════════════════════════════════════════════════════════


def _retest_report(**over):
    """429-shaped report (classify → retest) with wall-only unfixable
    issues. retest budget already spent (test_retest_count=2)."""
    rep = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.35,
        "issues": [dict(_WALL_ISSUE)],
        "crash_error": "429 Too Many Requests — rate limited",
        "results": {"successful_extractions": 0},
        "discovery_coverage": {"ran_phase1": True, "stop_reason": "", "found": 0},
        "remediation": {
            "target": "scraper",
            "reason": "discovery logic is proven — the wall blocked the window",
        },
    }
    rep.update(over)
    return rep


class TestRetestConversionGate:
    def test_retest_exhausted_conversion_stopped_for_unfixable(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.8 — an UNPROVEN/infra wall is not a code-fix failure: the
        conversion that turns it into a writer cycle stops → honest
        terminal instead."""
        rep = _retest_report()
        _stamp(rep, 128, tmp_path)
        dest, actions = _drive(
            _state(rep, test_retest_count=2, skip_approvals=True,
                   slug="w934-conv-com"),
            monkeypatch,
        )
        assert dest == "cleanup"
        assert "retest-exhausted-unfixable" in actions
        assert "code-fix" not in actions

    def test_retest_exhausted_conversion_kept_for_fixable(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """2.9 — a fixable stamp keeps the legacy conversion byte-identically
        (_action = "scraper" → code_writer)."""
        rep = _retest_report(
            issues=[
                {"severity": "high",
                 "message": "price selector returned None on 3 of 5 items"}
            ],
            crash_error="429 Too Many Requests — rate limited",
        )
        _stamp(rep, -1, tmp_path)
        assert rep["complaint_classes"]["has_fixable_issues"] is True
        dest, actions = _drive(
            _state(rep, test_retest_count=2, skip_approvals=True,
                   slug="w934-conv-fix-com"),
            monkeypatch,
        )
        assert dest == "code_writer"
        assert "code-fix" in actions

    def test_conversion_d3a_empty_classes_stays_legacy(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """D3a — a crash-only report (empty issues → empty classes) keeps
        the legacy conversion: vacuous stamps must not termininate. (The
        crash says "429" without the gateway marker phrases, so the
        report-level infra park arm doesn't claim it first.)"""
        rep = _retest_report(issues=[], crash_error="HTTP code 429 returned")
        _stamp(rep, -1, tmp_path)
        assert rep["complaint_classes"]["classes_present"] == []
        dest, _ = _drive(
            _state(rep, test_retest_count=2, skip_approvals=True,
                   slug="w934-conv-empty-com"),
            monkeypatch,
        )
        assert dest == "code_writer"

    def test_conversion_d3b_pass_verdict_stays_legacy(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """D3b — a low-confidence PASS at the conversion point keeps the
        legacy conversion (PASS routing byte-identical, scrub half 2)."""
        rep = _retest_report(
            overall_assessment="PASS",
            confidence_score=0.4,
        )
        _stamp(rep, 128, tmp_path)
        dest, _ = _drive(
            _state(rep, test_retest_count=2, skip_approvals=True,
                   slug="w934-conv-pass-com"),
            monkeypatch,
        )
        assert dest == "code_writer"


# ═════════════════════════════════════════════════════════════════════════
# RS D5 — the wave-931 FileNotFoundError shape at ROUTER level
# ═════════════════════════════════════════════════════════════════════════


class TestWave931RouterLevelPin:
    def test_seed_missing_harness_routes_wall_lane(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """RS D5 (master §6.2) — the FileNotFoundError-input_urls shape WITH
        a harness stamp routes via the wall lane: retest ×2 → honest
        terminal. (The seed vocabulary is quoted into ONE ISSUE per R2
        advisory D — derivation is per-issue; the classify-level pin in
        test_wave931_router_guard.py stays untouched.)"""
        rep = {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.35,
            "issues": [
                {
                    "severity": "high",
                    "field": "seed",
                    "message": "input_urls.json: No such file or directory "
                               "(FileNotFoundError) — the run started with "
                               "NO seed",
                }
            ],
            "crash_error": (
                'Traceback (most recent call last):\n  File "scraper_draft.py", '
                "line 543, in load_urls_from_file\nFileNotFoundError: [Errno 2] "
                "No such file or directory: 'input_urls.json'"
            ),
            "results": {"successful_extractions": 0},
            "discovery_coverage": {"ran_phase1": True, "stop_reason": "",
                                   "found": 0},
        }
        _stamp(rep, -1, tmp_path)
        assert rep["complaint_classes"]["classes_present"] == ["harness"]
        st = _state(rep, slug="w934-d5-com", skip_approvals=True)
        dest1, actions1 = _drive(dict(st), monkeypatch)
        assert dest1 == "code_tester" and actions1 == ["wall-retest"]
        st["test_retest_count"] = 1
        dest2, actions2 = _drive(dict(st), monkeypatch)
        assert dest2 == "code_tester" and actions2 == ["wall-retest"]
        st["test_retest_count"] = 2
        dest3, actions3 = _drive(dict(st), monkeypatch)
        assert dest3 == "cleanup"
        assert "wall-terminal" in actions3

    def test_kill_switch_off_replays_legacy_destinations(
        self, tmp_path, monkeypatch
    ):
        """The OFF-state contract at the router seams: with the switch off a
        STAMPED wall fixture routes byte-identically to legacy (the wall
        lane and the conversion override are both inert)."""
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        rep = _flagship_report()
        _stamp(rep, 128, tmp_path)
        assert "complaint_classes" not in rep, "off → stamp is a no-op"
        dest, actions = _drive(_state(rep), monkeypatch)
        assert dest in ("scraper_analyzer", "code_writer")
        assert "wall-retest" not in actions and "wall-terminal" not in actions


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
