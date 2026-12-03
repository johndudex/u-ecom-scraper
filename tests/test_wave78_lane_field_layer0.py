"""Wave 78: the flat ``triage_lane`` field + /jobs/ badge + Layer 0 classifier.

Context (plan §5 + AMENDMENTS A1/A3/A13): a re-run whose only change is a
schema EDIT (drop / reorder / alias-rename a field chip) must not pay a full
agent pipeline — a deterministic Layer 0 classifies it lane ``1_project``
(PROJECT-ONLY re-projection) synchronously in ``job_restart`` BEFORE the row
is created. Lanes 2-5 are decided later (wave 79 Layer 1); this wave only
lands the column, the classifier, the kill switch and the badge.

Authoritative amendment mechanics pinned here:

- **A3** ``RERUN_TRIAGE`` default **"on"** at merge (supersedes the plan
  body's §1.6 default-off). Deterministic FIX-SHAPED gate runs before ANY
  triage: ``(notes != prior.notes) OR fields changed OR nav changed OR
  field_notes changed`` — else the lane stays ``""`` and NOTHING extra runs
  (no LLM, no SessionLog, no artifact): a plain re-run under mode=on is
  byte-identical to today. Layer 0 requires a PROPER diff — IDENTICAL
  schema → ``(None, ...)``, no lane.
- **A13** MIXED delta (a declared-unavailable chip PLUS a real addition):
  the unavailable chip is EXCLUDED from the lane math (it is an honest
  reply, not work) and the REMAINING delta decides — a real addition still
  escalates to Layer 1.
- **A1** every decision lands as ``workspace/{slug}/triage_decision.json``
  with SEPARATE ``removed`` vs ``unavailable`` schema-diff keys +
  ``source_job`` lineage info (Layer 0 stamps it right after job create).
- **A12** the badge is hidden for untriaged rows — the default UI is
  unchanged.

RED-FIRST NOTE: this file is written BEFORE the implementation.
``scraper.triage`` does not exist (ModuleNotFoundError), the model has no
``triage_lane`` column (TypeError on create / AttributeError on read), no
migration 0059 exists, and the badge span is absent from job_list.html.
That is the point. The byte-compat guards (off-mode no-op, untriaged badge
hidden) must pass BEFORE the wave too — and keep passing after.

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave78_lane_field_layer0.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes)
════════════════════════════════════════════════════════════════════════════

1. MODIFY webapp/scraper/models.py — ScrapeJob lane constants + column::

       LANE_PROJECT = "1_project"      # re-project prior output; no pipeline
       LANE_REEXTRACT = "2_reextract"  # run existing scraper + projection
       LANE_PATCH = "3_patch"          # tester-first patch cycle (wave 81)
       LANE_SELECTIVE = "4_selective"  # today's selective rescrape diff
       LANE_FULL = "5_full"            # force_full wipe + regenerate
       LANE_CHOICES = [
           (LANE_PROJECT, "Project-Only"),
           (LANE_REEXTRACT, "Re-Extract"),
           (LANE_PATCH, "Patch"),
           (LANE_SELECTIVE, "Selective"),
           (LANE_FULL, "Full Rebuild"),
       ]
       triage_lane = models.CharField(
           max_length=12, blank=True, default="", choices=LANE_CHOICES
       )

   (constants defined on the model; ``webapp/scraper/triage.py`` re-exports
   them. No rationale column — rationale lives in SessionLog, the audit
   model.)

2. CREATE webapp/scraper/migrations/0059_scrapejob_triage_lane.py — pattern
   0055_scrapejob_fields_unavailable.py: AddField model_name="scrapejob",
   name="triage_lane", dependencies [("scraper", "0058_mcptoken_enabled_skills")].

3. CREATE webapp/scraper/triage.py (pure module; Django imports ONLY inside
   functions)::

       RERUN_TRIAGE_ENV = "RERUN_TRIAGE"

       def triage_mode() -> str:
           # 'off' | 'observe' | 'on'; DEFAULT 'on' (A3); any other value
           # degrades to 'on'. Reads os.environ AT CALL TIME (never cached —
           # ops flips it without a redeploy).
           ...

       def classify_schema_diff(prior_resolved, prior_mapping, new_chips,
                                fields_unavailable=()):
           # PURE: no Django, no I/O, no LLM. Returns (lane, reason).
           #
           # Resolve each new chip (in order) via: verbatim membership in
           # prior_resolved -> src.field_mapping.alias_lookup -> the chip's
           # target in prior_mapping. Lane 1_project iff EVERY resolved chip
           # lands inside set(prior_resolved) (removal / reorder /
           # alias-rename only). Identical schema -> (None, "identical").
           # Any added or unresolvable chip -> (None, reason naming it).
           # Empty prior_resolved -> (None, "no-prior").
           # A chip in fields_unavailable is EXCLUDED from the lane math
           # (A13): if it is the ONLY delta -> ("1_project",
           # "unavailable-sole-delta") (the honest-reply short-circuit —
           # lane-1 execution stamps it and runs nothing); if a real delta
           # remains beside it -> (None, escalate).
           ...

       def restart_changed_vs_prior(old_job, *, notes, target_fields,
                                    field_notes, search_criteria,
                                    search_url) -> bool:
           # A3 fix-shaped gate: True iff ANY of notes / target_fields /
           # field_notes / search_criteria / search_url differ from the old
           # row (the values job_restart is about to persist).
           ...

       def layer0_lane_for_restart(old_job, new_chips) -> tuple[str | None, str]:
           # Prior resolved = old_job.field_mapping["resolved_fields"]
           # fallback old_job.target_fields; unavailable =
           # old_job.fields_unavailable; calls the pure classifier.
           ...

       def log_triage(job, layer, lane, rationale, *, observe=False) -> None:
           # One SessionLog row via lazy agents.graph._log_event_row:
           # agent='triage', content '[TRIAGE] layer=N lane=X rationale=...'
           # (observe=True prefixes '[TRIAGE-OBSERVE] would run ...'). Never
           # raises.
           ...

       def write_triage_decision(job, decision) -> None:
           # A1: workspace/{slug}/triage_decision.json (slug via lazy
           # _generate_slug). Keys: lane, layer, rationale, schema_diff
           # {added, removed, renamed, unavailable} (SEPARATE keys — a
           # removed-by-user field is never conflated with a declared-
           # unavailable one), source_job {id, why: lineage|
           # newest-completed}, coverage, fields_unavailable_cited, model
           # (None at Layer 0 — deterministic), input_digests, ts.
           ...

4. MODIFY webapp/scraper/views.py ``job_restart`` — after the wave-40 T5
   gate (~813), before ``ScrapeJob.objects.create`` (~815), when the old
   row is restartable:

       mode = triage_mode()
       _lane, _why = "", ""
       if mode != "off" and restart_changed_vs_prior(job, notes=..., ...):
           lane_val, reason = layer0_lane_for_restart(job, _tf)
           if lane_val:
               if mode == "on":
                   _lane = lane_val
                   log_triage(new-after-create or pre-create id, 0, lane_val, reason)
               else:  # observe
                   log_triage(..., observe=True)
       # create(..., triage_lane=_lane); on stamp → write_triage_decision(new_job, {...})

   ``off`` → nothing at all (byte-identical). Layer 0 stamps
   triage_decision.json right after job create (A1).

5. MODIFY webapp/scraper/templates/scraper/job_list.html — after the
   wave-72 ``na-badge`` span (~77)::

       {% if job.triage_lane %}
       <span class="status-badge" title="Triage lane">{{ job.get_triage_lane_display }}</span>
       {% endif %}

MUST-NOT (plan §5 + brief): no Layer 1 / lane executors (wave 79+); no new
tables (one char column + migration 0059 ONLY); no changes to
check_tracker semantics; no new env vars beyond RERUN_TRIAGE; do not
modify existing tests; lane 2-5 values are CHOICES only this wave.
════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]

MODELS_PY = os.path.join(ROOT, "webapp", "scraper", "models.py")
MIGRATIONS_DIR = os.path.join(ROOT, "webapp", "scraper", "migrations")
MIGRATION_0059 = os.path.join(MIGRATIONS_DIR, "0059_scrapejob_triage_lane.py")
JOB_LIST_HTML = os.path.join(
    ROOT, "webapp", "scraper", "templates", "scraper", "job_list.html"
)

LANE_PROJECT = "1_project"

URL = "https://w78-layer0.example/products"
SLUG = "w78-layer0-example"

# Prior contract used across the classifier cases (resolved/canonical names).
PRIOR_RESOLVED = ["title", "price", "currency", "availability"]


def _classify(prior_resolved, prior_mapping, new_chips, fields_unavailable=()):
    """Lazy import — scraper.triage does not exist yet (RED-first)."""
    from scraper.triage import classify_schema_diff

    return classify_schema_diff(
        prior_resolved, prior_mapping, new_chips,
        fields_unavailable=fields_unavailable,
    )


def _triage_mode(monkeypatch, value):
    import scraper.triage as triage_mod

    if value is None:
        monkeypatch.delenv("RERUN_TRIAGE", raising=False)
    else:
        monkeypatch.setenv("RERUN_TRIAGE", value)
    return triage_mod


def _completed_job(user, **extra):
    from scraper import models

    kw = dict(
        url=URL,
        user=user,
        status=models.ScrapeJob.STATUS_COMPLETED,
        # list_page keeps the restart url-list gate clear (wave-40 T5)
        input_mode="list_page",
        target_fields=["title", "price", "currency"],
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _restart(client, job, data):
    """AJAX restart (the intake rerun box's contract) → the new job id."""
    from django.urls import reverse

    with patch("scraper.tasks.dispatch_scrape_job"):
        res = client.post(
            reverse("job_restart", args=[job.id]),
            data,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
    assert res.status_code == 200, res.content
    return res.json()["job_id"]


def _session_rows(job_id):
    from scraper import models

    return list(models.SessionLog.objects.filter(job_id=job_id))


@pytest.fixture
def client_factory(db):
    """(client, user) with a force-logged-in owner — the tests/ suite has no
    webapp/conftest superuser autologin, so each file owns its auth."""
    from django.contrib.auth.models import User
    from django.test import Client

    user = User.objects.create_user("w78alice", password="x")
    client = Client()
    client.force_login(user)
    return client, user


# ───────────────────────── Layer 0 pure classifier ──────────────────────────


class TestLayer0Classifier:
    """Pure: no Django, no I/O, no LLM (plan §1.2)."""

    def test_removal_only_is_lane1(self):
        lane, why = _classify(PRIOR_RESOLVED, None, ["title", "price"])
        assert lane == LANE_PROJECT, "drop-only schema edits are project-only"
        assert isinstance(why, str) and why

    def test_reorder_only_is_lane1(self):
        lane, _ = _classify(
            PRIOR_RESOLVED, None,
            ["availability", "price", "title", "currency"],
        )
        assert lane == LANE_PROJECT, "pure reorder is project-only"

    def test_alias_rename_is_lane1(self):
        # chip "cost" resolves via the deterministic alias table onto the
        # prior resolved "price" — a rename, not an addition.
        lane, _ = _classify(PRIOR_RESOLVED, None, ["title", "cost"])
        assert lane == LANE_PROJECT, "alias-rename onto a prior field is lane 1"

    def test_alias_rename_via_prior_mapping_is_lane1(self):
        # Same shape but the chip→target pair comes from the persisted prior
        # mapping blob, not the global alias table.
        prior_mapping = {"rrp": {"target": "price", "source": "alias"}}
        lane, _ = _classify(PRIOR_RESOLVED, prior_mapping, ["rrp", "title"])
        assert lane == LANE_PROJECT

    def test_subset_with_no_additions_is_lane1(self):
        # reorder + removal + alias-rename combined — still a strict subset.
        lane, _ = _classify(PRIOR_RESOLVED, None, ["currency", "cost", "title"])
        assert lane == LANE_PROJECT

    def test_identical_schema_returns_none(self):
        """A3: IDENTICAL schema → (None, ...) — no lane, nothing runs."""
        lane, why = _classify(PRIOR_RESOLVED, None, list(PRIOR_RESOLVED))
        assert lane is None, "identical schema must not stamp any lane"
        assert isinstance(why, str) and why

    def test_added_field_escalates_to_layer1(self):
        lane, why = _classify(PRIOR_RESOLVED, None, ["title", "price", "rating"])
        assert lane is None, "a genuinely new field is Layer 1's call, not Layer 0's"
        assert "rating" in why, "the reason must name the added chip"

    def test_unknown_chip_escalates_to_layer1(self):
        # Not in the prior set, not an alias, not in the prior mapping —
        # deterministically unresolvable → Layer 1.
        lane, why = _classify(PRIOR_RESOLVED, None, ["title", "colore"])
        assert lane is None
        assert "colore" in why

    def test_no_prior_resolved_escalates(self):
        lane, _ = _classify([], None, ["title"])
        assert lane is None, "no prior resolved contract → nothing to project"

    def test_unavailable_field_short_circuits_to_honest_reply(self):
        """The user directive: a declared-unavailable field deserves an
        immediate honest reply, not a run. Sole delta = an unavailable chip
        → lane 1 with the honest-reply reason (execution stamps the field
        into the new job's fields_unavailable and runs nothing)."""
        new_chips = list(PRIOR_RESOLVED) + ["rating"]
        lane, why = _classify(
            PRIOR_RESOLVED, None, new_chips, fields_unavailable=["rating"]
        )
        assert lane == LANE_PROJECT
        assert "unavailable" in why

    def test_mixed_delta_excludes_unavailable_and_escalates_rest(self):
        """A13: unavailable chip + a REAL addition — the unavailable chip is
        excluded from the lane math and the remaining real addition still
        escalates to Layer 1."""
        new_chips = list(PRIOR_RESOLVED) + ["rating", "isbn"]
        lane, why = _classify(
            PRIOR_RESOLVED, None, new_chips, fields_unavailable=["rating"]
        )
        assert lane is None, "a real addition beside an unavailable chip escalates"
        assert "isbn" in why

    def test_unavailable_plus_removal_is_lane1(self):
        """A13 corollary: unavailable chip + removals only — after excluding
        the unavailable chip the remainder is a strict subset → lane 1 (the
        executor will stamp the unavailable field AND drop the removed
        ones)."""
        lane, _ = _classify(
            PRIOR_RESOLVED, None,
            ["title", "price", "rating"],  # currency+availability dropped
            fields_unavailable=["rating"],
        )
        assert lane == LANE_PROJECT


# ───────────────────────────── kill switch (A3) ─────────────────────────────


class TestKillSwitch:
    def test_triage_mode_defaults_on(self, monkeypatch):
        """A3: default 'on' at merge (supersedes the plan body's §1.6
        default-off). Unset env → 'on'; unknown values degrade to 'on'."""
        triage_mod = _triage_mode(monkeypatch, None)
        assert triage_mod.triage_mode() == "on"
        triage_mod = _triage_mode(monkeypatch, "bogus")
        assert triage_mod.triage_mode() == "on", "unknown value → the default"

    def test_triage_mode_reads_env_live(self, monkeypatch):
        """No caching: ops flips RERUN_TRIAGE without a redeploy."""
        triage_mod = _triage_mode(monkeypatch, "off")
        assert triage_mod.triage_mode() == "off"
        monkeypatch.setenv("RERUN_TRIAGE", "observe")
        assert triage_mod.triage_mode() == "observe"

    def test_off_mode_restart_writes_no_lane_and_no_log(
        self, client_factory, monkeypatch, tmp_path
    ):
        """The byte-identical guarantee: env off + a lane-1-shaped schema
        drop → lane stays '' and ZERO SessionLog rows exist for the new job
        (no LLM, no log, no stamp)."""
        from django.test.utils import override_settings

        from scraper import models

        _triage_mode(monkeypatch, "off")
        client, user = client_factory
        old = _completed_job(user)

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            new_id = _restart(client, old, {"target_fields": "title,price"})
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.triage_lane == "", "off mode must never stamp a lane"
        assert _session_rows(new_id) == [], "off mode must write no [TRIAGE] rows"

    def test_observe_mode_logs_but_does_not_stamp(
        self, client_factory, monkeypatch, tmp_path
    ):
        """observe: the decision is VISIBLE in the audit model ([TRIAGE-
        OBSERVE] would-run row) but the lane stays '' and execution is
        today's path."""
        from django.test.utils import override_settings

        from scraper import models

        _triage_mode(monkeypatch, "observe")
        client, user = client_factory
        old = _completed_job(user)

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            new_id = _restart(client, old, {"target_fields": "title,price"})
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.triage_lane == "", "observe never stamps"
        rows = _session_rows(new_id)
        assert len(rows) == 1, "observe writes exactly one audit row"
        assert "[TRIAGE-OBSERVE]" in rows[0].content
        assert LANE_PROJECT in rows[0].content, "the row names the lane it would run"

    def test_fix_shaped_gate_plain_no_change_rerun(
        self, client_factory, monkeypatch, tmp_path
    ):
        """A3 fix-shaped gate: under mode=on a PLAIN re-run (no prompt /
        fields / nav / field_notes change — the job-736 shape) produces NO
        lane, NO SessionLog row, NO triage artifact. Byte-identical."""
        from django.test.utils import override_settings

        from scraper import models

        _triage_mode(monkeypatch, "on")
        client, user = client_factory
        old = _completed_job(user)

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            new_id = _restart(client, old, {})  # nothing posted — nothing changed
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.triage_lane == ""
        assert _session_rows(new_id) == [], (
            "a no-change rerun must not even reach Layer 0 logging"
        )
        decision = tmp_path / "workspace" / SLUG / "triage_decision.json"
        assert not decision.exists(), "no triage artifact for a no-change rerun"


# ───────────────────────────── lane stamping ────────────────────────────────


class TestLaneStamping:
    def test_on_mode_stamps_lane1_on_restart(
        self, client_factory, monkeypatch, tmp_path
    ):
        """The core stamp: env on + drop a chip → new row carries
        triage_lane='1_project', one [TRIAGE] layer=0 SessionLog row, and
        the A1 triage_decision.json lands in the workspace with SEPARATE
        removed vs unavailable keys + source_job lineage."""
        from django.test.utils import override_settings

        from scraper import models

        _triage_mode(monkeypatch, "on")
        client, user = client_factory
        old = _completed_job(
            user,
            field_mapping={
                "mapping": {
                    "title": {"target": "title", "source": "verbatim"},
                    "price": {"target": "price", "source": "verbatim"},
                    "currency": {"target": "currency", "source": "verbatim"},
                },
                "resolved_fields": ["title", "price", "currency"],
                "content_hash": "w78hash",
                "warnings": [],
            },
        )

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            new_id = _restart(client, old, {"target_fields": "title,price"})
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.triage_lane == LANE_PROJECT
        rows = _session_rows(new_id)
        assert len(rows) == 1, "Layer 0 stamps exactly one audit row"
        assert "[TRIAGE]" in rows[0].content and "[TRIAGE-OBSERVE]" not in rows[0].content
        assert "layer=0" in rows[0].content
        assert LANE_PROJECT in rows[0].content

        # A1: the decision artifact, written to the workspace at stamp time.
        decision_path = tmp_path / "workspace" / SLUG / "triage_decision.json"
        assert decision_path.exists(), (
            "Layer 0 must stamp triage_decision.json right after job create"
        )
        dec = json.loads(decision_path.read_text(encoding="utf-8"))
        assert dec["lane"] == LANE_PROJECT
        assert dec["layer"] == 0
        diff = dec["schema_diff"]
        for key in ("added", "removed", "renamed", "unavailable"):
            assert key in diff, f"schema_diff.{key} missing (A1 separate keys)"
        assert diff["removed"] == ["currency"], "the dropped chip is 'removed'"
        assert diff["unavailable"] == [], "nothing was declared unavailable here"
        assert dec["source_job"]["id"] == old.id, "lineage binding (A2)"
        assert dec["source_job"]["why"] == "lineage"
        for key in ("coverage", "fields_unavailable_cited", "model",
                    "input_digests", "ts", "rationale"):
            assert key in dec, f"triage_decision.{key} missing (A1 schema)"

    def test_unavailable_sole_delta_stamps_lane1(
        self, client_factory, monkeypatch, tmp_path
    ):
        """Re-adding a field the prior run declared unavailable → lane 1
        (honest reply), and the decision artifact cites it in
        fields_unavailable_cited + schema_diff.unavailable."""
        from django.test.utils import override_settings

        from scraper import models

        _triage_mode(monkeypatch, "on")
        client, user = client_factory
        old = _completed_job(
            user,
            target_fields=["title", "price"],
            fields_unavailable=["rating"],
        )

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            new_id = _restart(
                client, old, {"target_fields": "title,price,rating"}
            )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.triage_lane == LANE_PROJECT, (
            "an unavailable-sole-delta rerun takes the honest-reply lane"
        )
        dec = json.loads(
            (tmp_path / "workspace" / SLUG / "triage_decision.json")
            .read_text(encoding="utf-8")
        )
        assert dec["schema_diff"]["unavailable"] == ["rating"]
        assert "rating" in dec["schema_diff"]["added"], (
            "the chip IS an addition vs the prior schema — the unavailable "
            "key records WHY it does not escalate"
        )
        assert dec["fields_unavailable_cited"] == ["rating"]

    def test_added_field_rerun_stamps_no_lane(
        self, client_factory, monkeypatch, tmp_path
    ):
        """A real addition escalates past Layer 0 — at restart time the row
        stays untriaged (Layer 1 runs in the celery task, wave 79); nothing
        is stamped here."""
        from django.test.utils import override_settings

        from scraper import models

        _triage_mode(monkeypatch, "on")
        client, user = client_factory
        old = _completed_job(user)

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            new_id = _restart(
                client, old, {"target_fields": "title,price,rating"}
            )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.triage_lane == "", "Layer 0 never stamps lanes 2-5"


# ─────────────────────────────── /jobs/ badge ───────────────────────────────


class TestBadge:
    def test_job_list_renders_lane_badge_for_stamped_row(self, client_factory):
        """A12: a triaged row shows its lane badge; hidden for untriaged."""
        from django.urls import reverse

        from scraper import models

        client, user = client_factory
        job = models.ScrapeJob.objects.create(
            url=URL,
            user=user,
            status=models.ScrapeJob.STATUS_COMPLETED,
            input_mode="list_page",
            triage_lane=LANE_PROJECT,
        )

        html = client.get(reverse("job_list")).content.decode("utf-8")
        assert 'title="Triage lane"' in html, (
            "the lane badge span (plan §5 template) must render"
        )
        assert job.get_triage_lane_display() in html

    def test_job_list_hides_badge_for_untriaged_row(self, client_factory):
        from django.urls import reverse

        from scraper import models

        client, user = client_factory
        models.ScrapeJob.objects.create(
            url=URL,
            user=user,
            status=models.ScrapeJob.STATUS_COMPLETED,
            input_mode="list_page",
            triage_lane="",
        )

        html = client.get(reverse("job_list")).content.decode("utf-8")
        assert 'title="Triage lane"' not in html, (
            "untriaged rows show no badge (default UI unchanged — A12)"
        )

    def test_job_list_template_declares_badge(self):
        """Template pin (wave-72 TestTemplatePins style): the badge span +
        display accessor are wired after the na-badge."""
        src = open(JOB_LIST_HTML, encoding="utf-8").read()
        assert "job.triage_lane" in src
        assert "job.get_triage_lane_display" in src
        # ordering: the lane badge lands AFTER the wave-72 na-badge block
        assert src.index("na-badge") < src.index("job.triage_lane")


# ─────────────────────────── migration / drift ──────────────────────────────


class TestMigration:
    def test_triage_lane_field_declared_on_model(self):
        src = open(MODELS_PY, encoding="utf-8").read()
        assert "triage_lane = models.CharField" in src
        assert "LANE_CHOICES" in src
        assert '"1_project"' in src and '"5_full"' in src

    def test_migration_0059_exists_adding_triage_lane(self):
        assert os.path.isfile(MIGRATION_0059), (
            "migration 0059_scrapejob_triage_lane.py must exist (pattern 0055)"
        )
        src = open(MIGRATION_0059, encoding="utf-8").read()
        assert 'model_name="scrapejob"' in src or "model_name='scrapejob'" in src
        assert 'name="triage_lane"' in src or "name='triage_lane'" in src
        assert "0058" in src, "dependency on the current head 0058"
        assert "max_length=12" in src

    def test_no_migration_drift_on_triage_lane(self):
        """The drift guard: exactly ONE migration touches triage_lane — no
        later makemigrations run may produce a second one."""
        # [AUTHORIZED EDIT 2026-12-03 wave-86] detection tightened from a
        # bare "triage_lane" substring (which false-positived on 0060's
        # DEPENDENCY name "0059_scrapejob_triage_lane" — a reference, not a
        # field definition) to the actual AddField/CreateModel field
        # declaration, matching the pin's own intent.
        touched = []
        for name in sorted(os.listdir(MIGRATIONS_DIR)):
            if not name.endswith(".py") or name == "__init__.py":
                continue
            path = os.path.join(MIGRATIONS_DIR, name)
            src = open(path, encoding="utf-8").read()
            if 'name="triage_lane"' in src or "name='triage_lane'" in src:
                touched.append(name)
        assert touched == ["0059_scrapejob_triage_lane.py"], (
            "triage_lane must be added by exactly one migration, got: %s" % touched
        )


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
