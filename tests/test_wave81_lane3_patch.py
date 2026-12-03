"""Wave 81: lane 3 (SURGICAL PATCH) — intake-reachable edit-over-write.

Context (plan §8 + AMENDMENTS A4/A5/A9): Layer 1 (wave 79) stamps
``triage_lane="3_patch"`` for instruction-only reruns, but TODAY that lane
still runs the selective path with a placeholder log ("lane 3 execution
lands in wave 81"). Wave 81 wires the graph for a tester-first patch cycle
whose EDIT BASE is the EXISTING production scraper:

- ``setup_workspace`` restores ``scraper_draft.py`` from FM ``scraper.py``
  when ``triage_lane == "3_patch"`` OR ``skip_code_generation`` (today's
  only condition) — the restored draft is the edit base.
- A5 authority inversion: ``triage_lane == "3_patch"`` forces skip_site=True,
  skip_product=True, skip_code_generation=False at the ``_run_graph_job``
  initial-state seam (or ``_compute_rescrape_skip_flags``), logging
  ``[TRIAGE] authority override`` — plus an explicit ladder arm in
  ``check_accessibility`` BEFORE the skip_code check that sends
  skip_site+skip_product+lane-3 reruns to ``code_tester`` FIRST (the
  tester runs the old scraper against the new ask, fails, and produces
  the remediation/feedback that arms the fix cycle — without the arm,
  skip_code=False reruns go to writer/analyzer first and instruction-only
  shapes would no-op).
- EOW arming: ``_invoke_code_writer``'s edit-over-write arm gains a lane-3
  condition (draft parses ⇒ the DRAFT is the writer's base, even though
  ``last_writer_template`` is EMPTY on a rerun's first window — it is only
  set within a run at graph.py:10254); ``_should_scaffold`` gains the same
  third arm (never scaffold over a parseable lane-3 draft; an UNPARSEABLE
  draft still scaffolds — the safety valve).
- ``_derive_repair_policy`` gains ``triage_patch``: "patch" when
  ``triage_patch`` and (remediation target in {"mapping","scraper"} OR
  feedback_for_writer present). ``WRITER_REPAIR_POLICY=off`` stays FIRST
  (rollback supreme); every non-lane-3 caller stays byte-identical
  (wave-70's truth table still holds).
- Router: lane 3 → ``_run_graph_job(..., triage_lane="3_patch")``; a FAILED
  lane-3 run → ``_maybe_escalate_lane``. A4: lane-3 tester exhaustion is an
  APPROVAL gate (``TYPE_TRIAGE_ESCALATION`` Approval + WAITING_APPROVAL,
  no lane-4 job until a human approves) — the W79 helper already implements
  the gate; these tests pin the shape.

RED-FIRST NOTE: written BEFORE the implementation —
``setup_workspace`` has no lane-3 restore arm, the accessibility ladder has
no lane-3 arm, ``_derive_repair_policy`` takes no ``triage_patch`` kwarg
(TypeError), ``_should_scaffold``/``_invoke_code_writer`` have no lane-3
arm, and the router's lane-3 arm still carries the wave-79 placeholder.
That is the point. (One test — the A4 approval gate on ``_maybe_escalate_lane``
— exercises machinery stream B already landed; it is kept as the A4 shape
pin and is expected to pass. The unparseable-draft scaffold valve is
byte-compat and may also pass in the RED run.)

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave81_lane3_patch.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes;
every anchor re-verified by grep 2026-12-03 at tip db53464)
════════════════════════════════════════════════════════════════════════════

1. MODIFY webapp/agents/nodes/setup_workspace.py — the draft-restore arm
   (actual: 386-399; plan said ~386-399 — CONFIRMED). Change the gate:

       if state.get("skip_code_generation") or state.get("triage_lane") == "3_patch":
           draft_in_ws = os.path.join(workspace_dir, "scraper_draft.py")
           if not os.path.isfile(draft_in_ws):
               ... restore from artifacts.scrapers_key(slug, "scraper.py") ...
           (log message should name the lane-3 reason when it fired for lane 3)

   Lane 3 keeps skip_code_generation=False (fields changed → writer must
   run); the restored draft is the EDIT BASE, not a skip.

2. MODIFY webapp/scraper/tasks.py — A5 scope authority inversion. At the
   ``_run_graph_job`` initial-state seam (actual: 2226-2244; the wave-79
   ``_tri`` threading block sits there — extend it) OR inside
   check_tracker._compute_rescrape_skip_flags:

       if (triage_lane or job.triage_lane) == "3_patch":
           initial_state["skip_site_analysis"] = True
           initial_state["skip_product_analysis"] = True
           initial_state["skip_code_generation"] = False
           logger.warning("[TRIAGE] authority override — lane 3: tester-first "
                          "patch cycle (skip_code_generation forced False)")

   (The test accepts EITHER seam — A5 names both; only one is required.)

3. MODIFY webapp/agents/graph.py ``check_accessibility`` ladder (actual:
   2625-2643; plan said 2636-2643 — CONFIRMED, drift is cosmetic). Add
   BEFORE the ``skip_code_generation`` check inside the
   skip_site+skip_product branch:

       if (state.get("triage_lane") == "3_patch"):
           return Command(goto="code_tester")

   (Mirror the sibling arms' bare ``Command(goto=...)`` shape.)

4. MODIFY webapp/agents/graph.py ``_invoke_code_writer`` EOW arm
   (actual: 9416-9435; plan said 9420-9423 — CONFIRMED). Extend the
   condition so the arm ALSO fires for lane 3:

       if (
           _template_code
           and (
               str(state.get("last_writer_template") or "") == _template_file
               or (
                   state.get("triage_lane") == "3_patch"
                   and draft_parses(_eow_draft)
               )
           )
       ):

   ``last_writer_template`` is EMPTY on a rerun's first window (set only at
   actual:10254) — the lane-3 stamp is what arms EOW there. The log line
   should say why (lane-3 patch base vs same-template cycle).

5. MODIFY webapp/agents/graph.py ``_should_scaffold`` (actual: 6459-6480;
   CONFIRMED). Same third arm — return False when
   ``state.get("triage_lane") == "3_patch"`` and the draft parses (do not
   scaffold over the lane-3 edit base). UNPARSEABLE lane-3 drafts still
   scaffold (safety valve — a corrupt FM restore must not feed the writer
   garbage as its base).

6. MODIFY webapp/agents/graph.py ``_derive_repair_policy`` (actual:
   8392-8425; plan said 8392-8416 — CONFIRMED). Signature gains:

       def _derive_repair_policy(
           *, w24_fix: bool, eow_active: bool, remediation: object,
           triage_patch: bool = False, feedback_for_writer: str = "",
       ) -> str:

   - ``WRITER_REPAIR_POLICY=off`` check STAYS FIRST (rollback supreme).
   - After the existing ``not (w24_fix and eow_active)`` legacy early-out,
     add: ``if triage_patch and (target in ("mapping", "scraper") or
     feedback_for_writer.strip()): return "patch"``.
   - Every non-lane-3 caller (triage_patch defaults False) stays
     byte-identical — wave-70's truth table (tests/test_wave70_repair_
     policy_gate.py) must keep passing untouched.
   - Call site (actual: 9454-9460) passes
     ``triage_patch=state.get("triage_lane") == "3_patch"`` and
     ``feedback_for_writer=str((_w24_tr or {}).get("feedback_for_writer")
     or "")``.

7. MODIFY webapp/scraper/tasks.py router ``_route_job_lane`` (actual:
   5703-5762; lane-3 arm at 5745-5750). The placeholder log
   ("lane 3 execution lands in wave 81") goes away; lane 3 dispatches the
   graph WITH the stamp:

       elif lane == ScrapeJob.LANE_PATCH:
           _run_graph_job(job, rescrape=rescrape, force_full=force_full,
                          triage_lane="3_patch")

   The existing post-graph re-fetch + ``_maybe_escalate_lane`` arm
   (actual: 5753-5762) already covers FAILED lane-3 runs; the A4 approval
   gate for LANE_PATCH already exists (actual: 5683-5689 →
   ``_triage_escalation_approval_gate``, 5574-5604) — stream B landed it;
   nothing to build there beyond the router arm.

MUST-NOT (plan §8 + brief): no new env vars; non-lane-3 callers of
_derive_repair_policy stay byte-identical (wave-70 tests untouched);
WRITER_REPAIR_POLICY=off keeps forcing legacy even on lane 3; no changes
to the lane-4/5 escalation semantics; no migration (state key declared in
W79, model column in W78); do not modify existing tests.
════════════════════════════════════════════════════════════════════════════

PINNED-DECISIONS (Guardian ratification requested):
- D1: the feedback-only patch arm is fed via a NEW ``feedback_for_writer:
  str = ""`` kwarg on ``_derive_repair_policy`` (the call site derives it
  from ``test_report.feedback_for_writer``). The brief said "feedback_for_writer
  present" without pinning the transport; a kwarg keeps the existing
  ``remediation`` parameter's meaning intact (byte-compat for wave-70).
- D2: the lane-3 EOW arm requires ``_template_code`` truthy AND a parseable
  draft — it reuses the existing try-block rather than adding a parallel
  arm, so an unreadable template falls back to today's behavior.
- D3: the A5 authority-override test accepts EITHER the ``_run_graph_job``
  initial-state seam (tasks.py) OR ``_compute_rescrape_skip_flags``
  (check_tracker) — A5 names both; exactly one is required.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import agents.graph as g  # noqa: E402

pytestmark = [pytest.mark.django_db]

TASKS_PY = os.path.join(ROOT, "webapp", "scraper", "tasks.py")
SETUP_WS_PY = os.path.join(ROOT, "webapp", "agents", "nodes", "setup_workspace.py")

LANE_PATCH = "3_patch"

URL = "https://w81-lane3.example/products"
SLUG = "w81-lane3-example"
PROD_SCRAPER_KEY = f"scrapers/{SLUG}/scraper.py"
# The production scraper's bytes — the lane-3 EDIT BASE the writer refines.
DRAFT_BYTES = "PRICE_KEEPER = '£'\n\n\ndef extract(html):\n    return []\n"
TEMPLATE_NAME = "playwright_scraper.py"
TEMPLATE_BYTES = "# playwright template base\n"

INSTRUCTION = "price drops the £ symbol — keep it"


# ───────────────────────────── FM stand-in ──────────────────────────────────


class _FakeFM:
    """In-memory src.artifacts stand-in (wave-43/wave-80 pattern)."""

    def __init__(self, initial=None):
        import json as _json

        self.files: dict[str, str] = {
            k: (v if isinstance(v, str) else _json.dumps(v))
            for k, v in (initial or {}).items()
        }
        self.writes: list[str] = []

    def install(self, monkeypatch):
        import src.artifacts as artifacts

        for name in (
            "write", "write_text", "write_json", "read", "read_text",
            "read_json", "exists", "list_keys", "latest_output_key",
        ):
            monkeypatch.setattr(artifacts, name, getattr(self, f"_{name}"))

    def _write(self, key, data, timeout=None):
        text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
        self.files[key] = text
        self.writes.append(key)
        return len(text)

    def _write_text(self, key, text, timeout=None):
        return self._write(key, text)

    def _write_json(self, key, obj, timeout=None):
        import json as _json

        return self._write(key, _json.dumps(obj, indent=2, ensure_ascii=False))

    def _read(self, key, timeout=None):
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key].encode("utf-8")

    def _read_text(self, key, timeout=None):
        return self._read(key, timeout=timeout).decode("utf-8")

    def _read_json(self, key, timeout=None):
        import json as _json

        return _json.loads(self._read_text(key, timeout=timeout))

    def _exists(self, key, timeout=None):
        return key in self.files

    def _list_keys(self, prefix=""):
        return sorted(k for k in self.files if k.startswith(prefix))

    def _latest_output_key(self, slug):
        keys = [
            k for k in self._list_keys(f"scrapers/{slug}/")
            if k.split("/")[-1].startswith("output_") and k.endswith(".json")
        ]
        return sorted(keys)[-1] if keys else None


# ─────────────────────────── setup helpers ─────────────────────────────────


def _make_job(**extra):
    from scraper import models

    kw = dict(url=URL, status=models.ScrapeJob.STATUS_RUNNING,
              input_mode="list_page", page_type="product")
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _fn_block(path, name):
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    i = src.find(f"def {name}(")
    assert i != -1, f"{name} missing from {path}"
    j = src.find("\ndef ", i + 1)
    return src[i : j if j != -1 else len(src)]


class _Sentinel(Exception):
    """Escapes _invoke_code_writer right after the writer agent is built —
    the captured create_code_writer kwargs ARE the EOW verdict."""


# ────────────────── TestLane3DraftBase: base + routing ──────────────────────


class TestLane3DraftBase:
    def test_setup_workspace_restores_draft_for_lane3_without_skip_code(
        self, monkeypatch, tmp_path
    ):
        """Lane 3 keeps skip_code_generation=False (the writer MUST run) —
        yet setup_workspace still restores scraper_draft.py from FM
        scraper.py, because that restored draft is the EDIT BASE the
        tester-first cycle tests and the writer then patches."""
        job = _make_job()
        fm = _FakeFM({PROD_SCRAPER_KEY: DRAFT_BYTES})
        fm.install(monkeypatch)

        from agents.nodes.setup_workspace import setup_workspace
        from django.test.utils import override_settings

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            setup_workspace({
                "site_slug": SLUG,
                "job_id": job.id,
                "input_mode": "list_page",
                "url": URL,
                "triage_lane": LANE_PATCH,
                # no skip_* flags — the lane-3 stamp alone must restore
            })

        draft = tmp_path / "workspace" / SLUG / "scraper_draft.py"
        assert draft.exists(), (
            "lane-3 restore arm missing: scraper_draft.py must come back from "
            "FM scraper.py even with skip_code_generation=False"
        )
        assert draft.read_text(encoding="utf-8") == DRAFT_BYTES, (
            "the restored draft is the FM production scraper's bytes verbatim"
        )

    def test_routing_goes_to_code_tester_first(self):
        """A5's ladder arm: skip_site+skip_product+lane-3 (skip_code False,
        no scraper_analysis) routes to code_tester FIRST — the old scraper
        runs against the new ask, fails, and arms the fix cycle. Today's
        ladder drops to scraper_analyzer/code_writer on this shape."""
        from agents.graph import check_accessibility

        cmd = check_accessibility(
            {
                "job_id": 0,
                "skip_site_analysis": True,
                "skip_product_analysis": True,
                "skip_code_generation": False,
                "triage_lane": LANE_PATCH,
            },
            {},
        )
        assert cmd.goto == "code_tester", (
            "lane-3 reruns must be tester-first (the remediation the writer "
            "patches from is produced by testing the OLD scraper)"
        )

    def test_authority_override_stamps_lane3_skip_flags(self):
        """A5: the stamp is AUTHORITATIVE for triage-stamped runs — lane 3
        forces skip_site=True, skip_product=True, skip_code_generation=False
        and logs '[TRIAGE] authority override'. Either permitted seam
        (tasks._run_graph_job initial-state block OR check_tracker's
        _compute_rescrape_skip_flags) counts; untriaged runs keep today's
        diff-driven flags."""
        run_block = _fn_block(TASKS_PY, "_run_graph_job")
        flags_block = _fn_block(
            os.path.join(ROOT, "webapp", "agents", "nodes", "check_tracker.py"),
            "_compute_rescrape_skip_flags",
        )
        for block, seam in ((run_block, "tasks._run_graph_job"),
                            (flags_block, "check_tracker._compute_rescrape_skip_flags")):
            if "authority override" in block and '3_patch' in block:
                assert "skip_code_generation" in block, (
                    f"{seam}: the override must force skip_code_generation"
                )
                return
        assert False, (
            "no A5 authority-override arm found in either permitted seam "
            "(tasks._run_graph_job initial-state block or "
            "check_tracker._compute_rescrape_skip_flags) — lane 3 reruns "
            "would inherit diff-driven skip flags (skip_code likely True → "
            "tester-pass → writer never runs: the no-op this wave kills)"
        )


# ───────────────────── TestEowArming: edit-over-write ───────────────────────


class TestEowArming:
    def _lane3_writer_state(self, job):
        return {
            "job_id": job.id,
            "site_slug": SLUG,
            "url": URL,
            "scraper_analysis": {"strategy": "playwright"},
            "triage_lane": LANE_PATCH,
            # NO last_writer_template key — it is empty on a rerun's first
            # window (set only within a run at graph.py:10254)
        }

    def test_eow_arms_on_lane3_despite_empty_last_writer_template(
        self, monkeypatch, tmp_path
    ):
        """Draft on disk parses + lane 3 + empty last_writer_template →
        the DRAFT (not the pristine template) becomes the writer's base:
        create_code_writer receives template_code=draft, embed_kind="draft",
        template_file="" (the EOW fingerprint). Today the arm requires the
        last_writer_template match, which cannot hold on a rerun."""
        job = _make_job()
        tpl_dir = tmp_path / "templates"
        tpl_dir.mkdir(parents=True)
        (tpl_dir / TEMPLATE_NAME).write_text(TEMPLATE_BYTES, encoding="utf-8")
        draft = tmp_path / "workspace" / SLUG / "scraper_draft.py"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(DRAFT_BYTES, encoding="utf-8")

        captured = {}

        def _fake_builder(merged):
            captured["merged"] = merged
            return []

        def _fake_agent(**kwargs):
            captured.update(kwargs)
            raise _Sentinel

        monkeypatch.setattr(g, "build_code_writer_message", _fake_builder)
        monkeypatch.setattr(g, "create_code_writer", _fake_agent)

        from django.test.utils import override_settings

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            with pytest.raises(_Sentinel):
                g._invoke_code_writer(self._lane3_writer_state(job), {})

        assert captured["template_code"] == DRAFT_BYTES, (
            "EOW must hand the writer the lane-3 DRAFT as its base — the "
            "pristine template is not the edit base on a patch cycle"
        )
        assert captured["embed_kind"] == "draft", (
            "_eow_active must be True on a lane-3 arm"
        )
        assert captured["template_file"] == "", (
            "an EOW cycle clears template_file (same fingerprint as the "
            "same-template fix cycles)"
        )

    def test_should_scaffold_refuses_over_parseable_lane3_draft(self, tmp_path):
        """_should_scaffold's third arm: never scaffold over a parseable
        lane-3 draft — the draft IS the edit base (last_writer_template
        being empty must not change that)."""
        draft = tmp_path / "workspace" / SLUG / "scraper_draft.py"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(DRAFT_BYTES, encoding="utf-8")
        assert g._should_scaffold(
            {"triage_lane": LANE_PATCH}, TEMPLATE_NAME, str(draft)
        ) is False, (
            "scaffolding over the lane-3 edit base destroys the very scraper "
            "the patch cycle is supposed to refine"
        )

    def test_unparseable_draft_still_scaffolds(self, tmp_path):
        """Safety valve: an UNPARSEABLE lane-3 draft (e.g. a corrupt FM
        restore) must still scaffold — the writer never starts from garbage."""
        draft = tmp_path / "workspace" / SLUG / "scraper_draft.py"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text("def broken(:\n    this is not python\n", encoding="utf-8")
        assert g._should_scaffold(
            {"triage_lane": LANE_PATCH}, TEMPLATE_NAME, str(draft)
        ) is True


# ─────────────────── TestRepairPolicy: the patch gate ───────────────────────


class TestRepairPolicy:
    def test_policy_patch_when_lane3_and_remediation_present(self):
        """Lane 3 + tester remediation targeting mapping/scraper → 'patch',
        even though eow_active is False (the lane-3 arm IS the EOW base —
        the policy must not demand the same-template fingerprint a rerun
        cannot have)."""
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation={"target": "mapping"}, triage_patch=True,
        ) == "patch"
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation={"target": " Scraper "}, triage_patch=True,
        ) == "patch", "target matching stays case-insensitive/trimmed"
        # Defensive truth table: a strategy target is NOT patch-shaped even
        # on lane 3 (strategy cycles pivot before the writer).
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation={"target": "strategy"}, triage_patch=True,
        ) == "legacy"

    def test_policy_patch_when_lane3_feedback_only(self):
        """A5's RED chain end-to-end at the policy level: an instruction-only
        lane-3 rerun runs tester-first → test_report present in writer state
        with feedback_for_writer → w24_fix True → policy 'patch' (remediation
        dict absent — feedback alone arms the patch)."""
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation=None,
            feedback_for_writer=INSTRUCTION,
            triage_patch=True,
        ) == "patch"
        # And a lane-3 stamp with NEITHER remediation NOR feedback stays
        # legacy (no signal → nothing to patch from).
        assert g._derive_repair_policy(
            w24_fix=False, eow_active=False,
            remediation=None, feedback_for_writer="",
            triage_patch=True,
        ) == "legacy"

    def test_writer_repair_policy_off_forces_legacy_even_on_lane3(self, monkeypatch):
        """Rollback supreme: WRITER_REPAIR_POLICY=off (case-insensitive)
        forces legacy EVERYWHERE — the lane-3 arm never outranks the kill
        switch."""
        monkeypatch.setenv("WRITER_REPAIR_POLICY", "off")
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation={"target": "mapping"}, triage_patch=True,
        ) == "legacy"
        monkeypatch.setenv("WRITER_REPAIR_POLICY", "OFF")
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation={"target": "mapping"}, triage_patch=True,
        ) == "legacy"
        monkeypatch.delenv("WRITER_REPAIR_POLICY", raising=False)
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False,
            remediation={"target": "mapping"}, triage_patch=True,
        ) == "patch"

    def test_policy_legacy_without_lane3(self):
        """Byte-compat: every non-triage caller (triage_patch defaults False,
        or passed False explicitly) keeps wave-70's truth table EXACTLY —
        the existing test_wave70_repair_policy_gate.py suite must keep
        passing untouched."""
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=True, remediation={"target": "scraper"},
            triage_patch=False,
        ) == "patch", "wave-70 shape unchanged (fix + EOW + target)"
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False, remediation={"target": "scraper"},
        ) == "legacy", "default kwarg must be False (no lane-3 stamp)"
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=False, remediation={"target": "scraper"},
            triage_patch=False,
        ) == "legacy"
        assert g._derive_repair_policy(
            w24_fix=False, eow_active=True, remediation={"target": "scraper"},
        ) == "legacy", "first-draft windows keep zero guard"
        assert g._derive_repair_policy(
            w24_fix=True, eow_active=True, remediation=None,
        ) == "legacy", "missing remediation stays legacy without lane 3"


# ──────────────── TestEscalation: A4 gate + router wiring ───────────────────


class TestEscalation:
    def test_lane3_tester_exhaustion_escalates_to_lane4(
        self, monkeypatch, tmp_path
    ):
        """A4: lane-3 tester exhaustion (bounded failure at
        MAX_TEST_RETRIES=2) is an APPROVAL gate, not a silent mint:
        WAITING_APPROVAL + a pending TYPE_TRIAGE_ESCALATION Approval row;
        NO lane-4 job is created and nothing is dispatched until a human
        approves. (Stream B's _maybe_escalate_lane already implements the
        LANE_PATCH gate — this test pins the A4 shape it must keep.)"""
        from django.test.utils import override_settings

        from scraper import models
        from scraper.models import Approval
        import scraper.tasks as tasks_mod

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        job = _make_job(
            status=models.ScrapeJob.STATUS_FAILED,
            triage_lane=LANE_PATCH,
            error_message=(
                "cascade exhausted 2/2: tester FAIL on both cycles "
                f"({INSTRUCTION})"
            ),
        )
        dispatch_calls = []

        def _dispatch_spy(job_id, **kwargs):
            dispatch_calls.append(job_id)

        before = models.ScrapeJob.objects.count()
        with patch.object(tasks_mod, "dispatch_scrape_job", _dispatch_spy):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._maybe_escalate_lane(job)

        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_WAITING_APPROVAL, (
            "the FAILED lane-3 row parks WAITING_APPROVAL at the gate"
        )
        assert Approval.objects.filter(
            job=job,
            approval_type=Approval.TYPE_TRIAGE_ESCALATION,
            status=Approval.STATUS_PENDING,
        ).exists(), "a pending triage-escalation Approval authorizes the spend"
        assert models.ScrapeJob.objects.count() == before, (
            "no lane-4 row until the human approves"
        )
        assert not dispatch_calls, "nothing is dispatched behind the gate"

    def test_router_lane3_dispatches_with_triage_lane(self, monkeypatch):
        """The wave-79 placeholder dies: _route_job_lane's lane-3 arm
        dispatches the graph WITH triage_lane='3_patch' (the stamp is what
        arms setup_workspace's restore, the A5 override, the ladder arm and
        the EOW base downstream)."""
        import scraper.tasks as tasks_mod

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        job = _make_job(triage_lane=LANE_PATCH)
        captured = {}

        def _fake_graph_run(j, rescrape=False, force_full=False, **kwargs):
            captured["job"] = j
            captured["rescrape"] = rescrape
            captured["force_full"] = force_full
            captured["kwargs"] = kwargs

        with patch.object(tasks_mod, "_run_graph_job", _fake_graph_run):
            tasks_mod._route_job_lane(job)

        assert captured["job"].pk == job.pk
        assert captured["kwargs"].get("triage_lane") == LANE_PATCH, (
            "the lane-3 router arm must thread triage_lane='3_patch' into "
            "_run_graph_job (the placeholder 'running selective' arm is dead)"
        )


class TestTesterRequirementsInjection:
    """RATIFIED D4 (Guardian, 12-03): the lane-3 live chain needs the tester
    to SEE the fix instruction. The plan §8 e2e expects tester-FAIL →
    [REPAIR] policy=patch on an instruction-only rerun, but
    build_code_tester_message never injects user notes (A2 class again) —
    a conforming prior output would tester-PASS and the writer would never
    run. Fix: prepend _user_requirements_section(state) in the tester
    message ONLY when triage_lane == "3_patch" (untriaged runs byte-identical,
    MUST-NOT respected). RED until the injection lands."""

    def test_lane3_tester_message_carries_user_notes(self):
        from langchain_core.messages import HumanMessage  # noqa: F401
        from agents.subagents import build_code_tester_message

        state = {
            "site_slug": "books-toscrape-com",
            "input_mode": "url_list",
            "user_notes": "prices must keep the currency symbol",
            "triage_lane": "3_patch",
        }
        (msg,) = build_code_tester_message(state)
        assert "User notes: prices must keep the currency symbol" in msg.content

    def test_untriaged_tester_message_stays_note_free(self):
        from agents.subagents import build_code_tester_message

        base = {
            "site_slug": "books-toscrape-com",
            "input_mode": "url_list",
            "user_notes": "prices must keep the currency symbol",
        }
        # empty lane + absent lane: byte-compat with today (no injection)
        for state in (dict(base, triage_lane=""), dict(base)):
            (msg,) = build_code_tester_message(state)
            assert "User notes:" not in msg.content



class TestLayer1PromptEscape:
    """LIVE-CAUGHT defect (job 743, 12-03): _LAYER1_PROMPT embeds a literal
    JSON example {"lane": <2|3|4|5>, ...} and run_layer1_triage calls
    _LAYER1_PROMPT.format(context=...) — str.format treats the example as a
    replacement field → KeyError('"lane") on EVERY real call → permanent
    degraded fallback to lane 4 (stream-B tests masked it by mocking
    run_layer1_triage itself; the .format never ran in any test). RED until
    the example braces are escaped / the template is format-safe."""

    def test_prompt_format_survives_its_own_example(self):
        from scraper.triage import _LAYER1_PROMPT

        rendered = _LAYER1_PROMPT.format(context='{"k": "v"}')
        assert '"lane"' in rendered, (
            "the JSON example must survive .format intact — an unescaped "
            'brace turns {"lane": ...} into a replacement field and every '
            "layer-1 call degrades to lane 4"
        )
        assert "{context}" not in rendered

    def test_run_layer1_triage_stamps_the_llm_lane(self, monkeypatch):
        """Happy path: a parseable layer-1 reply must stamp the REPLY's lane,
        not the degraded fallback (job 743 showed lane 4 for an obvious
        lane-3 shape because the KeyError fired before the reply was read)."""
        import agents.llm as llm_mod
        import scraper.triage as triage_mod

        captured = {}

        class _Reply:
            content = '{"lane": 3, "rationale": "instruction-only fix shape"}'

        class _StubLLM:
            def invoke(self, prompt):
                captured["prompt"] = prompt
                return _Reply()

        monkeypatch.setattr(llm_mod, "get_small_llm", lambda *a, **k: _StubLLM())
        monkeypatch.setattr(triage_mod, "write_triage_decision", lambda *a, **k: None)
        monkeypatch.setattr(
            triage_mod, "publish_triage_decision_fm", lambda *a, **k: None
        )
        job = _make_job(notes="prices must keep the currency symbol")

        lane = triage_mod.run_layer1_triage(job)
        assert lane == triage_mod.LANE_PATCH, (
            "the layer-1 reply said lane 3; a degraded KeyError means the "
            "prompt template blew up on its own JSON example"
        )
        job.refresh_from_db()
        assert job.triage_lane == triage_mod.LANE_PATCH
        assert captured["prompt"] and '"lane"' in captured["prompt"]



class TestLane3VerdictVeto:
    """LIVE-CAUGHT second blocker (job 744, 12-03): D4 got the tester to see
    the £ instruction and it returned NEEDS_FIXES 0.85 — but
    route_after_testing's wave-66 ground-truth override (≥1 real items →
    'field_confirmation') bypassed the fix cycle: run_execution + cleanup,
    writer NEVER ran, md5 unchanged, £ unmet. In a lane-3 patch run the
    tester verdict IS the user's fix instruction — it must stand. Byte-compat
    guard: untriaged runs keep today's override exactly (MUST-NOT)."""

    def _needs_fixes_report(self, items=3):
        return {
            "overall_assessment": "NEEDS_FIXES",
            "confidence_score": 0.85,
            "ready_for_execution": False,
            "issues": [
                {"issue_type": "HIGH",
                 "description": "price values dropped the currency symbol",
                 "field": "price"},
            ],
            "results": {"successful_extractions": items},
            "phases_tested": {"phase1_discovery": False, "phase2_extraction": True},
            "sample_products": [
                {"title": f"Book {i}", "price": 40.0 + i,
                 "availability": "in_stock",
                 "url": f"https://books.toscrape.com/catalogue/p{i}"}
                for i in range(items)
            ],
        }

    def _state(self, lane):
        return {
            "job_id": 0,
            "site_slug": "books-toscrape-com",
            "page_type": "product",
            "input_mode": "url_list",
            "content_type_config": {"content_type": "product",
                                    "output_key": "products"},
            "test_report": self._needs_fixes_report(),
            "test_retry_count": 0,
            "triage_lane": lane,
        }

    def _rat(self):
        import importlib

        return importlib.import_module("agents.nodes.route_after_testing")

    def test_lane3_tester_verdict_stands_over_ground_truth(self, monkeypatch):
        seen = []

        def _spy(state, action, reason):
            seen.append((action, reason))

        monkeypatch.setattr(self._rat(), "_log_cascade", _spy)
        dest = self._rat().route_after_testing(self._state("3_patch"))
        assert dest != "field_confirmation", (
            "lane-3 patch run: the tester verdict (carrying the user's fix "
            "instruction) must not be overridden by the ground-truth "
            "≥1-real-items arm — the writer cycle must run"
        )
        assert any("lane-3" in (r or "") or "lane 3" in (r or "")
                   for _, r in seen), "the veto must be on the record"

    def test_untriaged_override_byte_compat(self, monkeypatch):
        monkeypatch.setattr(
            self._rat(), "_log_cascade", lambda *a, **k: None
        )
        dest = self._rat().route_after_testing(self._state(""))
        assert dest == "field_confirmation", (
            "untriaged runs keep today's ground-truth override exactly"
        )



