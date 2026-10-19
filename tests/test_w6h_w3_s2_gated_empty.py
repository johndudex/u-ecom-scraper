"""[w6h W3 S2] Evidence guard — an env-gated empty must not read as
strategy-failure when a validated sample says otherwise.

The 695 pc=0 maker: T2's tester runs were force-overridden by the harness
env gate onto a known-404 listing URL, returned 0 samples, and
``classify_test_failure`` read that as "http_requests returned no items" —
the cascade strategy-switched http_requests→http_navigation, the node
rotated away the finisher-validated draft, and two 2700s writer windows
burned hunting the 105KB replacement scaffold. Yet the salvage's OWN sample
run had just extracted 5 real products from the corrected URL (on disk:
output_2026-10-19_092336, 5 rows, src_url = the corrected listing).

Design (Guardian row 29, R1-R5):
- R1  ``draft_sample_validated_count`` DECLARED in ScrapeState (undeclared
  keys are stripped by langgraph — the wave-59 C4 precedent).
- R2  one-shot: the stamp is consumed by the very retest it arms, so a
  stale stamp can mis-route at most that one cycle, never deflect an
  honest cascade indefinitely.
- R3  the retest's listing override is sourced from the validated sample
  output's distinct same-domain src_url via the same ``_find_newest_output``
  read — NOT from ``_distinct_same_domain_listing`` (695's persisted
  navigation_analysis.json promotion is a STALE slab-chair PDP; using it
  would re-arm the stale URL).
- R4  arming/consumption live in a state-MUTATING seam
  (``_invoke_code_tester``'s update); the router returns plain strings and
  cannot write state. ``classify_test_failure`` only READS state.
- R5  the stamp producer covers ALL THREE salvage merge points: converge
  finisher, escalation, AND the strike-2 draft-finisher (695's own salvage
  was strike-2).

Plan: scratch/w6h_w3_plan.md §4 as revised by Guardian row 29.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

rat = importlib.import_module("webapp.agents.nodes.route_after_testing")  # noqa: E402
graph = importlib.import_module("webapp.agents.graph")  # noqa: E402
shell = importlib.import_module("webapp.agents.tools.shell_tools")  # noqa: E402
state_mod = importlib.import_module("webapp.agents.state")  # noqa: E402


# ─── Fixtures: the 695 shape ─────────────────────────────────────────────────

JOB_URL = "https://royaldesign.com/us/kitchen/kitchen-utensils/knives"
CORRECTED_URL = "https://royaldesign.com/us/kitchen/knives--knife-accessories"
STALE_PROMOTION = "https://royaldesign.com/us/dining/chairs/slab-chair-oak"


def _empty_http_report():
    """T2's verdict shape: clean run, zero samples, no crash."""
    return {
        "overall_assessment": "FAIL",
        "results": {"successful_extractions": 0},
    }


def _blocked_http_report():
    r = _empty_http_report()
    r["crash_error"] = "HTTP 403 Forbidden — request blocked by site"
    return r


def _salvage_output(root, slug, src_url=CORRECTED_URL, n=5):
    """Write a 695-shaped salvage sample output under workspace/{slug}/."""
    d = Path(root) / "workspace" / slug
    d.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "title": f"Norden Chef's Knife {i}",
            "price": 70.0,
            "currency": "USD",
            "availability": "in_stock",
            "url": f"https://royaldesign.com/us/norden-chefs-knife?p={i}",
            "src_url": src_url,
        }
        for i in range(1, n + 1)
    ]
    p = d / "output_2026-10-19_092336_377840_109522.json"
    p.write_text(
        json.dumps(
            {
                "site": {"name": slug, "scraping_method": "http_requests"},
                "products": rows,
            }
        ),
        encoding="utf-8",
    )
    return str(p)


# ─── R1: the channel must be DECLARED ────────────────────────────────────────


class TestR1Declaration:
    def test_s2_channels_declared_in_state(self):
        """R1: undeclared keys are silently stripped by langgraph (wave-59
        C4: the strike ledger was behavior-dead ~34 waves for exactly this).
        All three S2 channels must be in ScrapeState annotations."""
        for key in (
            "draft_sample_validated_count",
            "draft_sample_fallback_url",
            "tester_listing_fallback",
        ):
            assert key in state_mod.ScrapeState.__annotations__, (
                f"ScrapeState lacks {key} — the S2 channel would be "
                "silently stripped and the guard dead on arrival"
            )


