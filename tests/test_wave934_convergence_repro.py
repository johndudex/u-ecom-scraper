"""[wave-93.4 P1 §6a/§7] THE DONE-BAR DETERMINISTIC PROOF — convergence repro.

Prod-2665 shape: a cascade that burned THREE writer windows against a site
wall and died FAILED. Post-fix, the same report sequence spends ONE writer
cycle on the genuinely fixable complaint (the divergence cycle), re-tests
past the wall without touching the budget, and walks out the COMPLETED door
when the wall clears — or terminates honestly (wall-terminal) when it never
does. The legacy kill-switch replay pins the §4 pre-fix table byte-identical
(the kill-switch A/B proof).

Everything here is deterministic (pure router harness, no LLM, no I/O beyond
tmp_path fixtures):

- Fixture builders craft 2665-shaped report dicts; STAMPS COME FROM THE REAL
  ``derive_complaint_classes`` (via ``stamp_complaint_classes`` — never
  hand-written; a guard test re-derives and compares).
- ``route_after_testing(state)`` is driven directly (idiom:
  test_wave40_state_channel_contract.py:180-200 — plain state dicts +
  monkeypatched ``_log_cascade``; tmp_path provides the workspace/output
  files ``_scraper_has_real_items`` needs).
- The DRIVER replays the graph's per-cycle bookkeeping between cycles, with
  source pointers — the rules themselves stay pinned by their existing tests:
    * writer-entry bump      graph.py:9570-9582 (truthy report, != sentinel);
    * writer-entry B3 ledger graph.py:9597-9655 (fingerprint ledgered,
      grace allowance consumed when the entry is budget-exhausted);
    * tester no-verdict bump graph.py:12557-12564 — never fires here: every
      driven cycle HANDS the tester a verdict (exactly one of the two bumps
      fires per cycle in prod; the writer half is the only one reachable);
    * same-draft retest +1   graph.py:12476-12480 (the fingerprint never
      changes in these sequences, so the reset half is unreachable).

OFF-state deltas scope (master kill-switch contract): the legacy replay
below covers the two GATED ROUTING seams (the wall lane and the
retest-conversion override) byte-identical when off. The two documented
ungated ROUTING deltas that REMAIN when off (B.1 transport-death classify
arm, B.2 gateway-5xx park family) and the two ungated BEHAVIOR families
(seed heal, runner twin) do not appear in these fixtures — deliberately,
per the master OFF-deltas block; they are pinned by their own files
(test_wave934_transport_death_classifier.py, test_wave932_d3_seed_staging.py).

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_convergence_repro.py -q'
"""
from __future__ import annotations

import importlib
import inspect
import json
import os
import re
import sys
from io import StringIO

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

from django.conf import settings as dj_settings  # noqa: E402
from django.core.management import call_command  # noqa: E402
from langgraph.types import RunnableConfig  # noqa: E402

rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402
graph = importlib.import_module("agents.graph")  # noqa: E402
constants = importlib.import_module("agents.constants")  # noqa: E402
state_mod = importlib.import_module("agents.state")  # noqa: E402

MAX_TEST_RETRIES = constants.MAX_TEST_RETRIES
FINAL_RETRY_SENTINEL = constants.FINAL_RETRY_SENTINEL


@pytest.fixture()
def killswitch_on(monkeypatch):
    monkeypatch.delenv("SCRAPER_COMPLAINT_ROUTING", raising=False)


# ═════════════════════════════════════════════════════════════════════════
# 2665-shaped fixtures — stamps ALWAYS via the real derivation
# ═════════════════════════════════════════════════════════════════════════


def _mixed_report(**over) -> dict:
    """2665 cycle 1 — the divergence cycle (D4a): THIS window fetched and
    parsed 1 HTTP-200 seed row while discovery claimed 0 URLs, so the
    zero-discovery claim is a CODE bug and the price gap is a MAPPING-named
    field. remediation.target stays ``scraper`` (2665 c1's real shape —
    master §6.1) so the destination is the code_writer fix lane, not the
    product_analyzer remap."""
    rep = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.5,
        "issues": [
            {
                "severity": "high",
                "field": "url",
                "message": "Phase 1 discovery returned 0 URLs",
            },
            {
                "severity": "high",
                "field": "price",
                "message": "price missing on the sampled row",
            },
        ],
        "results": {"successful_extractions": 1},
        "discovery_coverage": {"ran_phase1": True, "stop_reason": "", "found": 0},
        "remediation": {
            "target": "scraper",
            "fields": ["price"],
            "reason": "the seed row proves the site is reachable — fix discovery",
        },
    }
    rep.update(over)
    return rep