class TestPriceGateSymbolKeep:
    """LIVE-CAUGHT third blocker (job 745, 12-03): the lane-3 chain worked —
    Layer-1 3_patch, authority override, draft restore, D4 tester NEEDS_FIXES,
    D5 lane3-verdict-veto, EOW edit-over-write, writer emitted "£51.77"
    strings, re-test — but finalize's [wave-55 R6b] PRICE-GATE repaired the
    symbol strings back to numbers, so the SHIPPED output still lacks £ and
    the run stamps [CURRENCY-MISSING]. The user's explicit instruction must
    beat the deterministic normalizer: when the job's notes/field guidance
    ask for symbol retention, the repair arm keeps the string. Byte-compat:
    jobs without such an instruction repair exactly as before."""

    def _rows(self):
        return [
            {"title": "Tipping the Velvet", "price": "£53.74",
             "availability": "in_stock"},
            {"title": "A Light in the Attic", "price": "£51.77",
             "availability": "in_stock"},
        ]

    def test_gate_keeps_symbol_strings_when_instructed(self):
        from scraper.tasks import _gate_output_rows

        kept, notes, changed = _gate_output_rows(
            self._rows(), keep_price_symbols=True
        )
        assert len(kept) == 2
        assert kept[0]["price"] == "£53.74", (
            "the user's symbol-retention instruction must beat the "
            "string→number repair arm"
        )
        assert any("symbol" in n.lower() for n in notes), (
            "the kept-by-instruction outcome must be on the record"
        )

    def test_gate_repairs_uninstructed_byte_compat(self):
        from scraper.tasks import _gate_output_rows

        rows = self._rows()
        kept, notes, changed = _gate_output_rows(rows)
        assert kept[0]["price"] == 53.74
        assert changed is True
        assert any("[PRICE-GATE]" in n and "repaired" in n for n in notes)

    def test_user_wants_price_symbols_detector(self):
        from scraper.tasks import _user_wants_price_symbols

        class _J:
            notes = "The price drops the currency symbol — fix it: keep £53.74."
            field_notes = {"title": "keep exact title casing"}

        assert _user_wants_price_symbols(_J()) is True

        class _J2:
            notes = "also grab the rating"
            field_notes = {"title": "keep exact title casing"}

        assert _user_wants_price_symbols(_J2()) is False