# ─── Guard: classify_test_failure zero-item branch ───────────────────────────


class TestS2Guard:
    def test_gated_empty_with_validated_sample_is_retest(self):
        """S2-1: zero items + http-like + no traceback + stamp=5 → retest,
        not strategy. The reason names the evidence."""
        action, reason = rat.classify_test_failure(
            _empty_http_report(), "http_requests",
            {"draft_sample_validated_count": 5},
        )
        assert action == "retest"
        assert "validated sample" in reason
        assert "5 rows" in reason
        assert "no strategy switch" in reason

    def test_gated_empty_without_stamp_still_strategy(self):
        """S2-2: parity guard — no stamp, no guard. The waves-51/57 cascade
        population (sites without contradicting sample evidence) must be
        byte-identical."""
        action, reason = rat.classify_test_failure(
            _empty_http_report(), "http_requests", {}
        )
        assert action == "strategy"
        assert "returned no items" in reason
        action2, _ = rat.classify_test_failure(
            _empty_http_report(), "http_requests",
            {"draft_sample_validated_count": 0},
        )
        assert action2 == "strategy"

    def test_blocked_verdict_outranks_sample_stamp(self):
        """S2-3: an explicit block is site truth — the stamp must not
        downgrade a blocked empty into a retest."""
        action, reason = rat.classify_test_failure(
            _blocked_http_report(), "http_requests",
            {"draft_sample_validated_count": 5},
        )
        assert action == "strategy"
        assert "blocked" in reason

    def test_two_arg_caller_unaffected(self):
        """S2-4: graph._decide_strategy calls with state=None (two-arg) —
        the guard is inert there by design."""
        action, reason = rat.classify_test_failure(
            _empty_http_report(), "http_requests"
        )
        assert action == "strategy"
        assert "returned no items" in reason

    def test_non_http_like_strategy_not_guarded(self):
        """Scope pin: the guard lives only in the http-like zero-item
        branch; a playwright empty keeps today's verdict."""
        action, _ = rat.classify_test_failure(
            _empty_http_report(), "playwright",
            {"draft_sample_validated_count": 5},
        )
        assert action == "strategy"

    def test_mapping_shape_with_stamp_unchanged(self):
        """S2-9 (parity): items > 0 with a field gap → mapping verdict
        unchanged by the stamp (the guard only lives on the zero-item
        branch; the wave-32 remap ladder is untouched)."""
        report = {
            "overall_assessment": "FAIL",
            "results": {"successful_extractions": 20},
            "remediation": {"target": "mapping", "fields": ["price"]},
        }
        action, reason = rat.classify_test_failure(
            report, "http_requests",
            {"draft_sample_validated_count": 5},
        )
        assert action == "mapping"
        assert "price" in reason


# ─── R3: the stamp producer reads the sample output itself ──────────────────


