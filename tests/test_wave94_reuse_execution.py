"""[wave-94] Same-site listing-reuse lane — execution mechanics (plan_impl_reuse
§3 tests 7/19/21; §1.4 setup_workspace, §1.5 run_execution chains, §1.6 graph
gates, §1.9 tester message).

The reuse lane's load-bearing guarantee: the STALE listing (the navigator
promotion, the old seed) must never leak into a baseline run — the chains
suppress the promotion, the seed is not re-written, the archived nav walk is
not restored, and the B0 identity gate catches a redirect-to-the-wrong-page.

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest /app/tests/test_wave94_reuse_execution.py -q'
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fm_is_project_root(tmp_path, monkeypatch):
    """[R31 fixture] The wave-94 evidence/decision accessors read the archive
    via src.artifacts (the File Master) — the channel setup_workspace's
    _restore_from_archive hydrates exclusively. In tests FM storage IS the
    tmp PROJECT_ROOT tree: file-planting helpers keep working and no test
    ever touches the real File Master. Only `exists`/`read`/`write` are
    stubbed — read_text/read_json/write_text/write_json resolve the module
    globals at call time, so they route through these; tests that capture FM
    writes (fm_captures) override `write` after this fixture cleanly."""
    import src.artifacts as artifacts

    base = tmp_path

    def _p(key):
        return base / str(key)

    monkeypatch.setattr(artifacts, "exists", lambda key: _p(key).is_file())
    monkeypatch.setattr(
        artifacts, "read", lambda key, timeout=None: _p(key).read_bytes()
    )
    monkeypatch.setattr(
        artifacts, "write", lambda key, data: _p(key).write_bytes(data) or 0
    )


SITE_URL = "https://reuse-exec.example"
URL_OLD = "https://reuse-exec.example/collections/old-listing"
URL_NEW = "https://reuse-exec.example/collections/new-listing"
SLUG = "reuse-exec-example"

STAMP = {
    "stage": "baseline",
    "source_job_id": 17,
    "prior_listing": URL_OLD,
    "new_listing": URL_NEW,
    "evidence": {
        "evidence_tier_graph": "archive_report_pass",
        "source_discovered": 100,
        "source_discovered_rung": "prior.product_count",
    },
    "baseline_attempts": 0,
}


def _state(**extra):
    base = {
        "job_id": 4412,
        "url": URL_NEW,
        "site_slug": SLUG,
        "input_mode": "list_page",
        "search_criteria": URL_NEW,
        "target_fields": ["title", "price"],
        "page_type": "product",
        "reuse_listing": dict(STAMP),
    }
    base.update(extra)
    return base


def _no_reuse_state(**extra):
    st = _state(**extra)
    st.pop("reuse_listing", None)
    return st


# ─────────────── Test 7: chains + verdict arming on the reuse lane ──────────


class TestReuseChains:
    def test_primary_chain_suppresses_promotion(self):
        from agents.nodes.run_execution import listing_primary_chain

        st = _state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        chain = listing_primary_chain(st)
        assert chain == [(URL_NEW, "criteria")], (
            "the baseline chain must carry ONLY the new listing — the stale "
            "navigator promotion must never leak (source notes contain no "
            "'promotion')"
        )

    def test_fallback_chain_yields_no_alt(self):
        from agents.nodes.run_execution import (
            listing_fallback_chain,
            resolve_listing_candidate,
        )

        st = _state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        assert listing_fallback_chain(st) == [URL_NEW], (
            "the fallback chain must not offer the stale promotion either"
        )
        primary, alt, note = resolve_listing_candidate(st)
        assert primary == URL_NEW
        assert alt == "", (
            "alt must be '' on the reuse lane — _probe_retry_warranted needs "
            "a DISTINCT alt, so no retry can re-inject the old listing"
        )

    def test_probe_retry_not_warranted_on_reuse(self):
        from agents.nodes.run_execution import resolve_listing_candidate
        from agents.graph import _probe_retry_warranted

        st = _state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        probe_yield = {
            "discovered_urls": 0,
            "stop_reason": "empty_first_page",
            "coverage": {},
        }
        assert _probe_retry_warranted(st, probe_yield) is False

    def test_arming_gate_returns_none_on_reuse(self):
        """[§1.6.1] No execution demotion on the reuse lane: the listing IS
        the user's explicit ask — there is no demotion target."""
        from agents.graph import _arm_listing_probe_verdict

        st = _state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        probe_yield = {
            "discovered_urls": 0,
            "stop_reason": "empty_first_page",
            "coverage": {},
            "listing_candidate": URL_NEW,
            "listing_attempts": [
                {"candidate": URL_NEW, "dead": True},
                {"candidate": URL_OLD, "dead": False},
            ],
        }
        assert _arm_listing_probe_verdict(st, probe_yield, crashed=False) is None

    def test_non_reuse_keeps_promotion_entry(self):
        """Byte-compat control: without the stamp the job-310/61 order stands."""
        from agents.nodes.run_execution import listing_primary_chain

        st = _no_reuse_state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        chain = listing_primary_chain(st)
        assert (URL_OLD, "promotion") in chain
        assert chain[0] == (URL_NEW, "criteria")

    def test_arm_gate_non_reuse_arms_verdict(self):
        """Byte-compat control: without the stamp the wave-61 verdict arms."""
        from agents.graph import _arm_listing_probe_verdict

        st = _no_reuse_state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        probe_yield = {
            "discovered_urls": 0,
            "stop_reason": "empty_first_page",
            "coverage": {},
            "listing_candidate": URL_NEW,
            "listing_attempts": [
                {"candidate": URL_NEW, "dead": True},
                {"candidate": URL_OLD, "dead": False},
            ],
        }
        verdict = _arm_listing_probe_verdict(st, probe_yield, crashed=False)
        assert isinstance(verdict, dict) and verdict.get("verdict") == "zero_yield"

    def test_checkpoint_env_staged_zero_on_reuse(self, tmp_path, monkeypatch):
        """[§1.5.4 verified-no-change pin] The checkpoint file cannot exist on
        the reuse path (setup's wipe), so the explicit "0" is staged."""
        from agents.nodes.run_execution import _checkpoint_reuse_env

        monkeypatch.setenv("SCRAPER_CHECKPOINT_REUSE", "1")
        res = _checkpoint_reuse_env(_state(), str(tmp_path / "workspace" / SLUG))
        assert res == {"SCRAPER_CHECKPOINT_REUSE": "0"}


