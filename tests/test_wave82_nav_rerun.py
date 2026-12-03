"""Wave 82: G3 — a nav-changed rerun RE-WALKS navigation (browser_traverse).

Context (plan §9 + AMENDMENTS A12): a rerun whose input_mode/search_criteria
changed alters the DISCOVERY contract. The archived
``navigation_analysis.json`` describes the OLD walk and would be silently
wrong as a base — and ``run_execution`` stages its env from
``state["navigation_analysis"]`` (run_execution.py:587/636/1579/1731), so
stale hydration would ship the OLD urls. Today's broken path (verified,
guardian ledger A1b): a nav-changed rerun reaches ``check_accessibility``'
s ``validate_analysis`` arm (graph.py:2657) with NO ``navigation_analysis``
in state — the validator then judges against nothing.

Wave 82 wires:

- ``check_tracker._compute_rescrape_skip_flags`` (check_tracker.py:192)
  RETURNs ``nav_changed`` as a 4th flag (all three return sites: lane-3
  authority early-out, diff path, no-prior/error fallback) and the
  ``check_tracker`` rescrape ``Command.update`` (check_tracker.py:338-346)
  stamps ``"nav_changed"`` into state alongside ``known_site_rerun``.
- ``webapp/agents/state.py`` declares ``nav_changed: bool`` (next to
  ``triage_lane`` at state.py:94).
- ``check_accessibility``'s ladder gains an arm IMMEDIATELY BEFORE the
  ``validate_analysis`` return (graph.py:2657): when
  ``state.get("nav_changed")`` and ``input_mode`` is a nav-family mode
  (``navigation``/``list_page``/``search_term``) →
  ``Command(goto="browser_traverse")``. Re-walk precedent:
  ``_accessibility_goto`` (graph.py:2424-2445) already routes nav-family
  modes straight to ``browser_traverse`` on intake, and ``navigate_explore``
  reads ``site_analysis.json`` from DISK (navigate_explore.py:1155-1161)
  which ``setup_workspace`` re-hydrates under ``skip_site`` (414-421), so
  the node does not need a this-run probe.
- A12 GATE: the new arm fires ONLY when ``triage_mode() != "off"``
  (webapp/scraper/triage.py:47-55 — env ``RERUN_TRIAGE``, read at CALL
  time, default "on"). With ``RERUN_TRIAGE=off`` the nav-changed rerun
  keeps TODAY's ``validate_analysis`` route byte-identically.
- ``url_list`` reruns NEVER re-walk: their "nav change" is a criteria
  edit, not a walk — they keep today's ``validate_analysis`` route.
- ``setup_workspace`` re-hydration (setup_workspace.py:414-425) UNCHANGED:
  under a re-walk ``skip_product`` is False so ``navigation_analysis.json``
  is NOT restored; the walk's synthesize overwrites the workspace file.
  The ``skip_product`` restore arm stays for the no-nav-change case.

RED-FIRST NOTE: written BEFORE the implementation —
``_compute_rescrape_skip_flags`` returns a 3-tuple today (the wave-81
lane-3 authority override returns ``(True, True, False)``), the ladder has
no ``nav_changed`` arm (a nav-changed rerun falls through to
``validate_analysis``), and ``state.py`` declares no ``nav_changed`` key.
That is the point. Two tests pass by design in the RED run and are kept as
BYTE-COMPAT pins: ``test_nav_changed_url_list_keeps_validate_analysis``
(url_list never re-walks — today's route IS the target route) and
``test_off_mode_nav_rerun_keeps_today_route`` (A12: the off gate must keep
today's route; today's code never reads the env so it trivially holds —
it becomes load-bearing the moment the arm lands, killing any
implementation that routes nav-changed reruns unconditionally).
``test_no_nav_change_unchanged_route`` is likewise byte-compat and may
pass (today's skip_code/scraper_analysis arms are the target routes).

Run (NEXT PHASE ONLY — never concurrently with the full gate; a live e2e
job may be running on this box — pytest is CPU-light, fine):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave82_nav_rerun.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes;
every anchor re-verified by grep 2026-12-03 at tip db53464 + uncommitted W81
worktree state)
════════════════════════════════════════════════════════════════════════════

1. MODIFY webapp/agents/nodes/check_tracker.py
   ``_compute_rescrape_skip_flags`` (actual: 192-241; plan said 155-189 —
   DRIFT: the wave-81 A5 lane-3 authority override at 209-216 sits above
   it and shifted everything down). ALL THREE return sites become a
   4-tuple with ``nav_changed`` last:

   - lane-3 authority early-out (actual: 209-216) →
     ``return True, True, False, False`` (nav_changed False — the diff is
     not consulted on an authority run; PINNED-DECISION P1).
   - no-prior full-run (actual: 221-222) and the except fallback
     (actual: 240-241) → ``return False, False, False, False``.
   - diff path (actual: 226-238): ``nav_changed`` is ALREADY computed
     locally at 226-229; return it as the 4th element:
     ``return skip_site, skip_product, skip_code, nav_changed``.
   - update the docstring's "Returns (skip_site, skip_product, skip_code)"
     line (actual: 195).

2. MODIFY webapp/agents/nodes/check_tracker.py ``check_tracker`` — the
   selective-rescrape seam (actual: 275-347; plan said 250-296 — DRIFT,
   same W81 shift). The caller unpack (actual: 327) becomes:

       skip_site, skip_product, skip_code, nav_changed = _compute_rescrape_skip_flags(state, url)

   and the rescrape ``Command.update`` (actual: 338-346) gains:

       "nav_changed": nav_changed,

   (next to ``"known_site_rerun": skip_site`` at 346). The force_full arm
   (actual: 310-325) sets its own flags — stamp ``"nav_changed": False``
   there too (a full re-run re-walks everything anyway; it must never
   inherit a stale nav_changed from a previous state).

3. MODIFY webapp/agents/state.py — declare ``nav_changed: bool`` next to
   ``triage_lane: str`` (actual: 94).

4. MODIFY webapp/agents/graph.py ``check_accessibility`` ladder — add the
   nav arm IMMEDIATELY BEFORE the ``validate_analysis`` return (actual:
   2657; plan said "2643" — DRIFT: the wave-81 lane-3 arm occupies
   2643-2651 inside the skip_product=True inner block; the nav arm sits in
   the skip_product=False lane, AFTER that inner block closes, so the two
   arms are mutually exclusive by skip_product and never contend):

       if (
           state.get("nav_changed")
           and state.get("input_mode") in ("navigation", "list_page", "search_term")
           and _nav_rerun_gate_open()
       ):
           logger.info(
               "check_accessibility: nav-changed rerun (input_mode=%s) → "
               "browser_traverse re-walk (stale navigation_analysis would "
               "ship the OLD urls)", state.get("input_mode"),
           )
           return Command(goto="browser_traverse")

   where ``_nav_rerun_gate_open()`` is a tiny helper (or inline check)
   that lazily imports ``triage_mode`` from ``scraper.triage`` and returns
   ``triage_mode() != "off"`` (A12 — PINNED-DECISION P2: env read at CALL
   time, so a mid-flight env flip is honored; ``RERUN_TRIAGE=off`` keeps
   today's ``validate_analysis`` route byte-identically). Sibling arms use
   the bare ``Command(goto=...)`` shape — mirror it; ``skip_site_analysis``
   is already True in this branch so no update dict is required.

5. MUST-NOT (plan §9 + brief): ``setup_workspace`` re-hydration
   (actual: 414-425) UNCHANGED — under a re-walk skip_product is False so
   ``navigation_analysis.json`` is not restored; the ``skip_product``
   restore arm stays for the no-nav-change case. No changes to the lane-3
   arm (2643-2651), the skip_code/scraper_analysis arms (2652-2656), or
   ``_accessibility_goto`` (2424-2445). No new env vars (A12 reuses
   ``RERUN_TRIAGE``). Do not modify existing tests.

Pre-committed fallback (plan §9 — if the wave's e2e shows
``navigate_explore`` hard-fails without this-run probe context): do NOT
force it — keep today's routing, stamp ``[G3-DEFERRED]`` at the ladder +
ledger note, surface the degradation in error_message. Decision recorded
either way.
════════════════════════════════════════════════════════════════════════════

PINNED-DECISIONS (Guardian ratification requested):
- P1: ``_compute_rescrape_skip_flags`` grows to a 4-tuple at ALL return
  sites; the lane-3 authority early-out reports ``nav_changed=False``
  (the stamp is authoritative, the diff is not consulted) and the
  no-prior/error fallbacks report False. The check_tracker caller unpacks
  4 and stamps the 4th into the rescrape ``Command.update``.
- P2: the A12 gate transport is ``triage_mode()`` from
  ``webapp/scraper/triage.py`` (lazy import inside the ladder arm or a
  graph-module import — either satisfies the tests, which drive the gate
  via the ``RERUN_TRIAGE`` env var at call time).
- P3: arm placement — the nav arm sits immediately before the
  ``validate_analysis`` return in the skip_product=False lane of the
  skip_site branch; it does NOT need its own skip_site/skip_product
  conditions (it is inside that branch), and the lane-3 arm keeps strict
  precedence for skip_product=True shapes.
- P4: the arm fires on the STAMPED ``nav_changed`` flag only — graph.py
  never re-derives the diff (one definition lives in check_tracker).
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import agents.graph as g  # noqa: E402

pytestmark = [pytest.mark.django_db]

GRAPH_PY = os.path.join(ROOT, "webapp", "agents", "graph.py")
STATE_PY = os.path.join(ROOT, "webapp", "agents", "state.py")
CHECK_TRACKER_PY = os.path.join(ROOT, "webapp", "agents", "nodes", "check_tracker.py")

URL = "https://w82-nav-rerun.example/products"
RERUN_TRIAGE_ENV = "RERUN_TRIAGE"

NAV_FAMILY = ("navigation", "list_page", "search_term")


def _fn_block(path, name):
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    i = src.find(f"def {name}(")
    assert i != -1, f"{name} missing from {path}"
    j = src.find("\ndef ", i + 1)
    return src[i : j if j != -1 else len(src)]


def _nav_changed_state(input_mode="navigation", **extra):
    """The state a nav-changed rerun carries when it reaches
    check_accessibility: check_tracker stamped skip_site=True (every
    rescrape), skip_product=False (nav_changed ⇒ product_analyzer re-runs
    AFTER the re-walk), and the new nav_changed stamp."""
    kw = dict(
        job_id=0,
        url=URL,
        input_mode=input_mode,
        search_criteria="the NEW ask",
        skip_site_analysis=True,
        skip_product_analysis=False,
        nav_changed=True,
    )
    kw.update(extra)
    return kw


# ───────────────── TestNavRerunLadder: the G3 re-walk arm ───────────────────


class TestNavRerunLadder:
    def test_nav_changed_navigation_mode_routes_browser_traverse(self, monkeypatch):
        """G3 core: a navigation-mode rerun whose input_mode/search_criteria
        changed must RE-WALK navigation (browser_traverse), not fall into
        validate_analysis with an empty navigation_analysis in state (today's
        broken path — the validator would judge against nothing, and
        run_execution would hydrate a stale env)."""
        monkeypatch.setenv(RERUN_TRIAGE_ENV, "on")
        from agents.graph import check_accessibility

        cmd = check_accessibility(_nav_changed_state(input_mode="navigation"), {})
        assert cmd.goto == "browser_traverse", (
            "a nav-changed navigation rerun must re-walk discovery: the "
            "archived navigation_analysis.json describes the OLD walk and "
            "run_execution stages its env from state['navigation_analysis'] "
            "— validate_analysis against an empty walk is today's bug"
        )

    def test_nav_changed_search_mode_routes_browser_traverse(self, monkeypatch):
        """search_term is a nav-family mode: a criteria edit re-walks the
        search → discovery → scrape chain exactly like a navigation rerun."""
        monkeypatch.setenv(RERUN_TRIAGE_ENV, "on")
        from agents.graph import check_accessibility

        cmd = check_accessibility(_nav_changed_state(input_mode="search_term"), {})
        assert cmd.goto == "browser_traverse", (
            "a nav-changed search_term rerun must re-walk the search "
            "(browser_traverse), not validate against a stale/empty walk"
        )

    def test_nav_changed_url_list_keeps_validate_analysis(self, monkeypatch):
        """BYTE-COMPAT (passes today): url_list reruns NEVER re-walk — their
        'nav change' is a criteria edit judged by validate_analysis, not a
        walk. Today's route for skip_site=True + skip_product=False is
        validate_analysis and it must stay exactly that."""
        monkeypatch.setenv(RERUN_TRIAGE_ENV, "on")
        from agents.graph import check_accessibility

        cmd = check_accessibility(_nav_changed_state(input_mode="url_list"), {})
        assert cmd.goto == "validate_analysis", (
            "url_list reruns keep today's validate_analysis route even when "
            "nav_changed is stamped (a criteria edit is not a walk)"
        )

    def test_no_nav_change_unchanged_route(self, monkeypatch):
        """BYTE-COMPAT: without a nav_changed stamp the ladder is byte-
        identical to today — skip_product=True + skip_code=True →
        code_tester; skip_code=False + scraper_analysis present →
        code_writer; skip_code=False without an analysis →
        scraper_analyzer; skip_product=False (fields-only edit) →
        validate_analysis."""
        monkeypatch.setenv(RERUN_TRIAGE_ENV, "on")
        from agents.graph import check_accessibility

        base = {"job_id": 0, "skip_site_analysis": True, "nav_changed": False}
        assert check_accessibility(
            dict(base, skip_product_analysis=True, skip_code_generation=True), {}
        ).goto == "code_tester"
        assert check_accessibility(
            dict(
                base,
                skip_product_analysis=True,
                skip_code_generation=False,
                scraper_analysis={"strategy": "requests"},
            ),
            {},
        ).goto == "code_writer"
        assert check_accessibility(
            dict(base, skip_product_analysis=True, skip_code_generation=False), {}
        ).goto == "scraper_analyzer"
        assert check_accessibility(
            dict(base, skip_product_analysis=False), {}
        ).goto == "validate_analysis", (
            "fields-only edits (no nav change) keep today's validate_analysis "
            "route — only a nav-family nav_changed stamp re-walks"
        )

    def test_off_mode_nav_rerun_keeps_today_route(self, monkeypatch):
        """A12: RERUN_TRIAGE=off kills the G3 arm — a nav-changed navigation
        rerun keeps TODAY's validate_analysis route byte-identically (the
        kill switch outranks the re-walk, same rollback-supreme shape as
        WRITER_REPAIR_POLICY=off in wave-70/81)."""
        monkeypatch.setenv(RERUN_TRIAGE_ENV, "off")
        from agents.graph import check_accessibility

        cmd = check_accessibility(_nav_changed_state(input_mode="navigation"), {})
        assert cmd.goto == "validate_analysis", (
            "RERUN_TRIAGE=off must keep today's validate_analysis route even "
            "for a nav-changed navigation rerun — the ladder arm is gated on "
            "triage_mode() != 'off'"
        )


# ───────────── TestNavChangedStamp: check_tracker + state wiring ────────────


class TestNavChangedStamp:
    def test_check_tracker_stamps_nav_changed(self, monkeypatch):
        """The stamp's source: _compute_rescrape_skip_flags RETURNs
        nav_changed as a 4th flag (diff path) and check_tracker's rescrape
        Command.update stamps it into state; state.py declares the key.
        Today it returns a 3-tuple and stamps nothing — RED."""
        import agents.nodes.check_tracker as ct

        class _Prior:
            input_mode = "url_list"
            search_criteria = "the OLD ask"
            target_fields = ["title", "price"]
            field_mapping = None

        monkeypatch.setattr(ct, "_prior_completed_job", lambda *a, **k: _Prior())

        state = {
            "job_id": 0,
            "url": URL,
            "input_mode": "navigation",      # differs from prior → nav change
            "search_criteria": "the NEW ask",
            "target_fields": ["title", "price"],
        }
        res = ct._compute_rescrape_skip_flags(state, URL)
        assert isinstance(res, tuple) and len(res) == 4, (
            "_compute_rescrape_skip_flags must return a 4-tuple "
            "(skip_site, skip_product, skip_code, nav_changed) — today's "
            "3-tuple leaves the graph unable to see the nav change"
        )
        skip_site, skip_product, skip_code, nav_changed = res
        assert skip_site is True, "site_analyzer stays skippable on every rescrape"
        assert skip_product is False, "nav_changed ⇒ product_analyzer re-runs"
        assert nav_changed is True, "the 4th flag must carry the nav-change verdict"

        # Unchanged config → nav_changed False (same diff, other verdict).
        same = dict(state, input_mode="url_list", search_criteria="the OLD ask")
        _, _, _, nav_same = ct._compute_rescrape_skip_flags(same, URL)
        assert nav_same is False

        # The caller stamps it into the rescrape Command.update.
        tracker_block = _fn_block(CHECK_TRACKER_PY, "check_tracker")
        assert '"nav_changed"' in tracker_block or "'nav_changed'" in tracker_block, (
            "check_tracker's rescrape Command.update must stamp nav_changed "
            "into state (the ladder arm fires on the STAMPED flag only)"
        )
        # And state.py declares the key next to triage_lane.
        with open(STATE_PY, encoding="utf-8") as fh:
            state_src = fh.read()
        assert "nav_changed" in state_src, (
            "webapp/agents/state.py must declare nav_changed: bool on "
            "ScrapeState (the stamp would otherwise be an undeclared key)"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
