"""[wave-93.4 P1] Complaint-class ONTOLOGY — derive/stamp/verdict seam.

The P1 convergence axis stamps every test report with a deterministic
complaint class per issue (``wall / infra / harness / code / mapping``)
derived ONLY from evidence the pipeline already gathered (infra markers,
launch/transport regexes, blocked vocabulary, discovery stop_reason,
extracted-item count, banked-URL checkpoint count). Three consumers read the
stamp: the router wall lane, the writer brief (NOT-YOURS partition), and the
finalize diagnosis (terminal class suffix).

Contract pinned here (base plan §8 tests 1.1-1.11 + master amendments):

- ``derive_complaint_classes`` is PURE (dict-in/dict-out, zero I/O, zero
  LLM, zero sleeps) and deterministic;
- first-hit-wins per issue: infra (markers/transport/launch vocabulary) →
  harness (SEED_STAGE_ABSENT_STAMP, then the FileNotFoundError
  ``_SEED_MISSING_RE``) → divergence code claim → evidence-anchored wall →
  remediation-field mapping → default code;
- the wall class is EVIDENCE-ANCHORED (master C2-B1/RS-D7): ``wall_proven``
  needs items==0 AND (checkpoint banked >0 OR all-tiers evidence OR a
  wall stop_reason). A zero-item code bug that merely DESCRIBES with
  blocked vocabulary ("all requests blocked by the draft's missing
  User-Agent header") keeps class=code (job-1641 FP family preserved);
- ``_rem_field_of`` NEVER fires on an empty field (master R3 GAP 1: the
  round-2 tail's ``"" in [""]`` would silently disarm the wall lane and the
  conversion gate on reason-only shapes);
- ``_concrete_scraper_fix`` is the NARROW bar (field|fix|fields only) and
  returns False FIRST via the ``wall_proven`` guard — remediation.fields
  alone would otherwise re-arm the writer on a proven wall;
- the stamp writes ONLY the ``complaint_classes`` key back into the
  workspace test_report.json (other keys byte-identical) and is fully
  gated on ``SCRAPER_COMPLAINT_ROUTING`` (call-time read, default on).

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_complaint_ontology.py -q'
"""
from __future__ import annotations

import importlib
import inspect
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
constants = importlib.import_module("agents.constants")  # noqa: E402


def _report(**over) -> dict:
    rep = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": 0.35,
        "issues": [],
        "results": {"successful_extractions": 0},
    }
    rep.update(over)
    return rep


def _issue(msg, *, sev="high", field=None, details=None) -> dict:
    i = {"severity": sev, "message": msg}
    if field:
        i["field"] = field
    if details:
        i["details"] = details
    return i


# ═════════════════════════════════════════════════════════════════════════
# §8 1.1-1.9 — the per-issue first-hit-wins ladder
# ═════════════════════════════════════════════════════════════════════════