# ─────────────── Test 21: seed hygiene + salvage honesty ────────────────────


class TestSeedHygiene:
    def test_seed_urls_for_workspace_empty_on_baseline(self):
        from agents.nodes.setup_workspace import _seed_urls_for_workspace

        res = _seed_urls_for_workspace(_state(), [SITE_URL + "/p/1"])
        assert res == [], (
            "a baseline run must NOT seed input_urls.json from the Site's "
            "stored URL list (the stale discovery of the PRIOR job)"
        )

    def test_setup_workspace_writes_no_seed_on_reuse(self, tmp_path):
        from django.test.utils import override_settings

        from agents.nodes.setup_workspace import setup_workspace

        st = _state(input_urls=[SITE_URL + "/p/1", SITE_URL + "/p/2"])
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            setup_workspace(st)
        assert not (tmp_path / "workspace" / SLUG / "input_urls.json").exists(), (
            "input_urls.json must stay ABSENT on the reuse lane (W26-2's "
            "preserve branch no-ops; the D3 materializer stages the NEW "
            "listing when a run forces it)"
        )

    def test_setup_workspace_writes_seed_without_stamp(self, tmp_path):
        from django.test.utils import override_settings

        from agents.nodes.setup_workspace import setup_workspace

        st = _no_reuse_state(input_urls=[SITE_URL + "/p/1"])
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            setup_workspace(st)
        on_disk = json.loads(
            (tmp_path / "workspace" / SLUG / "input_urls.json").read_text()
        )
        assert on_disk["urls"] == [SITE_URL + "/p/1"]

    def test_navigation_analysis_not_restored_on_reuse(
        self, tmp_path, monkeypatch
    ):
        """[B1 belt / R11 fix 3] The in-gate exception: product_analysis.json
        still restores (the field map is listing-independent) but the stale
        navigator-verified uniform must NOT."""
        import src.artifacts as artifacts
        from django.test.utils import override_settings

        from agents.nodes.setup_workspace import setup_workspace

        monkeypatch.setattr(artifacts, "exists", lambda key: True)
        monkeypatch.setattr(
            artifacts,
            "read",
            lambda key, timeout=None: json.dumps({"stale": True}).encode(),
        )
        st = _state(skip_product_analysis=True)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            update = setup_workspace(st)
        ws = tmp_path / "workspace" / SLUG
        assert (ws / "product_analysis.json").exists()
        assert not (ws / "navigation_analysis.json").exists(), (
            "the stale listing must not wear a navigator-verified uniform"
        )
        assert update.get("skip_product_analysis") is not False

    def test_navigation_analysis_restored_without_stamp(
        self, tmp_path, monkeypatch
    ):
        import src.artifacts as artifacts
        from django.test.utils import override_settings

        from agents.nodes.setup_workspace import setup_workspace

        monkeypatch.setattr(artifacts, "exists", lambda key: True)
        monkeypatch.setattr(
            artifacts,
            "read",
            lambda key, timeout=None: json.dumps({"stale": True}).encode(),
        )
        st = _no_reuse_state(skip_product_analysis=True)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            update = setup_workspace(st)
        ws = tmp_path / "workspace" / SLUG
        assert (ws / "product_analysis.json").exists()
        assert (ws / "navigation_analysis.json").exists(), (
            "non-reuse selective reruns keep today's nav restore byte-identically"
        )
        assert update.get("skip_product_analysis") is not False

    def test_salvage_refused_restore_clears_stamp(self, tmp_path, monkeypatch, caplog):
        """[R19 #5 / B5] A lossy FM salvage must not be consumed under a skip
        it no longer earned — the restore refuses (S5), the skip flag flips
        False (today's S5 behavior) AND the reuse stamp is cleared (the lane
        is dead; the run degrades to today's honest partial rebuild)."""
        import src.artifacts as artifacts
        from django.test.utils import override_settings

        from agents.nodes.setup_workspace import setup_workspace

        monkeypatch.setattr(
            artifacts, "exists", lambda key: "analysis/test_report.json" in key
        )
        monkeypatch.setattr(
            artifacts,
            "read",
            lambda key, timeout=None: b'{"a": "value", "b": "trunc',
        )
        st = _state(skip_code_generation=True)
        with caplog.at_level(logging.INFO):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                update = setup_workspace(st)
        assert update.get("skip_code_generation") is False, (
            "today's S5 behavior: the skip flag flips False so the phase re-runs"
        )
        assert "reuse_listing" in update
        assert update["reuse_listing"] is None, (
            "a hybrid run must not wear an active reuse stamp"
        )
        assert any(
            "restore refused" in m and "LISTING-REUSE" in m for m in caplog.messages
        ), "the stamp-clear must be logged"

    def test_salvage_refused_without_stamp_keeps_today_shape(
        self, tmp_path, monkeypatch
    ):
        """Byte-compat control: a non-reuse salvage refusal writes only the
        flag flip — no reuse_listing key at all."""
        import src.artifacts as artifacts
        from django.test.utils import override_settings

        from agents.nodes.setup_workspace import setup_workspace

        monkeypatch.setattr(
            artifacts, "exists", lambda key: "analysis/test_report.json" in key
        )
        monkeypatch.setattr(
            artifacts,
            "read",
            lambda key, timeout=None: b'{"a": "value", "b": "trunc',
        )
        st = _no_reuse_state(skip_code_generation=True)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            update = setup_workspace(st)
        assert update.get("skip_code_generation") is False
        assert "reuse_listing" not in update