class TestS2StampProducer:
    def test_evidence_from_695_shaped_output(self, tmp_path):
        """S2-7: the salvage sample (5 rows, one same-domain src_url) yields
        count=5 and the corrected URL — exactly the R3 sourcing contract."""
        _salvage_output(tmp_path, "royaldesign-com")
        count, fb = graph._validated_sample_evidence(
            str(tmp_path), "royaldesign-com", JOB_URL
        )
        assert count == 5
        assert fb == CORRECTED_URL

    def test_zero_item_output_stamps_zero(self, tmp_path):
        """S2-8: a 0-row salvage run produces NO evidence — count 0, no
        fallback (cannot false-arm on an empty salvage)."""
        d = tmp_path / "workspace" / "empty-com"
        d.mkdir(parents=True)
        (d / "output_x.json").write_text(
            json.dumps({"site": {"name": "empty-com"}, "products": []}),
            encoding="utf-8",
        )
        count, fb = graph._validated_sample_evidence(
            str(tmp_path), "empty-com", "https://empty.com/listing"
        )
        assert count == 0
        assert fb == ""

    def test_no_output_no_evidence(self, tmp_path):
        """No output file at all → no stamp, no fallback (a salvage merge
        without a sample run cannot arm the guard)."""
        count, fb = graph._validated_sample_evidence(
            str(tmp_path), "ghost-com", "https://ghost.com/"
        )
        assert count == 0
        assert fb == ""

    def test_cross_domain_src_url_filtered(self, tmp_path):
        """F17 parity: a cross-domain src_url must not become the fallback."""
        _salvage_output(
            tmp_path, "royaldesign-com", src_url="https://other-shop.com/listing"
        )
        count, fb = graph._validated_sample_evidence(
            str(tmp_path), "royaldesign-com", JOB_URL
        )
        assert count == 5
        assert fb == ""

    def test_ambiguous_distinct_urls_no_fallback(self, tmp_path):
        """Several distinct same-domain src_urls → ambiguous; arm nothing."""
        d = tmp_path / "workspace" / "multi-com"
        d.mkdir(parents=True)
        rows = [
            {"title": f"p{i}", "src_url": f"https://multi-com.com/l{i}"}
            for i in range(3)
        ]
        (d / "output_x.json").write_text(
            json.dumps({"products": rows}), encoding="utf-8"
        )
        count, fb = graph._validated_sample_evidence(
            str(tmp_path), "multi-com", "https://multi-com.com/"
        )
        assert count == 3
        assert fb == ""

    def test_stale_promotion_not_consulted(self, tmp_path):
        """R3 negative: the function must never look at navigation_analysis
        promotions — given an output whose src_url is the corrected URL, the
        stale slab-chair PDP cannot appear."""
        _salvage_output(tmp_path, "royaldesign-com")
        _, fb = graph._validated_sample_evidence(
            str(tmp_path), "royaldesign-com", JOB_URL
        )
        assert fb != STALE_PROMOTION


# ─── R4: arming/consumption seam (state-mutating, tester exit) ───────────────


class TestS2TesterExitSeam:
    def test_arm_on_guard_condition(self):
        """Fresh post-salvage test, empty + http-like + stamp + fallback →
        the tester's update arms the once-only override (R4) and does NOT
        touch the stamp (the router's guard still fires on it)."""
        update = {}
        state = {
            "job_id": 0,
            "draft_sample_validated_count": 5,
            "draft_sample_fallback_url": CORRECTED_URL,
            "tester_listing_fallback": "",
            "scraper_analysis": {"strategy": "http_requests"},
        }
        graph._s2_tester_exit(update, state, _empty_http_report())
        assert update.get("tester_listing_fallback") == CORRECTED_URL
        assert "draft_sample_validated_count" not in update

    def test_arm_skipped_without_fallback_url(self):
        """S2-minimal degradation: stamp without a sourced fallback → no
        arm; the guard's retest still happens (router), stamp survives."""
        update = {}
        state = {
            "job_id": 0,
            "draft_sample_validated_count": 5,
            "draft_sample_fallback_url": "",
            "tester_listing_fallback": "",
            "scraper_analysis": {"strategy": "http_requests"},
        }
        graph._s2_tester_exit(update, state, _empty_http_report())
        assert "tester_listing_fallback" not in update

    def test_one_shot_consume_on_armed_retest(self):
        """R2: the armed retest's exit consumes the stamp and the override —
        a stale stamp cannot mis-route a second time, and the retest does
        not re-arm itself."""
        update = {}
        state = {
            "job_id": 0,
            "draft_sample_validated_count": 5,
            "draft_sample_fallback_url": CORRECTED_URL,
            "tester_listing_fallback": CORRECTED_URL,
            "scraper_analysis": {"strategy": "http_requests"},
        }
        graph._s2_tester_exit(update, state, _empty_http_report())
        assert update.get("draft_sample_validated_count") == 0
        assert update.get("draft_sample_fallback_url") == ""
        assert update.get("tester_listing_fallback") == ""

    def test_consume_even_when_report_is_junk(self):
        """The armed override is consumed whatever the retest's verdict —
        once means once."""
        update = {}
        state = {
            "job_id": 0,
            "draft_sample_validated_count": 5,
            "draft_sample_fallback_url": CORRECTED_URL,
            "tester_listing_fallback": CORRECTED_URL,
        }
        graph._s2_tester_exit(update, state, {})
        assert update.get("tester_listing_fallback") == ""
        assert update.get("draft_sample_validated_count") == 0

    def test_no_arm_on_rate_limited_retest(self):
        """A 429-retest with a stamp must not hijack the fallback override —
        arming keys on the guard's OWN reason, not on any retest."""
        report = _empty_http_report()
        report["crash_error"] = "HTTP 429 too many requests"
        update = {}
        state = {
            "job_id": 0,
            "draft_sample_validated_count": 5,
            "draft_sample_fallback_url": CORRECTED_URL,
            "tester_listing_fallback": "",
            "scraper_analysis": {"strategy": "http_requests"},
        }
        graph._s2_tester_exit(update, state, report)
        assert "tester_listing_fallback" not in update

    def test_inert_without_state(self):
        """Two-arg / empty-state callers: the seam is a no-op."""
        update = {}
        graph._s2_tester_exit(update, {}, _empty_http_report())
        assert update == {}

    def test_seam_wired_into_invoke_code_tester(self):
        """R4 source pin: the seam must be called from _invoke_code_tester
        (a state-mutating node), and the ROUTER must not write any of the
        S2 channels (routing functions return plain strings)."""
        tester_src = inspect.getsource(graph._invoke_code_tester)
        assert "_s2_tester_exit" in tester_src
        # the channel literals live inside the seam helper itself:
        seam_src = inspect.getsource(graph._s2_tester_exit)
        assert "tester_listing_fallback" in seam_src
        assert "draft_sample_validated_count" in seam_src
        router_src = inspect.getsource(rat.route_after_testing)
        assert "tester_listing_fallback" not in router_src
        assert "draft_sample_validated_count" not in router_src

    def test_router_reads_stamp_through_classify(self):
        """The router's only contact with the stamp is the classify call —
        which S2-1 already covers; pin that the router passes state into it."""
        router_src = inspect.getsource(rat.route_after_testing)
        assert "classify_test_failure(report, _strategy, state)" in router_src