class TestDeriveComplaintClasses:
    def test_wall_issue_classified_wall(self):
        """1.1 — 403/all-tiers issue + items=0 + banked checkpoint → wall,
        not fixable. (base §8 1.1)"""
        rep = _report(
            issues=[_issue("Phase 1 discovery returned 0 URLs (403 on all proxy tiers)")],
            crash_error="Cloudflare 403 on all tiers",
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=128)
        assert cc["classes_present"] == ["wall"]
        assert cc["primary_class"] == "wall"
        assert cc["has_fixable_issues"] is False

    def test_infra_issue_classified_infra(self):
        """1.2 — BS-502 banner (arm-1 marker vocabulary) and launch-death
        text (_LAUNCH_FAILURE_RE) both classify infra. (base §8 1.2)"""
        rep_a = _report(issues=[_issue("browser_service returned HTTP 502 — upstream unavailable")])
        cc_a = rat.derive_complaint_classes(rep_a)
        assert "infra" in cc_a["classes_present"]
        rep_b = _report(
            issues=[_issue("Playwright crashed: target page, context or browser has been closed")]
        )
        cc_b = rat.derive_complaint_classes(rep_b)
        assert "infra" in cc_b["classes_present"]

    def test_seed_missing_classified_harness(self):
        """1.3 — the canonical 2579 c3 FileNotFoundError vocabulary →
        harness (P2 vocabulary seam). Exact literals (ADV-2 F.7). (base §8 1.3)"""
        rep = _report(
            issues=[
                _issue(
                    "input_urls.json: No such file or directory "
                    "(FileNotFoundError: [Errno 2] No such file or directory: "
                    "'input_urls.json')"
                )
            ],
            crash_error=(
                "Traceback (most recent call last):\n  File scraper_draft.py, "
                "line 543, in load_urls_from_file\nFileNotFoundError: [Errno 2] "
                "No such file or directory: 'input_urls.json'"
            ),
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert cc["classes_present"] == ["harness"]
        assert cc["has_fixable_issues"] is False

    def test_seed_stage_absent_stamp_classified_harness(self):
        """The SEED_STAGE_ABSENT_STAMP head clause (the heal's OSError path —
        indistinguishable to the caller) keys the harness class via the
        constants import (master P1 §1c/§2e + P2 §A.4). The stamp check sits
        BEFORE the FileNotFoundError regex."""
        rep = _report(
            issues=[
                _issue(
                    "[seed staged] absent — no input_urls.json could be staged "
                    "(empty url_list payload, or the heal's write failed); the "
                    "run started with NO seed (row scope still judged)"
                )
            ],
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert cc["classes_present"] == ["harness"]

    def test_seed_stamp_constant_is_the_shared_literal(self):
        """ADV-2 F.7: the classifier consumes THE constant, so producer
        (shell_tools) and consumer (this module) can never drift."""
        assert rat.SEED_STAGE_ABSENT_STAMP == "[seed staged] absent"
        assert rat.SEED_STAGE_ABSENT_STAMP is constants.SEED_STAGE_ABSENT_STAMP

    def test_unknown_issue_defaults_code(self):
        """1.4 — arbitrary selector complaint → code (legacy-preserving
        default). No wall evidence: no checkpoint, no all-tiers token,
        no wall stop_reason. (base §8 1.4)"""
        rep = _report(
            issues=[_issue("price selector returned None on 3 of 5 sampled items")],
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert cc["classes_present"] == ["code"]
        assert cc["has_fixable_issues"] is True

    def test_mapping_fields_classified_mapping(self):
        """1.5 — remediation.target=mapping + named field issue → mapping
        (remap lane). (base §8 1.5)"""
        rep = _report(
            issues=[_issue("price missing on 4 of 5 items", field="price")],
            results={"successful_extractions": 5},
            remediation={"target": "mapping", "fields": ["price"]},
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert "mapping" in cc["classes_present"]
        assert cc["has_fixable_issues"] is True

    def test_divergence_seed_yield_beats_zero_discovery_wall_claim(self):
        """1.6 — 2665 c1: THIS window fetched + parsed HTTP-200 rows (items=1)
        while discovery claimed 0 → the discovery complaint is a CODE bug,
        never a wall; divergence flag set. (D4a)"""
        rep = _report(
            issues=[
                _issue("Phase 1 discovery returned 0 urls"),
                _issue("price missing on the sampled row", field="price"),
            ],
            results={"successful_extractions": 1},
            discovery_coverage={"ran_phase1": True, "stop_reason": "", "found": 0},
            remediation={"target": "mapping", "fields": ["price"]},
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=128)
        assert cc["divergence"] == "discovery_zero_vs_seed_yield"
        assert cc["classes_present"] == ["code", "mapping"]
        assert "wall" not in cc["classes_present"]
        assert cc["has_fixable_issues"] is True

    def test_checkpoint_proof_confirms_wall_not_code(self):
        """1.7 — 2665 c4: items=0 + 403 + checkpoint banked 128 → wall
        (past-window proof does NOT contradict a current-window block);
        checkpoint_urls carried. (D4b)"""
        rep = _report(
            issues=[_issue("Phase 1 discovery returned 0 URLs (403 forbidden)")],
            crash_error="Cloudflare 403 on all tiers",
            discovery_coverage={"ran_phase1": True, "stop_reason": "", "found": 0},
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=128)
        assert cc["classes_present"] == ["wall"]
        assert cc["checkpoint_urls"] == 128
        assert cc["has_fixable_issues"] is False

    def test_zero_item_code_bug_with_blocked_vocab_stays_code(self):
        """RS-D7 guard (master §1c item 5): a zero-item code bug DESCRIBED
        with blocked vocabulary — no checkpoint (-1), no wall stop_reason,
        no all-tiers token — keeps class=code → legacy writer cycle
        (job-1641 FP family)."""
        rep = _report(
            issues=[
                _issue(
                    "all requests blocked by the draft's missing User-Agent "
                    "header",
                    field="user_agent",
                )
            ],
            crash_error="ValueError: all requests failed",
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert cc["classes_present"] == ["code"]
        assert cc["has_fixable_issues"] is True

    def test_reason_only_target_scraper_zero_items_is_wall_only(self):
        """1.9 — the 2665 c3/c4 full shape: target=scraper with a reason-only
        remediation ("discovery logic is proven") on a proven zero-yield wall
        → has_fixable=False. (base §8 1.9)"""
        rep = _report(
            issues=[_issue("Phase 1 discovery returned 0 URLs (Cloudflare 403 on all tiers)")],
            crash_error="Cloudflare 403 on all tiers",
            discovery_coverage={"ran_phase1": True, "stop_reason": "all_tiers_blocked", "found": 0},
            remediation={
                "target": "scraper",
                "reason": "discovery logic is proven — the wall blocked the window",
            },
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=128)
        assert cc["classes_present"] == ["wall"]
        assert cc["has_fixable_issues"] is False
        assert cc["concrete_scraper_diagnosis"] is False

    def test_access_wall_stop_reason_anchors_wall(self):
        """wall_proven's third disjunct: the probe's own stop_reason in
        _ACCESS_WALL_STOP_REASONS anchors the wall without checkpoint or
        corpus evidence."""
        rep = _report(
            issues=[_issue("Phase 1 discovery returned 0 URLs (rate limit)")],
            discovery_coverage={"ran_phase1": True, "stop_reason": "navigate_throttled", "found": 0},
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert cc["classes_present"] == ["wall"]
        assert cc["all_tiers_evidence"] is False

    def test_all_tiers_evidence_hoisted_key(self):
        """Master BUILDER NOTES item 10: the return-dict key carries the
        hoisted three-disjunct computation (stop_reason OR corpus regexes),
        not the deleted strategy-clause reduction."""
        rep_full = _report(
            issues=[_issue("Phase 1 discovery returned 0 URLs (403 forbidden)")],
            crash_error="Cloudflare 403 on all tiers",
        )
        cc_full = rat.derive_complaint_classes(rep_full, checkpoint_urls=-1)
        assert cc_full["all_tiers_evidence"] is True
        rep_none = _report(issues=[_issue("price selector returned None")])
        cc_none = rat.derive_complaint_classes(rep_none, checkpoint_urls=-1)
        assert cc_none["all_tiers_evidence"] is False


# ═════════════════════════════════════════════════════════════════════════
# §1d/§1c — the fixability bar + R3 GAP 1 red matrix
# ═════════════════════════════════════════════════════════════════════════


class TestConcreteFixBarAndRemField:
    def test_concrete_fix_bar_narrow(self):
        """1.8 — target=scraper + reason-only → NOT concrete; +field/fix →
        concrete; issues[0]-only → NOT concrete (the §1d trap, asserted
        explicitly)."""
        assert rat._concrete_scraper_fix(
            _report(remediation={"target": "scraper", "reason": "fix discovery"})
        ) is False
        assert rat._concrete_scraper_fix(
            _report(remediation={"target": "scraper", "field": "discovery"})
        ) is True
        assert rat._concrete_scraper_fix(
            _report(remediation={"target": "scraper", "fix": "remove the mode gate"})
        ) is True
        assert rat._concrete_scraper_fix(
            _report(remediation={"target": "scraper", "fields": ["price"]})
        ) is True
        assert rat._concrete_scraper_fix(
            _report(
                issues=[_issue("parser never selects the JSON-LD block")],
                remediation={"target": "scraper"},
            )
        ) is False

    def test_concrete_fix_wall_proven_guard_comes_first(self):
        """Master §1c item 4's explicit assertion: _concrete_scraper_fix
        returns False ONLY via the wall_proven guard — remediation.fields
        alone would make the narrow bar True. The wall lane must never
        re-arm the writer through the concrete bar."""
        rep = _report(
            remediation={"target": "scraper", "fields": ["description", "category"]}
        )
        assert rat._concrete_scraper_fix(rep) is True
        assert rat._concrete_scraper_fix(rep, wall_proven=True) is False

    def test_rem_field_of_red_matrix(self):
        """Master R3 GAP 1 trio: the helper must NEVER fire on an empty
        field — the round-2 tail's ``"" in [""]`` always-True form would
        silently disarm the wall lane AND the conversion gate on reason-only
        shapes (and break ontology test 1.4)."""
        # fieldless issue + reason-only remediation → FALSY
        i_fieldless = _issue("Phase 1 discovery returned 0 URLs")
        rep_reason_only = _report(
            remediation={"target": "scraper", "reason": "discovery logic is proven"}
        )
        assert not rat._rem_field_of(i_fieldless, rep_reason_only)
        # fieldless issue + fields-only remediation → FALSY (the bug: "" in fields)
        rep_fields = _report(
            remediation={"target": "scraper", "fields": ["description", "category"]}
        )
        assert not rat._rem_field_of(i_fieldless, rep_fields)
        # fielded issue vs remediation fields → TRUTHY
        i_fielded = _issue("description empty on every row", field="description")
        assert rat._rem_field_of(i_fielded, rep_fields)
        # fielded issue NOT named by remediation → FALSY
        assert not rat._rem_field_of(
            _issue("price missing", field="price"), rep_fields
        )
        # remediation.field (singular channel) counts too
        assert rat._rem_field_of(
            _issue("price missing", field="price"),
            _report(remediation={"target": "mapping", "field": "price"}),
        )

    def test_wall_proven_field_gap_complaint_is_wall(self):
        """Master §1c step 4b: a field-gap complaint (issue carries a field
        identity) on a PROVEN zero-yield run is downstream of the wall, not
        an independent mapping/code complaint (2665 c3)."""
        rep = _report(
            issues=[
                _issue("description empty on every row", field="description"),
                _issue("category empty on every row", field="category"),
            ],
            crash_error="Cloudflare 403 on all tiers",
            remediation={
                "target": "scraper",
                "fields": ["description", "category"],
                "reason": "discovery logic is proven",
            },
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=128)
        assert cc["classes_present"] == ["wall"]
        assert cc["has_fixable_issues"] is False

    def test_mapping_field_on_unproven_run_stays_mapping(self):
        """The inverse of 4b: WITHOUT wall evidence the named-field complaint
        keeps the mapping class (remap lane preserved)."""
        rep = _report(
            issues=[_issue("description empty on every row", field="description")],
            remediation={"target": "mapping", "fields": ["description"]},
        )
        cc = rat.derive_complaint_classes(rep, checkpoint_urls=-1)
        assert cc["classes_present"] == ["mapping"]
        assert cc["has_fixable_issues"] is True


# ═════════════════════════════════════════════════════════════════════════
# §8 1.10/1.11 + purity + the verdict read
# ═════════════════════════════════════════════════════════════════════════


WALL_FIXTURE = {
    "overall_assessment": "NEEDS_FIXES",
    "confidence_score": 0.35,
    "issues": [_issue("Phase 1 discovery returned 0 URLs (Cloudflare 403 on all tiers)")],
    "crash_error": "Cloudflare 403 on all tiers",
    "discovery_coverage": {"ran_phase1": True, "stop_reason": "all_tiers_blocked", "found": 0},
    "remediation": {"target": "scraper", "reason": "discovery logic is proven"},
}


class TestKillSwitchAndPurity:
    def test_kill_switch_off_skips_stamp(self, tmp_path, monkeypatch):
        """1.10 — SCRAPER_COMPLAINT_ROUTING=off → stamp returns the report
        unchanged, no key written, workspace file byte-identical."""
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        ws = tmp_path / "workspace" / "example-com"
        ws.mkdir(parents=True)
        report_bytes = json.dumps(WALL_FIXTURE)
        (ws / "test_report.json").write_text(report_bytes)
        report = json.loads(report_bytes)
        out = rat.stamp_complaint_classes(
            report, workspace_dir=str(ws), checkpoint_urls=128
        )
        assert "complaint_classes" not in out
        assert (ws / "test_report.json").read_text() == report_bytes

    def test_kill_switch_off_case_insensitive_and_default_on(self, monkeypatch):
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "  OFF ")
        assert rat.complaint_routing_enabled() is False
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        assert rat.complaint_routing_enabled() is False
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "on")
        assert rat.complaint_routing_enabled() is True
        monkeypatch.delenv("SCRAPER_COMPLAINT_ROUTING", raising=False)
        assert rat.complaint_routing_enabled() is True, "unset = default ON"

    def test_purity_source_scan(self):
        """1.11 — derive_complaint_classes performs zero I/O and zero LLM
        work (source-scan pin) and is deterministic (two calls identical)."""
        src = inspect.getsource(rat.derive_complaint_classes)
        for banned in ("open(", "httpx", "requests", "time.sleep", "subprocess", "probe"):
            assert banned not in src, f"derive must not {banned!r}"
        a = rat.derive_complaint_classes(dict(WALL_FIXTURE), checkpoint_urls=128)
        b = rat.derive_complaint_classes(dict(WALL_FIXTURE), checkpoint_urls=128)
        assert a == b

    def test_complaint_verdict_gates(self, monkeypatch):
        """_complaint_verdict: None when not dict / switch off / version!=1."""
        monkeypatch.delenv("SCRAPER_COMPLAINT_ROUTING", raising=False)
        assert rat._complaint_verdict(None) is None
        assert rat._complaint_verdict("nope") is None
        stamped = dict(WALL_FIXTURE)
        stamped["complaint_classes"] = {"version": 1, "primary_class": "wall"}
        assert rat._complaint_verdict(stamped) == stamped["complaint_classes"]
        stamped["complaint_classes"]["version"] = 2
        assert rat._complaint_verdict(stamped) is None
        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        stamped["complaint_classes"]["version"] = 1
        assert rat._complaint_verdict(stamped) is None, (
            "switch off → verdict None even for a STAMPED report (master "
            "OFF-state contract: gate on the helper, not stamp presence)"
        )

    def test_env_constant_name(self):
        assert rat.COMPLAINT_ROUTING_ENV == "SCRAPER_COMPLAINT_ROUTING"


# ═════════════════════════════════════════════════════════════════════════
# §2d — the stamp seam (workspace write-back)
# ═════════════════════════════════════════════════════════════════════════


class TestStampSeamWriteBack:
    def test_stamp_writes_only_complaint_classes_key(self, tmp_path):
        """Seam (base §2d): the workspace file gains complaint_classes and
        every other key stays byte-identical (content-compare before/after);
        per-issue stamps ride the IN-MEMORY report only."""
        ws = tmp_path / "workspace" / "example-com"
        ws.mkdir(parents=True)
        before_bytes = json.dumps(WALL_FIXTURE)
        (ws / "test_report.json").write_text(before_bytes)
        before = json.loads(before_bytes)

        report = json.loads(before_bytes)
        out = rat.stamp_complaint_classes(
            report, workspace_dir=str(ws), checkpoint_urls=128
        )
        assert out["complaint_classes"]["primary_class"] == "wall"
        assert out["issues"][0]["complaint_class"] == "wall"

        after = json.loads((ws / "test_report.json").read_text())
        assert set(after.keys()) == set(before.keys()) | {"complaint_classes"}
        for k in before:
            assert after[k] == before[k], f"key {k} mutated on disk"
        assert after["complaint_classes"]["version"] == 1

    def test_stamp_tolerates_missing_workspace_file(self, tmp_path):
        ws = tmp_path / "workspace" / "ghost-com"
        ws.mkdir(parents=True)
        report = dict(WALL_FIXTURE)
        out = rat.stamp_complaint_classes(
            report, workspace_dir=str(ws), checkpoint_urls=-1
        )
        assert out["complaint_classes"]["primary_class"] == "wall"
        assert not (ws / "test_report.json").exists(), "no file → no write"

    def test_stamp_calls_derive_exactly_once(self, tmp_path, monkeypatch):
        """§7 assertion 4: the stamp wrapper's added I/O per tester cycle is
        one file read + one file write — asserted by counting derive calls
        (exactly 1 per report)."""
        calls = {"n": 0}
        real = rat.derive_complaint_classes

        def counting(report, **kw):
            calls["n"] += 1
            return real(report, **kw)

        monkeypatch.setattr(rat, "derive_complaint_classes", counting)
        ws = tmp_path / "workspace" / "example-com"
        ws.mkdir(parents=True)
        (ws / "test_report.json").write_text(json.dumps(WALL_FIXTURE))
        rat.stamp_complaint_classes(
            dict(WALL_FIXTURE), workspace_dir=str(ws), checkpoint_urls=128
        )
        assert calls["n"] == 1

    def test_graph_seam_sits_between_kyg_and_report_update(self):
        """[ADV-1 note 8 + base §2d] The graph seam stamps AFTER the kyg
        block and BEFORE ``update["test_report"] = report`` (which precedes
        ``_preserve_test_report``), and is gated on the kill-switch helper —
        checkpoint evidence is CURRENT-JOB (H3 does not protect across runs;
        run_execution deletes it), and within-job banked>0 proves against the
        CURRENT draft only up to the 2-retest bound."""
        gpath = os.path.join(ROOT, "webapp", "agents", "graph.py")
        with open(gpath, encoding="utf-8") as fh:
            src = fh.read()
        i_def = src.index("def _invoke_code_tester")
        i_end = src.find("\ndef ", i_def + 10)
        block = src[i_def:i_end]
        i_kyg = block.index("known_yield_gap_issue")
        i_update = block.index('update["test_report"] = report')
        i_stamp = block.index("stamp_complaint_classes(")
        assert i_kyg < i_stamp < i_update, (
            "the complaint stamp must sit after the kyg stamp and before the "
            "report update (which precedes _preserve_test_report) so the "
            "archived copy carries the class"
        )
        i_gate = block.rindex("complaint_routing_enabled()", 0, i_stamp)
        assert i_gate > i_kyg, "the stamp seam must be gated on complaint_routing_enabled()"
        assert "_read_discovery_checkpoint" in block[i_stamp:i_update], (
            "checkpoint_urls must come from _checkpoint_url_count("
            "_read_discovery_checkpoint(ws))"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