# ─────────────── Test 21 (M3/D7): tester message fast-check omission ────────


class TestTesterMessageOmission:
    def test_baseline_message_omits_fast_field_check(self):
        from agents.subagents import build_code_tester_message

        st = _state()
        msgs = build_code_tester_message(st)
        text = msgs[0].content
        fast_check = "run_scraper(args=['--sample','--input','input_urls.json'])"
        assert fast_check not in text, (
            "the reuse lane's Phase-2 must be discovery-driven ONLY — the "
            "optional seed fast-check sentence would re-inject the stale "
            "seed path (M3: drop exactly the 'Optionally add a fast field "
            "check afterwards' prescription)"
        )

    def test_non_reuse_message_keeps_fast_field_check(self):
        from agents.subagents import build_code_tester_message

        st = _no_reuse_state()
        msgs = build_code_tester_message(st)
        text = msgs[0].content
        fast_check = "run_scraper(args=['--sample','--input','input_urls.json'])"
        assert fast_check in text, (
            "non-reuse nav jobs keep the wave-26 prescribed fast-check sentence"
        )


# ─────────────── Test 21 half: D3 materializer stages the NEW listing ───────


class _FakeScrapeResult:
    def __init__(self):
        self.ok = True
        self.error = ""
        self.error_class = ""
        self.transient = False
        self.unavailable = False
        self.server_error_class = ""
        self.data = {"stdout": "ok", "stderr": "", "duration": 1}