def _wall_only_report(**over) -> dict:
    """2665 cycle 4 shape: zero items, a 403-on-all-tiers crash, 128
    checkpoint URLs banked (the discovery logic is PROVEN), reason-only
    target=scraper remediation, and the issues carry field keys per the real
    shape (derivation is per-issue — steps 4 classify wall on the blocked
    vocabulary; remediation text alone never classifies)."""
    rep = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.35,
        "issues": [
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
        "results": {"successful_extractions": 0},
        "crash_error": "Cloudflare 403 on all tiers",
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


def _pass_report(**over) -> dict:
    """The wall cleared: PASS at the certified bar with both phases tested
    → the COMPLETED door (field_confirmation → run_execution)."""
    rep = {
        "overall_assessment": "PASS",
        "confidence_score": 0.9,
        "ready_for_execution": True,
        "issues": [],
        "results": {"successful_extractions": 3},
        "phases_tested": {"phase1_discovery": True, "phase2_extraction": True},
    }
    rep.update(over)
    return rep


def _stamp(report: dict, checkpoint_urls: int, tmp_path) -> dict:
    """Stamp via the REAL derivation. The write-back tolerates a missing
    workspace file (the lane-test idiom)."""
    ws = tmp_path / "no-write-here"
    ws.mkdir(exist_ok=True)
    return rat.stamp_complaint_classes(
        report, workspace_dir=str(ws), checkpoint_urls=checkpoint_urls
    )


# ═════════════════════════════════════════════════════════════════════════
# The DRIVER — replays the graph's per-cycle bookkeeping between routes
# ═════════════════════════════════════════════════════════════════════════


class Driver:
    """Drive route_after_testing cycle by cycle, applying the documented
    graph bookkeeping between cycles. The bump/ledger RULES stay pinned by
    their existing tests; this driver replays them so the deterministic
    sequence reproduces the real cycle arithmetic (plan §4 trace table)."""

    def __init__(self, monkeypatch, tmp_path, slug: str = "w934-repro-example-com"):
        self.state: dict = {
            "job_id": 0,
            "site_slug": slug,
            "url": "https://example.com/",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "test_retest_count": 0,
            "skip_approvals": True,
            "scraper_analysis": {"strategy": "playwright"},
        }
        self.actions: list[str] = []
        self.dests: list[str] = []
        # empty PROJECT_ROOT: no workspace output files → the disk-evidence
        # precondition (not _scraper_has_real_items) is deterministic
        root = tmp_path / "wsroot"
        root.mkdir(exist_ok=True)
        monkeypatch.setenv("PROJECT_ROOT", str(root))
        monkeypatch.setattr(
            rat, "_log_cascade",
            lambda s, a, r: self.actions.append(a), raising=True,
        )

    def cycle(self, report: dict) -> str:
        self.state["test_report"] = report
        dest = rat.route_after_testing(self.state)
        self.dests.append(dest)
        self._apply(dest, report)
        return dest

    def _apply(self, dest: str, report: dict) -> None:
        if dest == "code_writer":
            # graph.py:9570-9582 — writer entry with a truthy test report
            # bumps test_retry_count (skips the FINAL sentinel).
            if report and self.state.get("test_retry_count") != FINAL_RETRY_SENTINEL:
                # graph.py:9597-9655 — B3 bookkeeping keys on the PRE-bump
                # count: the fingerprint is ledgered, and the grace allowance
                # is consumed when the entry is budget-exhausted.
                pre = int(self.state.get("test_retry_count") or 0)
                fp = rat._remediation_fingerprint(report)
                if fp:
                    seen = list(self.state.get("remediation_fps_seen") or [])
                    if (
                        pre >= MAX_TEST_RETRIES
                        and int(self.state.get("remediation_grace_used") or 0) < 1
                        and fp not in seen
                    ):
                        self.state["remediation_grace_used"] = (
                            int(self.state.get("remediation_grace_used") or 0) + 1
                        )
                    if fp not in seen:
                        seen.append(fp)
                    self.state["remediation_fps_seen"] = seen
                self.state["test_retry_count"] = pre + 1
            # graph.py:12557-12564 — the tester no-verdict bump is the OTHER
            # half of "exactly one of the two fires per cycle"; it is
            # unreachable in this harness because every driven cycle hands
            # the tester a verdict.
        elif dest == "code_tester":
            # graph.py:12476-12480 — same-draft retest: the draft fingerprint
            # never changes across these sequences (no writer ran), so the
            # counter increments; a changed draft would reset it to 0 (pinned
            # by the graph-side tests, not replayed here).
            self.state["test_retest_count"] = (
                int(self.state.get("test_retest_count") or 0) + 1
            )


def _regenerated_wall_report() -> dict:
    """The wall report describing the REGENERATED draft. Cycle 1's writer
    window rewrote the scraper, so the next wall verdict carries a distinct
    structural identity (issue_type stamps — read by NOTHING in the
    classifier or the derivation, only by _remediation_fingerprint). This is
    the '(new fingerprint)' precondition of §4's c3 grace row and the
    prod-2665 trace (recon §3: c3's grace fired on a never-attempted fp);
    with a byte-frozen report the fp-seen guard lands c3 at cleanup instead,
    and the §4 table's 'grace spent, fp seen → cleanup' at c4 could never
    happen."""
    rep = _wall_only_report()
    for i in rep["issues"]:
        i["issue_type"] = "DISCOVERY_BLOCKED"
    return rep


def _drive_sequence(monkeypatch, tmp_path, *, stamped: bool, cycles: int):
    """Run the scripted cycles: cycle 1 is the mixed divergence report, the
    following cycles are wall-only reports (a wall that never clears within
    the window); from cycle 3 the report describes the regenerated draft.
    Returns (dests, actions, final state)."""
    d = Driver(monkeypatch, tmp_path)
    for n in range(cycles):
        if n == 0:
            rep = _mixed_report()
        elif n == 1:
            rep = _wall_only_report()
        else:
            rep = _regenerated_wall_report()
        if stamped:
            rep = _stamp(rep, 128, tmp_path)
        d.cycle(rep)
    return d.dests, d.actions, d.state


# ═════════════════════════════════════════════════════════════════════════
# 5.1 — THE DONE-BAR: wall clears → COMPLETED door, ONE writer cycle
# ═════════════════════════════════════════════════════════════════════════


class TestWallClearsDoneBar:
    def test_wall_clears_converts_to_completed(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """§6a scripted sequence: c1 mixed (divergence) → code_writer
        (retry 0→1); c2 wall-only → code_tester via the WALL LANE (retest
        1/2, retry UNCHANGED, budget untouched); c3 wall clears → PASS →
        field_confirmation (the COMPLETED door)."""
        d = Driver(monkeypatch, tmp_path)

        # ── c1: mixed divergence cycle ────────────────────────────────────
        rep1 = _stamp(_mixed_report(), 128, tmp_path)
        cc1 = rep1["complaint_classes"]
        # derivation assertions (§6a step 1): divergence flagged, fixable
        assert cc1["divergence"] == "discovery_zero_vs_seed_yield"
        assert cc1["has_fixable_issues"] is True
        assert cc1["classes_present"] == ["code", "mapping"]
        dest1 = d.cycle(rep1)
        assert dest1 == "code_writer"
        assert d.state["test_retry_count"] == 1, "writer-entry bump 0→1"

        # ── c2: wall-only (2665 c4) → the wall lane ───────────────────────
        rep2 = _stamp(_wall_only_report(), 128, tmp_path)
        cc2 = rep2["complaint_classes"]
        assert cc2["classes_present"] == ["wall"]
        assert cc2["has_fixable_issues"] is False
        assert cc2["checkpoint_urls"] == 128
        dest2 = d.cycle(rep2)
        assert dest2 == "code_tester", (
            "the wall lane re-tests the SAME draft instead of a writer window"
        )
        assert d.actions[-1] == "wall-retest"
        assert d.state["test_retry_count"] == 1, (
            "the wall lane must NOT consume the writer budget (retry unchanged)"
        )
        assert d.state["test_retest_count"] == 1, "same-draft retest 1/2"

        # ── c3: the wall cleared → PASS → COMPLETED door ──────────────────
        dest3 = d.cycle(_stamp(_pass_report(), 128, tmp_path))
        assert dest3 == "field_confirmation"

        # ── cross-sequence done-bar assertions ────────────────────────────
        writer_cycles = [i for i, x in enumerate(d.dests) if x == "code_writer"]
        assert writer_cycles == [0], (
            f"exactly ONE code_writer destination across the sequence "
            f"(got {d.dests})"
        )
        assert d.dests[1] not in ("code_writer", "scraper_analyzer"), (
            f"zero writer/strategy destinations on the wall-only cycle "
            f"(got {d.dests})"
        )
        assert d.actions == ["code-fix", "wall-retest"], (
            f"the [CASCADE] trace tells the convergence story (got {d.actions})"
        )
        assert d.state["test_retry_count"] == 1, (
            "job ends at the COMPLETED door with retry 1 ≤ MAX_TEST_RETRIES"
        )

    def test_stamps_come_from_the_real_derivation(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """Guard: no hand-written stamps anywhere in this harness — every
        fixture's stamp equals a fresh derivation of the same report (the
        per-issue complaint_class keys the stamp adds cannot change the
        derivation: _issue_text reads message/description/details only)."""
        for builder in (_mixed_report, _wall_only_report, _pass_report):
            rep = builder()
            stamped = _stamp(rep, 128, tmp_path)
            fresh = rat.derive_complaint_classes(stamped, checkpoint_urls=128)
            assert stamped.get("complaint_classes") == fresh, (
                f"{builder.__name__}: the stamp must BE the derivation"
            )


# ═════════════════════════════════════════════════════════════════════════
# 5.2 — wall never clears → honest wall-terminal after ONE writer cycle
# ═════════════════════════════════════════════════════════════════════════


class TestWallNeverClears:
    def test_wall_never_clears_terminates_honest_with_one_writer_cycle(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """The TRUE 2665: the wall never clears. c1 mixed → writer (the only
        writer window); c2/c3 wall-only → bounded same-draft retests 1/2,
        2/2; c4 wall-only → wall-terminal (cleanup under skip_approvals) at
        retry_count 1. The [CASCADE] suffix sequence is exactly
        wall-retest → wall-retest → wall-terminal (the pre-action label is
        classify-dependent)."""
        d = Driver(monkeypatch, tmp_path)
        dest1 = d.cycle(_stamp(_mixed_report(), 128, tmp_path))
        assert dest1 == "code_writer"
        dest2 = d.cycle(_stamp(_wall_only_report(), 128, tmp_path))
        dest3 = d.cycle(_stamp(_wall_only_report(), 128, tmp_path))
        dest4 = d.cycle(_stamp(_wall_only_report(), 128, tmp_path))

        assert [dest1, dest2, dest3] == ["code_writer", "code_tester", "code_tester"]
        assert dest4 == "cleanup", "skip_approvals wall-terminal → honest cleanup"
        assert d.state["test_retry_count"] == 1, (
            "one writer cycle total — the wall never consumed fix budget"
        )
        assert d.actions[-3:] == ["wall-retest", "wall-retest", "wall-terminal"], (
            f"the wall terminal is the last [CASCADE] word (got {d.actions})"
        )
        assert d.actions[0] in ("code-fix", "refine-fix")
        assert d.state["test_retest_count"] == 2, "the shared 2-cap bound"


# ═════════════════════════════════════════════════════════════════════════
# 5.3 — kill switch OFF: the §4 pre-fix table, byte-identical (A/B proof)
# ═════════════════════════════════════════════════════════════════════════


class TestLegacyReplay:
    def test_kill_switch_off_replays_legacy_byte_identical(
        self, tmp_path, monkeypatch
    ):
        """§4 pre-fix table with SCRAPER_COMPLAINT_ROUTING=off on the SAME
        fixtures: code_writer → code_writer → grace code_writer → cleanup
        (the FAILED-equivalent cascade). 3 writer windows, retry 3, the
        remediation grace spent — exactly the prod-2665 arithmetic (recon §3).

        Scope (master OFF-deltas block): this replay pins the two GATED
        routing seams inert when off. The two ungated ROUTING deltas that
        remain when off (transport-death classify arm, gateway-5xx park
        family) and the ungated behavior families (seed heal, runner twin)
        do not appear in these fixtures — pinned by their own files."""
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        dests, actions, state = _drive_sequence(
            monkeypatch, tmp_path, stamped=False, cycles=4
        )
        assert dests == ["code_writer", "code_writer", "code_writer", "cleanup"], (
            f"the §4 pre-fix table (got {dests})"
        )
        assert state["test_retry_count"] == 3, "3 writer windows under the cap 2 + grace 1"
        assert state.get("remediation_grace_used") == 1, "the grace allowance is spent"
        assert "remediation-grace" in actions, "c3's never-attempted fix earns one grace cycle"
        assert actions.count("cascade-exhausted-cleanup") == 2, (
            "both exhausted cycles log the honest-failure row that becomes "
            "the FAILED terminal text"
        )
        assert "wall-retest" not in actions and "wall-terminal" not in actions, (
            "off → the wall lane is inert"
        )
        assert "retest-exhausted-unfixable" not in actions, (
            "off → the conversion override is inert"
        )

    def test_stamp_is_a_noop_when_off(self, tmp_path, monkeypatch):
        """Off → stamp_complaint_classes returns the report unchanged: no
        complaint_classes key, no per-issue classes, no write-back."""
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        ws = tmp_path / "off-ws"
        ws.mkdir()
        report = _wall_only_report()
        (ws / "test_report.json").write_text(json.dumps(report))
        out = rat.stamp_complaint_classes(
            report, workspace_dir=str(ws), checkpoint_urls=128
        )
        assert "complaint_classes" not in out
        assert all("complaint_class" not in i for i in out["issues"])
        assert "complaint_classes" not in json.loads(
            (ws / "test_report.json").read_text()
        ), "no workspace write-back when off"


# ═════════════════════════════════════════════════════════════════════════
# 5.4 — test_timing_contract_pinned (plan §7, all four assertions)
# ═════════════════════════════════════════════════════════════════════════


def _wall_lane_block(src: str) -> str:
    i = src.index("[wave-93.4 P1 §2a] Complaint-class WALL LANE")
    j = src.index("# Anti-bot guard:", i)
    return src[i:j]


def _conversion_block(src: str) -> str:
    i = src.index("[wave-93.4 P1 §2b] Retest-budget-exhausted conversion gate")
    j = src.index('_action = "scraper"   # legacy byte-identical', i)
    return src[i:j]


class TestTimingContractPinned:
    def test_derivation_is_pure_and_deterministic(self):
        """§7.1 — structural purity: derive_complaint_classes' source contains
        none of open(/httpx/requests/time.sleep/subprocess/probe (idiom:
        test_wave933_probe_async_service.py server-source pins); its only
        parameter beyond the report is an int, so it cannot probe. Called
        twice with the same dict → identical dict."""
        src = inspect.getsource(rat.derive_complaint_classes)
        for tok in ("open(", "httpx", "requests", "time.sleep", "subprocess", "probe"):
            assert tok not in src, f"derive_complaint_classes must not {tok!r}"
        sig = inspect.signature(rat.derive_complaint_classes)
        keyword_only = [
            p for p in sig.parameters.values() if p.kind == p.KEYWORD_ONLY
        ]
        assert [p.name for p in keyword_only] == ["checkpoint_urls"], (
            "the only derivation input beyond the report is an int"
        )
        rep = _wall_only_report()
        assert (
            rat.derive_complaint_classes(rep, checkpoint_urls=128)
            == rat.derive_complaint_classes(rep, checkpoint_urls=128)
        ), "determinism: same dict in, identical dict out"

    def test_writer_windows_strictly_fewer_post_fix(self, tmp_path, monkeypatch):
        """§7.2 — behavioral: the post-fix sequence spends its writer window
        ONLY on the mixed cycle (zero writer/strategy destinations on
        wall-only cycles); the legacy replay spends 3. post <= legacy —
        strictly fewer on this shape."""
        monkeypatch.delenv("SCRAPER_COMPLAINT_ROUTING", raising=False)
        post_dests, _post_actions, _post_state = _drive_sequence(
            monkeypatch, tmp_path, stamped=True, cycles=4
        )
        wall_cycle_dests = post_dests[1:]
        assert not set(wall_cycle_dests) & {"code_writer", "scraper_analyzer"}, (
            f"wall-only cycles must never reach a writer window (got {wall_cycle_dests})"
        )
        post_writers = post_dests.count("code_writer")
        assert post_writers == 1
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        legacy_dests, _legacy_actions, _legacy_state = _drive_sequence(
            monkeypatch, tmp_path, stamped=False, cycles=4
        )
        legacy_writers = legacy_dests.count("code_writer")
        assert legacy_writers == 3
        assert post_writers < legacy_writers, (
            f"post-fix writer windows ({post_writers}) must be strictly fewer "
            f"than legacy ({legacy_writers})"
        )

    def test_wall_lane_and_conversion_blocks_add_no_sleep(self):
        """§7.3 — the wall lane and the conversion gate add zero backoff (the
        429-retest arm's time.sleep backoff stays its own and is NOT reused):
        source-scan both gated blocks → time.sleep absent."""
        src = open(  # noqa: SIM115 (source scan, not I/O in the code under test)
            os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py"),
            encoding="utf-8",
        ).read()
        for name, block in (
            ("wall lane", _wall_lane_block(src)),
            ("conversion gate", _conversion_block(src)),
        ):
            assert "time.sleep" not in block, f"the {name} must not sleep"
        # the scan itself is live: the untouched 429 arm DOES carry a sleep
        assert "time.sleep" in src, "precondition: the module has sleeps to find"

    def test_stamp_runs_exactly_once_per_tester_cycle(self, tmp_path, monkeypatch):
        """§7.4 — the stamp wrapper's added I/O per tester cycle is one read +
        one write of test_report.json: count stamp_complaint_classes calls at
        the graph seam across TWO tester cycles → exactly 2 (1/cycle; the
        counter harness itself proven live by the second increment)."""
        calls = {"n": 0}
        real = rat.stamp_complaint_classes

        def _counting(report, **kw):
            calls["n"] += 1
            return real(report, **kw)

        monkeypatch.setattr(rat, "stamp_complaint_classes", _counting, raising=True)
        g = graph
        for n, builder in enumerate((_wall_only_report, _mixed_report)):
            slug = f"w934-seam-{n}-com"
            ws = tmp_path / "workspace" / slug
            ws.mkdir(parents=True)
            report = builder()
            p = ws / "test_report.json"
            p.write_text(json.dumps(report))
            import time as _time

            future = _time.time() + 120
            os.utime(p, (future, future))  # postdate the attempt stamp
            monkeypatch.setattr(dj_settings, "PROJECT_ROOT", str(tmp_path), raising=True)
            monkeypatch.setattr(g, "_get_project_root", lambda: str(tmp_path))
            monkeypatch.setattr(g, "_notify_phase", lambda *a, **k: None)
            monkeypatch.setattr(g, "set_tool_context", lambda *a, **k: None)
            monkeypatch.setattr(g, "clear_tool_context", lambda: None)
            monkeypatch.setattr(g, "build_code_tester_message", lambda state: [])
            monkeypatch.setattr(g, "_log_agent_context", lambda *a, **k: None)
            monkeypatch.setattr(g, "_start_heartbeat", lambda *a, **k: 0)
            monkeypatch.setattr(g, "_stop_heartbeat", lambda *a, **k: None)
            monkeypatch.setattr(g, "_agent_config", lambda *a, **k: {})
            monkeypatch.setattr(g, "_persist_agent_logs", lambda *a, **k: None)
            monkeypatch.setattr(g, "create_code_tester", lambda site_slug="", **_: object())
            monkeypatch.setattr(
                g, "_invoke_agent_with_timeout",
                lambda *a, **k: {"messages": ["verdict written"]},
            )
            monkeypatch.setattr(
                g, "_probe_phase1_discovery", lambda *a, **k: (False, None, None)
            )
            update = g._invoke_code_tester(
                {"job_id": 0, "site_slug": slug, "test_retry_count": 0,
                 "test_report": report},
                RunnableConfig(),
            )
            stamped = update.get("test_report") or {}
            assert stamped.get("complaint_classes"), (
                f"cycle {n}: the seam must stamp the adopted report"
            )
        assert calls["n"] == 2, (
            f"exactly one stamp per tester cycle (got {calls['n']} across 2)"
        )


# ═════════════════════════════════════════════════════════════════════════
# 5.5 — no new STATE keys (wave-40 channel contract guard)
# ═════════════════════════════════════════════════════════════════════════


class TestNoNewStateKeys:
    def test_no_new_state_keys(self):
        """Every state key the two gated blocks read is a DECLARED
        ScrapeState field, and the complaint class rides the report dict —
        never state (guards test_wave40_state_channel_contract.py:194)."""
        src = open(  # noqa: SIM115
            os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py"),
            encoding="utf-8",
        ).read()
        reads = set(
            re.findall(
                r"state\.get\(\s*['\"](\w+)['\"]",
                _wall_lane_block(src) + _conversion_block(src),
            )
        )
        declared = set(state_mod.ScrapeState.__annotations__)
        assert reads <= declared, (
            f"undeclared STATE reads in the gated blocks: {reads - declared}"
        )
        assert reads, "precondition: the scan found the state reads"
        assert "complaint_classes" not in declared, (
            "the class rides the REPORT (report keys are free), never state"
        )
        summary_keys = set(rat.derive_complaint_classes(_mixed_report()))
        assert summary_keys & declared == set(), (
            f"the derivation summary must carry no state-shaped keys "
            f"(overlap: {summary_keys & declared})"
        )


# ═════════════════════════════════════════════════════════════════════════
# §6b — single-node smoke via run_node (state-shape drift catch)
# ═════════════════════════════════════════════════════════════════════════


class _EmptyQuery:
    def filter(self, *a, **k):
        return self

    def order_by(self, *a, **k):
        return self

    def first(self):
        return None


class TestRunNodeSmoke:
    def test_run_node_state_shape_reaches_same_destination(
        self, tmp_path, monkeypatch, killswitch_on
    ):
        """§6b second bullet — drive the wall fixture through
        run_node's REAL state-construction path (test_report.json loaded
        into state at run_node.py:254) and route THAT state: the same
        code_tester destination outside the unit harness's minimal dicts.

        The command's node dispatch is intercepted (run_node would invoke
        the tester LLM); the state it builds — artifact-loading, identity
        resolution, content-type config — is exactly what we want to route.

        The two identity ORM reads are stubbed to no-rows instead of using
        pytest.mark.django_db: this dev stack holds Postgres at its
        connection ceiling, so django_db fixtures fail ENVIRONMENT-WIDE right
        now (test_wave92's TestS12RunNodeTtlGate errors identically). The
        smoke needs no rows — a job-less run_node derives page_type/input_mode
        defaults and skips the ProbeCache hint on an empty host — and the
        routing under test reads none of those fields."""
        from scraper.models import ScrapeJob, Site

        monkeypatch.setattr(Site, "objects", _EmptyQuery(), raising=True)
        monkeypatch.setattr(ScrapeJob, "objects", _EmptyQuery(), raising=True)
        slug = "w934-runnode-com"
        monkeypatch.setattr(dj_settings, "PROJECT_ROOT", str(tmp_path), raising=True)
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        ws = tmp_path / "workspace" / slug
        ws.mkdir(parents=True)
        (ws / "scraper_analysis.json").write_text(
            json.dumps({"strategy": "playwright"})
        )
        report = _wall_only_report()
        (ws / "test_report.json").write_text(json.dumps(report))
        # stamp THROUGH the real wrapper — this time the workspace file
        # EXISTS, so the write-back (the archived copy's channel) runs too
        stamped = rat.stamp_complaint_classes(
            json.loads((ws / "test_report.json").read_text()),
            workspace_dir=str(ws),
            checkpoint_urls=128,
        )
        (ws / "test_report.json").write_text(json.dumps(stamped))
        assert stamped["complaint_classes"]["primary_class"] == "wall"
        on_disk = json.loads((ws / "test_report.json").read_text())
        assert on_disk["complaint_classes"] == stamped["complaint_classes"], (
            "the write-back landed in the file run_node will load"
        )

        captured: dict = {}

        def _fake_invoke(state, config):
            captured["state"] = state
            return {}

        monkeypatch.setattr(graph, "_invoke_code_tester", _fake_invoke, raising=True)
        call_command("run_node", slug, "code_tester", "--fresh", stdout=StringIO())

        st = captured.get("state")
        assert st, "run_node must build and hand off the node state"
        cc = (st.get("test_report") or {}).get("complaint_classes") or {}
        assert cc.get("primary_class") == "wall", (
            "run_node loaded the STAMPED fixture (test_report.json → state)"
        )
        assert st.get("test_retry_count") == 0
        monkeypatch.setattr(
            rat, "_log_cascade", lambda s, a, r: None, raising=True
        )
        dest = rat.route_after_testing(st)
        assert dest == "code_tester", (
            f"the run_node-shaped state routes to the wall lane too (got {dest})"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
