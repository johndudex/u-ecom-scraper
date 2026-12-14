"""[wave-94 B2/D1/D9/D10; R19 #3/B3] The one-shot listing-reuse fallback node.

The reuse baseline's honest escape hatch: when the ONE tester window on the
restored production scraper fails to certify (a dead yield, an identity
mismatch, a yield regression, no verdict at all), the job must NOT re-open
writer cycles against a stale draft — it degrades to today's fresh path:

1. WIPE the workspace (all but the decision artifact) — the existing
   ``_clean_stale_artifacts`` helper, today's fresh-start shape BY
   CONSTRUCTION (``PRESERVE_FILES`` is empty; the helper removes files AND
   directories). This purges ``scraper_draft.py`` TOO — load-bearing: on the
   reuse lane setup_workspace restored the FM production scraper AS
   ``scraper_draft.py``; if it survived, the re-entered writer's
   ``_writer_edit_base`` would EDIT the stale production draft instead of
   writing fresh, and no fixed filename list enumerates the baseline cycle's
   ``output_*.json`` / ``probe_output_*`` namespace.
2. CLEAR the skip flags AND the stale baseline verdict (``test_report=None``
   — the stale FAIL must not ride: the writer would classify its first
   post-fallback invocation a CODE-FIX cycle from the report's
   feedback_for_writer), stamp ``fell_back``, reset the D10 counters, then
   re-enter the pipeline at ``check_accessibility`` — which with all flags
   False runs the admission-handoff/probe ladder exactly as today's nav-mode
   intake path; ``probe_result`` is present so scraper_analyzer's
   access_recipe derives from measured rungs.

The T11 blocked-sibling guard lives at the CALL SITE of the wipe (the wave-40
pattern): a same-slug sibling keeps its coherent tree — the fallback then
proceeds WITHOUT the purge (re-deleting absent files is a no-op downstream;
the state deltas + counter resets are the load-bearing half). All writes are
best-effort: a purge failure logs and continues — the pipeline regenerates
anyway.
"""

import logging
import os

from langgraph.types import Command

from ..state import ScrapeState

logger = logging.getLogger(__name__)

# The decision artifact survives the wipe — it is the provenance record the
# tester node and this node merge-read-update.
_DECISION_ARTIFACT = "reuse_decision.json"


def _get_project_root() -> str:
    try:
        from django.conf import settings

        if hasattr(settings, "PROJECT_ROOT"):
            return str(settings.PROJECT_ROOT)
    except Exception:
        pass
    return os.getcwd()


def _detector_fired(state) -> str:
    """Which detector killed the baseline (for the artifact + log row): the
    identity gate's stamp, B0's dead-yield stop_reason, or no verdict."""
    report = state.get("test_report")
    if not isinstance(report, dict):
        return "no verdict on the baseline cycle"
    ig = report.get("identity_gate")
    if isinstance(ig, dict):
        return (
            "identity_mismatch (final_url="
            + str(ig.get("final_url") or "")[:160]
            + ")"
        )
    cov = report.get("discovery_coverage")
    if isinstance(cov, dict):
        return "b0_dead (stop_reason=" + str(cov.get("stop_reason") or "unknown") + ")"
    return "baseline verdict failed certification"