class TestD3MaterializerOnReuse:
    def _run(self, monkeypatch, tmp_path):
        from agents.tools import context as ctx
        from agents.tools import shell_tools
        from scraper.models import ScrapeJob

        # The run_scraper heartbeat writes a SessionLog row (FK-guarded) —
        # use a REAL job row so the write lands cleanly.
        job = ScrapeJob.objects.create(url=URL_NEW, input_mode="list_page")
        state = _state(
            job_id=job.pk,
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
        )
        monkeypatch.setattr(ctx, "get_state", lambda: state)

        tools = {t.name: t for t in shell_tools.get_shell_tools()}
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        captured = {}

        def fake_post(url, payload, timeout=None, **kw):
            captured["payload"] = payload
            return _FakeScrapeResult()

        monkeypatch.setattr(shell_tools, "post_scrape_with_retry", fake_post)
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n")
        from agents.tools.context import set_tool_deadline
        import time as _time

        set_tool_deadline(_time.time() + 300)
        res = tools["run_scraper"].func(
            scraper_path=str(ws / "scraper_draft.py"),
            cli_args="--sample --input input_urls.json",
            timeout=100,
        )
        ctx.clear_tool_context()
        return ws, res

    def test_missing_seed_staged_from_new_listing(self, monkeypatch, tmp_path):
        ws, res = self._run(monkeypatch, tmp_path)
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == [URL_NEW], (
            "the D3 materializer must stage the NEW listing (the reuse "
            "chain's primary), never the stale promotion"
        )


# ─────────────── Test 19: B0 page-identity gate ─────────────────────────────


class TestListingPathRelated:
    """[R19 #6 / M1] The exact path-relatedness rule — pure unit pins."""

    CASES = [
        # (requested_path_or_url, final_url, expected_related, label)
        ("https://s.example/collections/new", "https://s.example/", False,
         "root final path is DEAD (redirect-to-homepage class)"),
        ("https://s.example/collections/new",
         "https://s.example/collections/new?x=1", True,
         "query differences ignored"),
        ("https://s.example/collections/new",
         "https://s.example/collections/other", False,
         "sibling path unrelated"),
        ("https://s.example/collections/new",
         "https://s.example/collections/new/rudd", True,
         "descendant related"),
        ("https://s.example/collections/new", "https://s.example/collections",
         True, "ancestor at depth >= 1 related"),
        ("https://s.example/collections/new",
         "https://other-host/collections/new", False, "host mismatch"),
        ("https://s.example/", "https://s.example/collections/x", True,
         "descendant of a root listing"),
    ]

    def test_pins(self):
        from agents.graph import _listing_path_related

        for requested, final, expected, label in self.CASES:
            assert _listing_path_related(requested, final) is expected, label

    def test_trailing_slash_variants_related(self):
        from agents.graph import _listing_path_related

        assert _listing_path_related(
            "https://s.example/collections/new/",
            "https://s.example/collections/new",
        ) is True