def _session_rows(job_id, contains=None):
    from scraper import models

    qs = models.SessionLog.objects.filter(job_id=job_id)
    if contains:
        qs = qs.filter(content__contains=contains)
    return list(qs)


class TestObserveModeInert:
    """LIVE-CAUGHT (job 759, 12-03): RERUN_TRIAGE=observe STAMPED the row
    (triage_lane=2_reextract), wrote the decision artifact AND dispatched the
    lane-2 executor — A3 says observe = decisions logged as
    "[TRIAGE-OBSERVE] would run ..." but NEVER stamped and the run takes
    today's path. The router and run_layer1_triage never implemented it.
    RED until observe is log-only."""

    def test_observe_never_stamps_or_artifacts(self, monkeypatch):
        import agents.llm as llm_mod
        import scraper.triage as triage_mod

        class _Reply:
            content = '{"lane": 2, "rationale": "would re-extract"}'

        class _StubLLM:
            def invoke(self, prompt):
                return _Reply()

        monkeypatch.setenv("RERUN_TRIAGE", "observe")
        monkeypatch.setattr(llm_mod, "get_small_llm", lambda *a, **k: _StubLLM())
        artifact_calls = []
        monkeypatch.setattr(
            triage_mod, "write_triage_decision",
            lambda *a, **k: artifact_calls.append("write"),
        )
        monkeypatch.setattr(
            triage_mod, "publish_triage_decision_fm",
            lambda *a, **k: artifact_calls.append("publish"),
        )
        job = _make_job(notes="prices must keep the currency symbol")

        lane = triage_mod.run_layer1_triage(job)
        assert lane == "", "observe returns no lane (never stamped)"
        job.refresh_from_db()
        assert (job.triage_lane or "") == "", "the row is NEVER stamped"
        assert artifact_calls == [], "no decision artifact under observe"
        rows = _session_rows(job.id)
        assert any("[TRIAGE-OBSERVE]" in r.content for r in rows), (
            "the would-run decision is still audited, logged-only"
        )
        assert not any(
            r.content.startswith("[TRIAGE]") for r in rows
        ), "no decisive [TRIAGE] stamp row under observe"

    def test_observe_router_takes_today_path(self, monkeypatch):
        import agents.llm as llm_mod
        import scraper.tasks as tasks_mod

        class _Reply:
            content = '{"lane": 2, "rationale": "would re-extract"}'

        class _StubLLM:
            def invoke(self, prompt):
                return _Reply()

        monkeypatch.setenv("RERUN_TRIAGE", "observe")
        monkeypatch.setattr(llm_mod, "get_small_llm", lambda *a, **k: _StubLLM())
        graph_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_graph_job",
            lambda job, **k: graph_calls.append(job.id),
        )
        reextract_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_reextract_job",
            lambda job: reextract_calls.append(job.id),
        )
        parent = _make_job(
            status="completed",
            output_file="scrapers/books-toscrape-com/output_x.json",
            product_count=3,
        )
        job = _make_job(parent_job_id=parent.id,
                        notes="prices must keep the currency symbol")
        tasks_mod._route_job_lane(job, rescrape=True)
        job.refresh_from_db()
        assert (job.triage_lane or "") == ""
        assert graph_calls == [job.id], (
            "observe dispatches today's graph path — never a lane executor"
        )
        assert reextract_calls == []



if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