def listing_reuse_fallback(state: ScrapeState) -> Command:
    """[wave-94 B2/D1/D9/D10; R19 #3/B3] One-shot reuse fallback: WIPE the
    workspace (all but the decision artifact), clear the skip flags AND the
    stale baseline verdict, stamp fell_back, reset the D10 counters, then
    re-enter the pipeline at check_accessibility — which with all flags
    False runs the admission-handoff/probe ladder exactly as today's nav-mode
    intake path; _accessibility_goto routes list_page to browser_traverse;
    probe_result present so scraper_analyzer's access_recipe derives from
    measured rungs."""
    slug = state.get("site_slug") or ""
    root = _get_project_root()
    ws = os.path.join(root, "workspace", slug)
    job_id = state.get("job_id")

    # (i) WIPE-ALL minus the decision artifact, T11-guarded at the call site
    #     (R3-1: the blocked-sibling protection is invocation_registry's —
    #     blocked → tombstone-into-trash, no file deletion, Command still
    #     fires).
    wiped = 0
    try:
        from .. import invocation_registry

        blocked = invocation_registry.delete_blocked_reason(slug, job_id)
        if blocked:
            _where = invocation_registry.tombstone_into_trash(ws, slug, job_id)
            logger.warning(
                "listing_reuse_fallback: workspace/%s NOT purged — %s (%s) "
                "→ a same-slug sibling keeps its coherent tree; the state "
                "deltas still fire",
                slug, blocked, _where or "left in place",
            )
        else:
            from .setup_workspace import _clean_stale_artifacts

            wiped = _clean_stale_artifacts(ws, preserve={_DECISION_ARTIFACT})
            logger.info(
                "listing_reuse_fallback: wiped %d stale artifacts from "
                "workspace/%s (preserved %s)",
                wiped, slug, _DECISION_ARTIFACT,
            )
    except Exception as exc:
        logger.warning(
            "listing_reuse_fallback: purge errored (%s) — continuing (the "
            "pipeline regenerates anyway)", exc,
        )

    # (ii) state deltas: skip flags False, fresh-path advisory stamps, the
    #      stale verdict cleared, the stamp flipped.
    stamp = dict(state.get("reuse_listing") or {})
    stamp["stage"] = "fell_back"
    stamp["baseline_attempts"] = int(stamp.get("baseline_attempts") or 0) + 1

    # (iii) honesty: SessionLog row + the decision artifact updated
    #       (merge-read-update, best-effort) via check_tracker's writers.
    detector = _detector_fired(state)
    try:
        from ..nodes.check_tracker import _log_reuse_row, _merge_reuse_decision

        _log_reuse_row(
            state,
            f"fallback → full build from check_accessibility (wiped {wiped} stale "
            "artifacts — all but reuse_decision.json, incl. the restored "
            "scraper_draft.py); state test_report cleared; counters reset; "
            f"detector: {detector}",
        )
        if slug:
            _merge_reuse_decision(slug, {
                "stage": "fell_back",
                "outcome": "fell_back_full_build",
                "baseline_attempts": stamp["baseline_attempts"],
                "evidence": {
                    "fallback_detector": detector,
                    "wiped_artifacts": wiped,
                    "baseline_attempts": stamp["baseline_attempts"],
                },
            })
    except Exception:
        pass

    return Command(
        update={
            # (ii) fresh-path flags — check_accessibility runs its ladder and
            # _accessibility_goto routes list_page to browser_traverse.
            "skip_site_analysis": False,
            "skip_product_analysis": False,
            "skip_code_generation": False,
            # [R17 minor 4] advisory stamp — the navigation IS regenerated,
            # so nav_skill_review's gate takes the force_full-analogous
            # re-review path (check_tracker's own comment documents that
            # precedent).
            "nav_changed": True,
            "known_site_rerun": False,
            # [R19 #3 / B3] the stale baseline verdict must not ride: the
            # writer's _w24_fix reads feedback_for_writer/remediation FROM it
            # and would classify the first post-fallback writer invocation a
            # CODE-FIX cycle. draft_mutated_during_test /
            # mutated_verdict_retests live inside the report dict or are
            # counter-class (reset below); last_writer_template is unset on
            # the reuse lane by construction.
            "test_report": None,
            # the single-writer flip (M2): stage fell_back + the D10 counter.
            "reuse_listing": stamp,
            # D10 resets (KEEP ladder_repairs / gate_repairs — the tripped
            # draft is purged; a repeat trip on a fresh writer draft is an
            # honest signal. gate_repairs is undeclared in state.py so the
            # KEEP is a no-op there — pre-existing, out of scope).
            "test_retry_count": 0,
            "tester_wall_clock_timeouts": 0,
            "draft_absent_count": 0,
            "test_retest_count": 0,
            "forced_retest_count": 0,
            "mutated_verdict_retests": 0,
        },
        goto="check_accessibility",
    )