class TestListingIdentityVerdict:
    def _fake_response(self, status_code=200, final_url=None):
        class _Resp:
            pass

        r = _Resp()
        r.status_code = status_code
        r.url = final_url or "https://s.example/collections/new"
        return r

    def test_related_final_url_returns_verdict(self, monkeypatch):
        import httpx
        from agents.graph import _listing_identity_verdict

        seen = []

        def fake_get(url, **kw):
            seen.append((url, kw))
            return self._fake_response(
                200, URL_NEW + "?x=1"
            )

        monkeypatch.setattr(httpx, "get", fake_get)
        v = _listing_identity_verdict(_state(), URL_NEW)
        assert v is not None
        assert v["related"] is True
        assert v["status_code"] == 200
        assert v["requested"] == URL_NEW
        assert "follow_redirects" in seen[0][1], (
            "the fetch must follow redirects — resp.url is the FINAL url"
        )
        assert len(seen) == 1, "exactly ONE direct fetch"

    def test_unrelated_final_url_flags_not_related(self, monkeypatch):
        import httpx
        from agents.graph import _listing_identity_verdict

        monkeypatch.setattr(
            httpx,
            "get",
            lambda url, **kw: self._fake_response(200, "https://s.example/"),
        )
        v = _listing_identity_verdict(_state(), URL_NEW)
        assert v is not None
        assert v["related"] is False

    def test_exception_is_inconclusive_never_dead(self, monkeypatch):
        import httpx
        from agents.graph import _listing_identity_verdict

        def boom(url, **kw):
            raise RuntimeError("edge block")

        monkeypatch.setattr(httpx, "get", boom)
        assert _listing_identity_verdict(_state(), URL_NEW) is None

    def test_non_2xx_is_inconclusive_never_dead(self, monkeypatch):
        import httpx
        from agents.graph import _listing_identity_verdict

        monkeypatch.setattr(
            httpx, "get", lambda url, **kw: self._fake_response(403)
        )
        assert _listing_identity_verdict(_state(), URL_NEW) is None

    def test_non_reuse_state_never_fetches(self, monkeypatch):
        import httpx
        from agents.graph import _listing_identity_verdict

        calls = []

        def fake_get(url, **kw):
            calls.append(url)
            return self._fake_response()

        monkeypatch.setattr(httpx, "get", fake_get)
        assert _listing_identity_verdict(_no_reuse_state(), URL_NEW) is None
        assert calls == [], "the identity fetch is reuse-stage-gated"

    def test_timeout_constant_documented_value(self):
        from agents import graph as g

        assert g._REUSE_IDENTITY_FETCH_TIMEOUT_S == 20


class TestIdentityGateSynthesis:
    """[M4 wiring] The mismatch synthesizes the deterministic FAIL shape —
    honest about discovery (discovered_urls kept, phase1_discovery True)."""

    def _report(self):
        return {
            "overall_assessment": "PASS",
            "confidence_score": 0.97,
            "ready_for_execution": True,
            "discovery_coverage": {
                "stop_reason": "complete",
                "ran_phase1": True,
                "discovered_urls": 42,
                "probe_scope": "discover_only",
            },
            "phases_tested": {"phase1_discovery": True},
        }

    def test_mismatch_synthesizes_fail(self, tmp_path):
        from django.test.utils import override_settings

        from agents.graph import _apply_listing_identity_gate

        report = self._report()
        verdict = {
            "requested": URL_NEW,
            "final_url": "https://s.example/",
            "status_code": 200,
            "related": False,
        }
        st = _state(job_id=0)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            out = _apply_listing_identity_gate(st, report, verdict)
        assert out["overall_assessment"] == "FAIL"
        assert out["confidence_score"] == 0.0
        assert out["ready_for_execution"] is False
        assert out["discovery_coverage"]["stop_reason"] == "identity_mismatch"
        # evidence NOT destroyed:
        assert out["discovery_coverage"]["discovered_urls"] == 42
        assert out["phases_tested"]["phase1_discovery"] is True
        assert out["identity_gate"]["related"] is False
        assert out["identity_gate"]["final_url"] == "https://s.example/"
        assert any(
            i.get("severity") == "high" for i in out.get("issues", [])
        ), "a high-severity issue is inserted so every downstream veto sees it"

    def test_related_verdict_leaves_report_untouched(self, tmp_path):
        from django.test.utils import override_settings

        from agents.graph import _apply_listing_identity_gate

        report = self._report()
        verdict = {
            "requested": URL_NEW,
            "final_url": URL_NEW,
            "status_code": 200,
            "related": True,
        }
        st = _state(job_id=0)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            out = _apply_listing_identity_gate(st, report, verdict)
        assert out["overall_assessment"] == "PASS"
        assert "identity_gate" not in out or out["identity_gate"]["related"] is True

    def test_wiring_lives_in_the_positive_probe_arm(self):
        """[D9b source-pin] The identity fetch fires EXACTLY ONCE per tester
        node and STRICTLY inside the positive-probe branch, AFTER the
        coverage merge — an inconclusive probe never triggers it."""
        import agents.graph as g

        src = inspect.getsource(g._invoke_code_tester)
        assert src.count("_listing_identity_verdict(") == 1, (
            "exactly one identity-fetch call site in the tester node"
        )
        # The call must sit inside the positive-probe arm: split the function
        # at the arm's elif and require the call to come AFTER it.
        arm_marker = "isinstance(\n            probe_yield.get(\"discovered_urls\"), int\n        )"
        assert arm_marker in src, "positive-probe arm marker not found"
        assert src.index(arm_marker) < src.index("_listing_identity_verdict("), (
            "the identity fetch must live in the POSITIVE-probe branch (after "
            "the dead-yield arms) — an inconclusive probe never fetches"
        )
        # ...and after the coverage merge within that arm.
        merge_marker = 'report["discovery_coverage"] = _pcov'
        assert merge_marker in src
        assert src.index(merge_marker) < src.index("_listing_identity_verdict("), (
            "the fetch must sit AFTER the coverage merge (D9b)"
        )