# ─── R5: producer covers ALL THREE salvage merge points ─────────────────────


class TestR5ProducerSites:
    def test_stamp_helper_called_from_writer_salvage_sites(self):
        """The stamp must be set at the converge finisher, escalation, AND
        strike-2 draft-finisher merge points of _invoke_code_writer."""
        src = inspect.getsource(graph._invoke_code_writer)
        assert src.count("draft_sample_validated_count") >= 3, (
            "the S2 evidence stamp must be written at all three salvage "
            "merge points (converge / escalation / strike-2 finisher — "
            "695's own salvage was strike-2)"
        )
        assert src.count("_validated_sample_evidence") >= 3

    def test_producer_uses_find_newest_output(self):
        """R3 sourcing: the evidence read goes through run_execution's
        _find_newest_output, never _distinct_same_domain_listing."""
        prod_src = inspect.getsource(graph._validated_sample_evidence)
        assert "_find_newest_output" in prod_src
        # call-form check (prose mentions in docstrings don't count):
        full_src = prod_src + inspect.getsource(graph._invoke_code_writer)
        assert "_distinct_same_domain_listing(" not in full_src


# ─── Tester candidate prefers the armed fallback once ────────────────────────


class TestS2TesterCandidate:
    def _state(self):
        return {
            "url": JOB_URL,
            "input_mode": "list_page",
            "tester_listing_fallback": CORRECTED_URL,
        }

    def test_armed_fallback_outranks_chain_primary(self):
        """S2-5: with the override armed, the tester's SCRAPER_LISTING_URL
        candidate is the validated sample's URL — not the known-404 job URL
        the chain primary would inject (695's T2 shape)."""
        cand, note = shell._tester_listing_candidate(self._state())
        assert cand == CORRECTED_URL
        assert note == ""

    def test_disarmed_candidate_falls_back_to_chain(self):
        """S2-6: without the override, behavior is today's — the chain
        primary (the job URL) wins."""
        st = self._state()
        st["tester_listing_fallback"] = ""
        cand, note = shell._tester_listing_candidate(st)
        assert cand == JOB_URL
        assert note == ""

    def test_armed_empty_string_is_ignored(self):
        st = self._state()
        st["tester_listing_fallback"] = "   "
        cand, _ = shell._tester_listing_candidate(st)
        assert cand == JOB_URL


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