class TestReuseOutcomeLifecycle:
    """[R42 micro-fix] The decision artifact outcome lifecycle: a baseline-stage
    job that REACHES run_execution with a JUDGED PASS report merges
    outcome=baseline_passed; the wall-clock×2 → human-approval re-entry shape
    (no judged report in state) writes NOTHING — the honest arm-time
    outcome=baseline_started stands."""

    def test_judged_pass_merges_baseline_passed(self, tmp_path):
        from agents.nodes.run_execution import _merge_reuse_outcome_if_judged
        from django.test.utils import override_settings

        st = {
            "job_id": 4450,
            "site_slug": "reuse-exec-example",
            "reuse_listing": {"stage": "baseline", "source_job_id": 17},
            "test_report": {"overall_assessment": "PASS", "confidence_score": 0.9},
        }
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            _merge_reuse_outcome_if_judged(st)
        mirror = (
            tmp_path / "workspace" / "reuse-exec-example" / "reuse_decision.json"
        )
        assert mirror.is_file(), "the outcome merge must reach the artifact"
        decision = json.loads(mirror.read_text())
        assert decision["outcome"] == "baseline_passed"

    def test_unjudged_wallclock_shape_writes_nothing(self, tmp_path):
        from agents.nodes.run_execution import _merge_reuse_outcome_if_judged
        from django.test.utils import override_settings

        st = {
            "job_id": 4451,
            "site_slug": "reuse-exec-example",
            "reuse_listing": {"stage": "baseline", "source_job_id": 17},
            # NO test_report: the wall-clock×2 → human re-entry shape —
            # the draft was never judged; outcome must stay baseline_started.
        }
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            _merge_reuse_outcome_if_judged(st)
        mirror = (
            tmp_path / "workspace" / "reuse-exec-example" / "reuse_decision.json"
        )
        assert not mirror.exists(), "no judged PASS → no outcome write"

    def test_non_baseline_stage_inert(self, tmp_path):
        from agents.nodes.run_execution import _merge_reuse_outcome_if_judged
        from django.test.utils import override_settings

        st = {
            "job_id": 4452,
            "site_slug": "reuse-exec-example",
            "reuse_listing": {"stage": "fell_back"},
            "test_report": {"overall_assessment": "PASS"},
        }
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            _merge_reuse_outcome_if_judged(st)
        assert not (
            tmp_path / "workspace" / "reuse-exec-example" / "reuse_decision.json"
        ).exists()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
