"""Wave 79: Layer 1 triage call + lane router + lane 1 executor + escalation.

Context (plan §6 + AMENDMENTS A1/A2/A4/A6/A8/A9/A12): after Layer 0 (wave
78) leaves a fix-shaped re-run untriaged, ONE cheap small-model call inside
the celery task (pre-graph, never the view, never a graph node) picks lanes
2-5; lane ``1_project`` executes for real (re-project the prior output
through the new schema — zero pipeline, zero browser, ZERO LLM); every
bounded failure escalates as a NEW job row (silent 1→2 / 2→3; 3→4 / 4→5
are APPROVAL gates per A4).

Amendment mechanics pinned here:

- **A6** lane 1 is LLM-free MECHANICALLY: resolution via
  ``src.field_mapping.resolve_mapping(..., llm_fn=None)`` (alias → fuzzy →
  verbatim) or computed directly from the prior mapping blob — never
  ``tasks._resolve_field_mapping`` (which may invoke the LLM adapter).
  Pinned by monkeypatching BOTH LLM client factories to raising spies.
- **A8** lane executors reuse the FULL finalize tail (extracted from
  ``_finalize_job`` into ``_finalize_job_tail``): wave-55 conditional-write
  discipline means a CANCELLED row is never resurrected; the Site ground-
  truth block, honest count, ``completed_at`` and step-close all run. All
  triage artifact I/O goes through ``src.artifacts`` (FM), never the local
  mirror — FM wins when they diverge (pinned in TestLayer1Context).
- **A9** lane executors stamp ``started_at`` at entry.
- **A1** lane-1 execution publishes ``triage_decision.json`` to FM
  ``scrapers/{slug}/analysis/`` with the exact decision schema (separate
  removed vs unavailable keys, source_job lineage, coverage, digests).
- **A2** ``_source_job(job)`` lineage binding: parent_job first when
  COMPLETED with output_file; logged lineage-miss fallback; never plain
  newest-wins for triage-stamped runs.
- **A4** escalation into full-workflow spend is an approval gate:
  ``INTERRUPT_TO_APPROVAL_TYPE["triage_escalation"]`` +
  ``Approval.TYPE_TRIAGE_ESCALATION``; lane-4 artifact-integrity failure
  parks WAITING_APPROVAL instead of silently minting a lane-5 job. Silent
  arms (1→2, 2→3) finalize the failed row BEFORE dispatching (B-F9), and
  the router re-fetches status after the graph (a WAITING_APPROVAL row is
  never escalated on stale state).
- **A12/F11** every lane-dispatch arm re-checks ``triage_mode() != "off"``
  at EXECUTION time; the Layer-1 LLM call stays inside the task's
  ``_invocation_scope`` (the existing usage-recording path).

RED-FIRST NOTE: written BEFORE the implementation — ``scraper.triage``
lacks every Layer-1 symbol, ``tasks`` lacks ``_run_project_only_job`` /
``_maybe_escalate_lane`` / ``_route_job_lane`` / ``_finalize_job_tail``,
the model lacks ``triage_lane`` (TypeError on create), and state.py does
not declare the key. That is the point.

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave79_layer1_triage.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes)
════════════════════════════════════════════════════════════════════════════

1. MODIFY webapp/scraper/triage.py — Layer-1 additions (Django/FM imports
   stay lazy):

       def _source_job(job):
           # A2 lineage binding for triage-stamped runs ONLY.
           # 1. job.parent_job when status==COMPLETED and output_file truthy
           #    -> (row, why="lineage")
           # 2. else check_tracker._prior_completed_job(job.url, exclude_pk=job.pk)
           #    -> log_triage(job, 1, "", "[TRIAGE] lineage-miss ..."), why="newest-completed"
           # 3. else None. NEVER plain newest-wins ahead of the parent.

       def build_layer1_context(job, prior) -> dict:
           # Reads via src.artifacts ONLY (A8/F6 — FM wins over any local
           # workspace copy). Keys: schema_diff (added/removed/renamed/
           # unavailable, prior resolved vs new chips), field_map
           # (scrapers/{slug}/analysis/product_analysis.json), coverage
           # (DETERMINISTIC scan of prior.output_file rows, capped at the
           # FIRST 50: {key: rows_with_substantive_value}), fields_unavailable
           # (prior.fields_unavailable), prompt (the rerun fix instruction =
           # job.notes), source_job.

       def parse_layer1_decision(text) -> tuple[str | None, str]:
           # Strict: accept JSON {"lane": 2|3|4|5, "rationale": "..."} or a
           # final "LANE: <n>[- ]<rationale>" line. Map 2->LANE_REEXTRACT,
           # 3->LANE_PATCH, 4->LANE_SELECTIVE, 5->LANE_FULL. Anything else
           # (no lane, lane 1, out of range, garbage) -> (None, reason).

       def run_layer1_triage(job) -> str:
           # ONE get_small_llm(temperature=0.0, timeout=30).invoke(prompt)
           # (lazy `from agents.llm import get_small_llm` so tests can
           # monkeypatch agents.llm). Strict-parse the reply; parse failure,
           # timeout or ANY exception -> LANE_SELECTIVE with the reason
           # recorded via log_triage(job, 1, lane, rationale). Stamps
           # job.triage_lane + write_triage_decision + publishes the
           # decision to FM scrapers/{slug}/analysis/triage_decision.json.

2. MODIFY webapp/scraper/tasks.py:

   a. Extract the finalize tail of _finalize_job (the part AFTER the
      state/artifact pulls: conditional RUNNING/terminal stamps vs
      _TERMINAL_JOB_STATUSES, _publish_job_status, _emit_running_transition,
      Site ground-truth block incl. status flip + output_schema persist +
      fields_extracted union, honest file row count, completed_at + save,
      _close_open_steps) into:

          def _finalize_job_tail(job, *, site_slug, schema_fields=None,
                                 product_count=None, started_at=None) -> None

      consumed by _finalize_job AND both lane executors. CONTRACT: never
      resurrect a terminal row (conditional .exclude(status__in=_TERMINAL)
      writes — the wave-55 H2 discipline); stamp started_at when None.

   b. CREATE the lane-1 executor:

          def _run_project_only_job(job) -> None:
              # [A9] started_at stamp at entry (conditional, never resurrect).
              # source = triage._source_job(job); prior artifact =
              # source.output_file (FM) — unreadable/zero-rows while prior
              # had rows -> FAILED + _maybe_escalate_lane(job) (lane 2).
              # Honest-reply short-circuit: when the delta is solely
              # unavailable chips -> append to job.fields_unavailable,
              # COMPLETED, NO artifact read/write, _finalize_job_tail.
              # Resolution: src.field_mapping.resolve_mapping(
              #     job.target_fields, job.page_type, llm_fn=None)
              # (A6 — NEVER tasks._resolve_field_mapping here).
              # Projection: _rename_output_keys semantics +
              # _prune_output_to_schema (allowed = resolved ∪
              # BOOKKEEPING_FIELDS, order = resolved), written to a NEW
              # timestamped scrapers/{slug}/output_*.json key (NEVER the
              # prior key); product_count = _output_file_product_count(new
              # key); COMPLETED via _finalize_job_tail; publish the A1
              # decision to FM analysis/; _prune_fm_outputs best-effort.
              # No LLM, no graph. [wave-85 contract update] No scraper write
              # UNLESS the deterministic patch applies cleanly and the
              # bounded tester passes (LANE1_CODE_PATCH, default on):
              # refusal/failure keeps the md5 invariant and escalates to
              # lane 3; a production-scraper ABSENT skips patch+test with
              # an honest record; Step rows (phase="testing") appear only
              # on the active patch path.

   c. CREATE the escalation helper:

          _ARTIFACT_INTEGRITY_MARKERS = ("salvage-refused", "corrupt archive",
                                         "archive-corrupt")

          def _maybe_escalate_lane(job) -> ScrapeJob | None:
              # Re-check triage_mode() != "off" FIRST (A12/F11 — the env may
              # have flipped since dispatch).
              # lane 1 -> 2 and lane 2 -> 3: SILENT — create a NEW row
              #   (parent_job=job, origin_job=job.origin_job or job,
              #    copy url/target_fields/input_mode/page_type/notes
              #    APPENDING "[TRIAGE-ESCALATE] from job {id}: {bound}",
              #    triage_lane = next lane, user/skip_approvals copied),
              #   log_triage on BOTH rows, then dispatch_scrape_job(new.id,
              #   rescrape=True). The failed row must ALREADY be finalized
              #   (FAILED + completed_at) BEFORE the dispatch call.
              # lane 3 -> 4 and lane 4 -> 5: APPROVAL GATE (A4) — create an
              #   Approval(approval_type=TYPE_TRIAGE_ESCALATION, status=
              #   PENDING) on the job + set the row WAITING_APPROVAL +
              #   _publish_job_status; NO new job until approve (the
              #   approve handler creating the next-lane job lands with the
              #   graph-side interrupt work — stream C).
              # lane 4 -> 5 fires ONLY on artifact-integrity failures
              #   (error_message contains a marker); ordinary lane-4
              #   extraction failures end FAILED as today.
              # lane 5 or unknown lane: None (chain cap).

   d. CREATE the router and call it from run_scrape_task:

          def _route_job_lane(job, rescrape=False, force_full=False) -> None:
              # lane 1        -> _run_project_only_job(job)
              # lane 2        -> _run_reextract_job(job)   (wave 80; until it
              #                lands the W79 placeholder logs "[TRIAGE] lane
              #                2 execution lands in wave 80; running
              #                selective" then _run_graph_job — NEVER visible
              #                when RERUN_TRIAGE=off)
              # lane 3        -> same placeholder shape (wave 81 / stream C)
              # lane 4/5/""   -> _run_graph_job(job, rescrape=rescrape,
              #                force_full=force_full)
              # "" + rescrape and triage_mode() == "on" and lane still "":
              #   job.triage_lane = run_layer1_triage(job) FIRST, then
              #   dispatch by the freshly stamped lane.
              # After _run_graph_job returns for a lane-3/4 row: re-fetch
              # the row (B-F9 — it may be WAITING_APPROVAL); escalate via
              # _maybe_escalate_lane ONLY when the re-fetched status is
              # FAILED.

       In run_scrape_task's try block replace the single _run_graph_job
       call with `_route_job_lane(job, rescrape=rescrape, force_full=
       force_full)` INSIDE the existing `with _invocation_scope(job):` (the
       Layer-1 LLM call then rides the existing usage-recording path —
       A12). Heartbeats/locks/finally unchanged.

   e. Thread the stamp into the graph seam: _run_graph_job(job, rescrape=,
      force_full=, triage_lane=None) sets initial_state["triage_lane"] =
      triage_lane or job.triage_lane when truthy (needed by wave 81).

3. MODIFY webapp/agents/state.py: declare `triage_lane: str` (undeclared
   keys are stripped — the wave-36 M7 lesson).

4. MODIFY webapp/scraper/services.py INTERRUPT_TO_APPROVAL_TYPE (67-87):
   add `"triage_escalation": "triage_escalation"`.

5. MODIFY webapp/scraper/models.py Approval: TYPE_TRIAGE_ESCALATION =
   "triage_escalation" + ("triage_escalation", "Triage Escalation") in
   TYPE_CHOICES. (No migration needed ONLY if choices changes are allowed
   to drift — Django does not create migrations for choice edits when the
   field is unchanged? IT DOES: choices ARE serialized — pair this with a
   migration if makemigrations --check demands one; the wave-78 drift test
   must then be extended to that file's name.)

MUST-NOT (plan §6 + brief): no graph.py / setup_workspace changes (stream
C owns lane 3 arming); lane 2 execution stays a placeholder arm until
wave 80; no new tables beyond the W78 column; check_tracker untouched for
untriaged runs; do not modify existing tests.
════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone as dt_tz
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]

TASKS_PY = os.path.join(ROOT, "webapp", "scraper", "tasks.py")
STATE_PY = os.path.join(ROOT, "webapp", "agents", "state.py")

LANE_PROJECT = "1_project"
LANE_REEXTRACT = "2_reextract"
LANE_PATCH = "3_patch"
LANE_SELECTIVE = "4_selective"
LANE_FULL = "5_full"

URL = "https://w79-layer1.example/products"
SLUG = "w79-layer1-example"
PRIOR_KEY = f"scrapers/{SLUG}/output_2026-11-01_000000.json"

# Three clean product rows: title/price everywhere, currency only row 0.
BASE_ROWS = [
    {"title": "Book A", "price": 51.77, "currency": "£"},
    {"title": "Book B", "price": 53.74},
    {"title": "Book C", "price": 50.10},
]


# ───────────────────────────── FM stand-in ──────────────────────────────────


class _FakeFM:
    """In-memory stand-in for the whole src.artifacts surface the triage
    layer touches (wave-43 FakeFM pattern). Records reads and writes so the
    'never overwrites' / 'no artifact read' contracts are assertable."""

    def __init__(self, initial=None):
        self.files: dict[str, str] = {
            k: (v if isinstance(v, str) else json.dumps(v))
            for k, v in (initial or {}).items()
        }
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.fail_reads = False

    def install(self, monkeypatch):
        import src.artifacts as artifacts

        for name in (
            "write", "write_text", "write_json", "read", "read_text",
            "read_json", "exists", "list_keys", "latest_output_key",
        ):
            monkeypatch.setattr(artifacts, name, getattr(self, f"_{name}"))

    # writes ---------------------------------------------------------------
    def _write(self, key, data, timeout=None):
        text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
        self.files[key] = text
        self.writes.append(key)
        return len(text)

    def _write_text(self, key, text, timeout=None):
        return self._write(key, text)

    def _write_json(self, key, obj, timeout=None):
        return self._write(key, json.dumps(obj, indent=2, ensure_ascii=False))

    # reads ----------------------------------------------------------------
    def _read(self, key, timeout=None):
        self.reads.append(key)
        if self.fail_reads:
            raise RuntimeError(f"FM read disabled for test: {key}")
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key].encode("utf-8")

    def _read_text(self, key, timeout=None):
        return self._read(key, timeout=timeout).decode("utf-8")

    def _read_json(self, key, timeout=None):
        return json.loads(self._read_text(key, timeout=timeout))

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

    def output_keys(self):
        return sorted(
            k for k in self.writes
            if k.startswith(f"scrapers/{SLUG}/output_") and k.endswith(".json")
        )


# ─────────────────────────── row/model helpers ─────────────────────────────


def _make_site(**extra):
    from scraper import models

    kw = dict(url=URL, slug=SLUG, status="complete")
    kw.update(extra)
    return models.Site.objects.create(**kw)


def _prior_job(**extra):
    """COMPLETED prior with a real FM output artifact."""
    from scraper import models

    kw = dict(
        url=URL,
        status=models.ScrapeJob.STATUS_COMPLETED,
        input_mode="list_page",
        page_type="product",
        target_fields=["title", "price", "currency"],
        output_file=PRIOR_KEY,
        product_count=len(BASE_ROWS),
        completed_at=datetime(2026, 11, 1, tzinfo=dt_tz.utc),
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _running_job(chips, *, lane=LANE_PROJECT, parent=None, **extra):
    from scraper import models

    kw = dict(
        url=URL,
        status=models.ScrapeJob.STATUS_RUNNING,
        input_mode="list_page",
        page_type="product",
        target_fields=chips,
        parent_job=parent,
        triage_lane=lane,
        fields_unavailable=[],
        notes="",
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _lane1_env(monkeypatch, tmp_path, rows=None, chips=None, **job_kw):
    """Site + COMPLETED prior (FM output planted) + RUNNING lane-1 job."""
    from django.test.utils import override_settings

    rows = BASE_ROWS if rows is None else rows
    chips = ["title", "price"] if chips is None else chips
    _make_site()
    prior = _prior_job()
    fm = _FakeFM({PRIOR_KEY: {"products": rows}})
    fm.install(monkeypatch)
    job = _running_job(chips, parent=prior, **job_kw)
    return job, prior, fm


def _exec_lane1(monkeypatch, tmp_path, rows=None, chips=None, **job_kw):
    job, prior, fm = _lane1_env(monkeypatch, tmp_path, rows, chips, **job_kw)
    import scraper.tasks as tasks_mod
    from django.test.utils import override_settings

    with patch.object(tasks_mod, "dispatch_scrape_job"):
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            tasks_mod._run_project_only_job(job)
    return job, prior, fm


def _session_rows(job_id, contains=None):
    from scraper import models

    qs = models.SessionLog.objects.filter(job_id=job_id)
    if contains:
        qs = qs.filter(content__contains=contains)
    return list(qs)


# ──────────────────────── Layer 1: strict parse ─────────────────────────────


class TestLayer1Parse:
    def _parse(self, text):
        from scraper.triage import parse_layer1_decision

        return parse_layer1_decision(text)

    def test_parse_valid_json_lane_choice(self):
        lane, why = self._parse(
            json.dumps({
                "lane": 2,
                "rationale": "rating already captured by the existing scraper",
            })
        )
        assert lane == LANE_REEXTRACT
        assert "rating" in why

    def test_parse_valid_lane_tag_choice(self):
        lane, why = self._parse(
            "considered the options\nLANE: 4 - cannot prove the field exists"
        )
        assert lane == LANE_SELECTIVE
        assert why

    def test_parse_failure_returns_none(self):
        lane, why = self._parse("I think maybe lane two? not sure")
        assert lane is None, "only strict JSON or LANE-tag replies parse"
        assert isinstance(why, str) and why

    def test_lane1_rejected_by_layer1(self):
        """Lane 1 is Layer 0's verdict — Layer 1 returns lanes 2-5 only."""
        lane, _ = self._parse(json.dumps({"lane": 1, "rationale": "project"}))
        assert lane is None

    def test_out_of_range_lane_rejected(self):
        lane, _ = self._parse(json.dumps({"lane": 6, "rationale": "???"}))
        assert lane is None


# ─────────────────── Layer 1: fallback + call shape ─────────────────────────


class TestLayer1Fallback:
    def test_llm_exception_falls_back_to_lane4(self, monkeypatch):
        """LLM outage → lane 4 (today's selective path), never lane 5 — the
        conservative fallback (plan OPEN QUESTION 2)."""
        import agents.llm as llm_mod
        import scraper.triage as triage_mod
        from scraper import models

        def _boom(*a, **k):
            raise RuntimeError("LLM gateway down")

        monkeypatch.setattr(llm_mod, "get_small_llm", _boom)
        job = _running_job(["title", "price", "rating"], lane="")

        lane = triage_mod.run_layer1_triage(job)
        assert lane == LANE_SELECTIVE, "any LLM failure degrades to lane 4"
        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_RUNNING, (
            "the triage call itself must not finalize the row"
        )

    def test_timeout_falls_back_to_lane4(self, monkeypatch):
        import agents.llm as llm_mod
        import scraper.triage as triage_mod

        class _SlowLLM:
            def invoke(self, *a, **k):
                raise TimeoutError("llm timeout after 30s")

        monkeypatch.setattr(llm_mod, "get_small_llm", lambda *a, **k: _SlowLLM())
        job = _running_job(["title", "price", "rating"], lane="")

        assert triage_mod.run_layer1_triage(job) == LANE_SELECTIVE

    def test_llm_outage_records_rationale_row(self, monkeypatch):
        """The fallback decision is still auditable: one [TRIAGE] row names
        the reason the run degraded to lane 4."""
        import agents.llm as llm_mod
        import scraper.triage as triage_mod

        monkeypatch.setattr(
            llm_mod, "get_small_llm",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gateway 502")),
        )
        job = _running_job(["title", "price", "rating"], lane="")
        triage_mod.run_layer1_triage(job)

        rows = _session_rows(job.id)
        assert rows, "the fallback lane decision must be audited"
        assert any(
            "[TRIAGE]" in r.content and LANE_SELECTIVE in r.content for r in rows
        )


# ──────────────────── Layer 1: context assembly (A8/F6) ─────────────────────


class TestLayer1Context:
    def _context(self, monkeypatch, *, fm_rows=None, job_kw=None):
        import scraper.triage as triage_mod

        _make_site()
        prior = _prior_job()
        fm = _FakeFM({
            PRIOR_KEY: {"products": fm_rows if fm_rows is not None else BASE_ROWS},
            f"scrapers/{SLUG}/analysis/product_analysis.json": {
                "fields": {"title": {"css": "h1"}, "price": {"css": ".price"}}
            },
        })
        fm.install(monkeypatch)
        job = _running_job(
            ["title", "price", "rating"],
            lane="",
            parent=prior,
            notes="also grab the rating",
            fields_unavailable=[],
            **(job_kw or {}),
        )
        return triage_mod.build_layer1_context(job, prior), job, prior, fm

    def test_context_includes_schema_diff_field_map_coverage_unavailable(
        self, monkeypatch
    ):
        ctx, _job, prior, _fm = self._context(monkeypatch)

        for key in ("schema_diff", "field_map", "coverage", "fields_unavailable",
                    "prompt"):
            assert key in ctx, f"layer-1 context missing {key}"
        # schema diff: rating is the addition vs the prior resolved contract
        assert "rating" in ctx["schema_diff"].get("added", [])
        # field map: the FM product_analysis artifact
        assert ctx["field_map"].get("fields", {}).get("title") == {"css": "h1"}
        # deterministic coverage scan over the prior output rows
        assert ctx["coverage"]["title"] == 3
        assert ctx["coverage"]["currency"] == 1, (
            "only row 0 carries currency — the scan counts substantive values"
        )
        # the rerun prompt rides along (the fix instruction)
        assert "rating" in ctx["prompt"]

    def test_context_bounded_to_50_rows(self, monkeypatch):
        """The deterministic coverage scan reads AT MOST the first 50 rows —
        a key that only appears past the cap must not be counted."""
        rows = [
            {"title": f"B{i}", "price": 1.0 + i, "early_field": "x"}
            if i < 5
            else {"title": f"B{i}", "price": 1.0 + i}
            for i in range(80)
        ]
        for i in range(55, 60):
            rows[i]["late_field"] = "y"

        ctx, _job, _prior, _fm = self._context(monkeypatch, fm_rows=rows)

        assert ctx["coverage"]["early_field"] == 5
        assert ctx["coverage"].get("late_field") in (None, 0), (
            "rows past the 50-row cap are never scanned"
        )

    def test_context_reads_fm_field_map_not_local_divergent_copy(
        self, monkeypatch, tmp_path
    ):
        """A8/F6: FM wins. A divergent LOCAL workspace copy of
        product_analysis.json must never shadow the FM artifact the triage
        layer consumes."""
        from django.test.utils import override_settings

        # Plant the divergent LOCAL copy first — the triage layer must
        # still read the FM artifact (planted inside _context).
        local = tmp_path / "workspace" / SLUG / "analysis" / "product_analysis.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(json.dumps({"fields": {"title": {"css": "STALE"}}}),
                         encoding="utf-8")

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ctx, _job, _prior, _fm = self._context(monkeypatch)

        assert ctx["field_map"].get("fields", {}).get("title") == {"css": "h1"}, (
            "the FM copy is the authority, not the local mirror"
        )


# ─────────────────────── A2: _source_job lineage binding ────────────────────


class TestSourceJob:
    def test_source_job_prefers_completed_parent_with_output(self):
        """A2: parent_job wins whenever it is COMPLETED with an output —
        even when a NEWER completed sibling exists (never newest-wins for
        triage-stamped runs)."""
        import scraper.triage as triage_mod

        parent = _prior_job()
        # a newer completed row that newest-wins would steal with
        _prior_job(
            completed_at=datetime(2026, 11, 20, tzinfo=dt_tz.utc),
            output_file=f"scrapers/{SLUG}/output_2026-11-20_000000.json",
        )
        job = _running_job(["title", "price"], parent=parent)

        src = triage_mod._source_job(job)
        assert src is not None and src.pk == parent.pk

    def test_source_job_lineage_miss_falls_back_logged(self):
        """Parent unusable (FAILED, no output) → variant-matched prior
        completed job + a '[TRIAGE] lineage-miss' audit row on the job."""
        import scraper.triage as triage_mod
        from scraper import models

        failed_parent = models.ScrapeJob.objects.create(
            url=URL,
            status=models.ScrapeJob.STATUS_FAILED,
            input_mode="list_page",
            output_file="",
        )
        prior = _prior_job()
        job = _running_job(["title", "price"], parent=failed_parent)

        src = triage_mod._source_job(job)
        assert src is not None and src.pk == prior.pk
        rows = _session_rows(job.id, contains="lineage-miss")
        assert rows, "the fallback must be logged, not silent"

    def test_source_job_none_when_no_prior(self):
        import scraper.triage as triage_mod

        job = _running_job(["title", "price"], parent=None)

        assert triage_mod._source_job(job) is None


# ──────────────────────── lane 1 executor (project-only) ────────────────────


class TestProjectOnlyExecutor:
    def test_projection_removes_dropped_field(self, monkeypatch, tmp_path):
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price"]
        )

        new_keys = [k for k in fm.output_keys() if k != PRIOR_KEY]
        assert len(new_keys) == 1, "one NEW output artifact"
        rows = json.loads(fm.files[new_keys[0]])["products"]
        assert rows and all("currency" not in r for r in rows), (
            "the dropped field is gone from every projected row"
        )

    def test_projection_reorders_keys_to_user_order(self, monkeypatch, tmp_path):
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["price", "title"]
        )

        new_keys = [k for k in fm.output_keys() if k != PRIOR_KEY]
        rows = json.loads(fm.files[new_keys[0]])["products"]
        assert list(rows[0].keys())[:2] == ["price", "title"], (
            "the user's chip order becomes the record key order (W27-5)"
        )

    def test_projection_renames_via_alias_mapping(self, monkeypatch, tmp_path):
        # chip "cost" resolves deterministically onto the canonical "price"
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "cost"]
        )

        new_keys = [k for k in fm.output_keys() if k != PRIOR_KEY]
        rows = json.loads(fm.files[new_keys[0]])["products"]
        assert rows[0].get("price") == BASE_ROWS[0]["price"]
        assert "cost" not in rows[0], "output keys are RESOLVED, not chip-verbatim"

    def test_projection_writes_new_artifact_never_overwrites(
        self, monkeypatch, tmp_path
    ):
        prior_bytes = json.dumps({"products": BASE_ROWS})
        job, prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price"]
        )

        assert fm.files[PRIOR_KEY] == prior_bytes, (
            "the prior output artifact must be byte-untouched"
        )
        assert job.output_file != prior.output_file
        assert job.output_file.startswith(f"scrapers/{SLUG}/output_")
        assert job.output_file in fm.files, "job points at the NEW artifact"

    def test_completed_stamp_is_honest(self, monkeypatch, tmp_path):
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price"]
        )
        job.refresh_from_db()

        from scraper import models

        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert job.product_count == 3, "count = the new artifact's own rows"
        assert job.completed_at is not None

    def test_site_block_updated_on_completion(self, monkeypatch, tmp_path):
        """A8: the lane executor consumes the shared finalize tail — the
        Site ground-truth block runs exactly as the graph path's."""
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price"]
        )

        from scraper import models

        site = models.Site.objects.get(slug=SLUG)
        assert site.status == "complete"
        assert site.product_count == 3
        assert site.last_scraped_at is not None

    def test_lane_executor_stamps_started_at(self, monkeypatch, tmp_path):
        """A9: lane executors stamp started_at at entry (bounded corpse
        window for the watchdog)."""
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price"]
        )
        job.refresh_from_db()
        assert job.started_at is not None

    def test_cancel_during_lane1_stays_cancelled(self, monkeypatch, tmp_path):
        """A8 cancel-discipline: a cancel that lands before the finalize
        tail's status write must WIN — the shared tail's conditional update
        never resurrects a terminal row (the wave-55 H2 lesson applied to
        lanes)."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job, prior, fm = _lane1_env(monkeypatch, tmp_path, chips=["title", "price"])
        # The cancel races the executor: the row is already CANCELLED when
        # the finalize tail reaches its status write.
        job.status = models.ScrapeJob.STATUS_CANCELLED
        job.save(update_fields=["status"])

        with patch.object(tasks_mod, "dispatch_scrape_job"):
            from django.test.utils import override_settings

            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_project_only_job(job)
        job.refresh_from_db()

        assert job.status == models.ScrapeJob.STATUS_CANCELLED, (
            "a CANCELLED row must never be stamped COMPLETED by a lane executor"
        )
        assert job.completed_at is None, (
            "the conditional write must not even stamp completed_at"
        )

    def test_fields_unavailable_short_circuit_stamps_no_run(
        self, monkeypatch, tmp_path
    ):
        """Sole delta = a declared-unavailable chip → honest reply: the
        field is appended to the new row's fields_unavailable, the job
        COMPLETEDs, and the prior artifact is NEVER read (reads fail hard
        here — the executor must not touch it)."""
        job, prior, fm = _lane1_env(
            monkeypatch, tmp_path,
            # SOLE delta: the prior schema + the unavailable chip only —
            # A13: a mixed delta (addition beside removals) projects
            # instead (the executor's short-circuit is sole-delta-only).
            chips=["title", "price", "currency", "rating"],
        )
        prior.fields_unavailable = ["rating"]
        prior.save(update_fields=["fields_unavailable"])
        fm.fail_reads = True  # ANY artifact read now raises

        import scraper.tasks as tasks_mod
        from django.test.utils import override_settings

        with patch.object(tasks_mod, "dispatch_scrape_job"):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_project_only_job(job)
        job.refresh_from_db()

        from scraper import models

        assert job.status == models.ScrapeJob.STATUS_COMPLETED, (
            "an unavailable field deserves an immediate honest reply, not a run"
        )
        assert "rating" in (job.fields_unavailable or [])
        assert fm.output_keys() == [], "no new output artifact on the short-circuit"

    def test_zero_rows_escalates_to_lane2(self, monkeypatch, tmp_path):
        job, prior, fm = _lane1_env(
            monkeypatch, tmp_path,
            rows=[], chips=["title", "price"],
        )
        prior.product_count = 5  # prior HAD rows; the projection found none
        prior.save(update_fields=["product_count"])

        import scraper.tasks as tasks_mod
        from django.test.utils import override_settings

        seen = {}

        def _dispatch_spy(job_id, **kwargs):
            from scraper import models as m

            # finalize-before-dispatch: read the FAILED row's status at the
            # moment the escalation dispatch fires (job_id is the NEW row).
            seen["status_at_dispatch"] = m.ScrapeJob.objects.get(
                pk=job.pk
            ).status
            seen["kwargs"] = kwargs

        with patch.object(tasks_mod, "dispatch_scrape_job", _dispatch_spy):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_project_only_job(job)

        from scraper import models

        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_FAILED, (
            "zero projected rows over a rowed prior is a bounded failure"
        )
        assert seen.get("status_at_dispatch") == models.ScrapeJob.STATUS_FAILED, (
            "the failed row must be FINALIZED before the escalation dispatch (B-F9)"
        )
        assert seen.get("kwargs", {}).get("rescrape") is True
        escalated = models.ScrapeJob.objects.filter(parent_job=job).first()
        assert escalated is not None and escalated.triage_lane == LANE_REEXTRACT
        assert f"[TRIAGE-ESCALATE] from job {job.id}" in (escalated.notes or "")
        assert escalated.origin_job_id == job.id

    def test_unreadable_prior_artifact_escalates_to_lane2(
        self, monkeypatch, tmp_path
    ):
        job, prior, fm = _lane1_env(
            monkeypatch, tmp_path, chips=["title", "price"]
        )
        fm.files.pop(PRIOR_KEY)  # the prior output key is GONE in FM

        import scraper.tasks as tasks_mod
        from django.test.utils import override_settings

        with patch.object(tasks_mod, "dispatch_scrape_job"):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_project_only_job(job)

        from scraper import models

        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_FAILED
        assert models.ScrapeJob.objects.filter(
            parent_job=job, triage_lane=LANE_REEXTRACT
        ).exists(), "unreadable prior artifact escalates to lane 2"

    def test_lane1_is_llm_free(self, monkeypatch, tmp_path):
        """A6/F2: lane 1 completes over canonical chips with BOTH LLM client
        factories monkeypatched to raise — never invoked, not even once."""
        import agents.llm as llm_mod

        calls = []

        def _spy(name):
            def _fn(*a, **k):
                calls.append(name)
                raise AssertionError(f"{name} invoked in lane 1")

            return _fn

        monkeypatch.setattr(llm_mod, "get_small_llm", _spy("get_small_llm"))
        monkeypatch.setattr(llm_mod, "get_field_map_llm", _spy("get_field_map_llm"))

        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price", "cost"]
        )
        job.refresh_from_db()

        from scraper import models

        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert calls == [], "lane 1 must be mechanically LLM-free"

    def test_lane1_publishes_triage_decision_to_fm_analysis(
        self, monkeypatch, tmp_path
    ):
        """A1: lane-1 execution publishes the decision artifact to FM
        scrapers/{slug}/analysis/ with the full schema (separate removed vs
        unavailable keys, source_job, coverage, digests)."""
        job, _prior, fm = _exec_lane1(
            monkeypatch, tmp_path, chips=["title", "price"]
        )

        key = f"scrapers/{SLUG}/analysis/triage_decision.json"
        assert key in fm.files, "lane-1 executor publishes the decision to FM"
        dec = json.loads(fm.files[key])
        assert dec["lane"] == LANE_PROJECT
        assert dec["schema_diff"]["removed"] == ["currency"]
        assert dec["schema_diff"]["unavailable"] == []
        assert dec["source_job"]["id"] == job.parent_job_id
        for k in ("coverage", "input_digests", "ts", "rationale", "layer"):
            assert k in dec, f"triage_decision.{k} missing"


# ─────────────────────────────── escalation ─────────────────────────────────


def _failed_job(lane, error="extraction died: timeout", **extra):
    from scraper import models

    kw = dict(
        url=URL,
        status=models.ScrapeJob.STATUS_FAILED,
        input_mode="list_page",
        page_type="product",
        target_fields=["title", "price"],
        triage_lane=lane,
        error_message=error,
        completed_at=datetime(2026, 12, 1, tzinfo=dt_tz.utc),
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


class TestEscalation:
    def _escalate(self, monkeypatch, job, env="on"):
        import scraper.tasks as tasks_mod

        monkeypatch.setenv("RERUN_TRIAGE", env)
        seen = {}

        def _dispatch_spy(job_id, **kwargs):
            from scraper import models as m

            # finalize-before-dispatch: read the FAILED row's status at the
            # moment the escalation dispatch fires (job_id is the NEW row).
            seen["status_at_dispatch"] = m.ScrapeJob.objects.get(
                pk=job.pk
            ).status
            seen["kwargs"] = kwargs
            seen["new_id"] = job_id

        monkeypatch.setattr(tasks_mod, "dispatch_scrape_job", _dispatch_spy)
        out = tasks_mod._maybe_escalate_lane(job)
        return out, seen

    def test_escalation_creates_new_job_with_lineage(self, monkeypatch):
        from scraper import models

        job = _failed_job(LANE_PROJECT, error="projection yielded 0 rows")
        out, seen = self._escalate(monkeypatch, job)

        assert out is not None
        new = models.ScrapeJob.objects.get(pk=seen["new_id"])
        assert new.parent_job_id == job.id
        assert new.origin_job_id == job.id
        assert new.triage_lane == LANE_REEXTRACT, "lane 1 escalates to lane 2"
        assert new.url == job.url and new.target_fields == job.target_fields
        assert new.user_id == job.user_id
        assert f"[TRIAGE-ESCALATE] from job {job.id}" in (new.notes or "")
        assert seen["status_at_dispatch"] == models.ScrapeJob.STATUS_FAILED, (
            "finalize BEFORE dispatch (B-F9)"
        )
        assert seen["kwargs"].get("rescrape") is True

    def test_escalation_chain_caps_at_lane5(self, monkeypatch):
        """A lane-5 failure is the end of the chain — no lane 6 exists."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = _failed_job(LANE_FULL)
        out, seen = self._escalate(monkeypatch, job)

        assert out is None
        assert "new_id" not in seen
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0

    def test_lane4_ordinary_failure_does_not_escalate_to_lane5(
        self, monkeypatch
    ):
        """Ordinary lane-4 extraction failures end FAILED as today — lane 5
        wipes the shared scrapers/{slug}/ archive and is never auto-armed on
        a plain failure (the job-12 poison class)."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = _failed_job(LANE_SELECTIVE, error="execution died: HTTP 503")
        out, seen = self._escalate(monkeypatch, job)

        assert out is None
        assert "new_id" not in seen
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0

    def test_artifact_integrity_failure_escalates_lane4_via_approval_gate(
        self, monkeypatch
    ):
        """A4: the artifact-integrity class (salvage-refused / corrupt
        archive) crosses into full-workflow spend → APPROVAL gate, not a
        silent lane-5 row: pending Approval + WAITING_APPROVAL, and no new
        job until a human approves."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = _failed_job(
            LANE_SELECTIVE,
            error="analysis restore salvage-refused: corrupt archive",
        )
        out, seen = self._escalate(monkeypatch, job)

        job.refresh_from_db()
        assert out is None, "no job row is minted by the gate itself"
        assert "new_id" not in seen
        approval = models.Approval.objects.filter(
            job=job, approval_type="triage_escalation"
        ).first()
        assert approval is not None, "the gate creates the Approval row"
        assert approval.status == models.Approval.STATUS_PENDING
        assert job.status == models.ScrapeJob.STATUS_WAITING_APPROVAL

    def test_escalation_rechecks_mode_at_execution_time(self, monkeypatch):
        """A12/F11: the env may have flipped since dispatch — the
        escalation arm re-checks triage_mode() != 'off' when it runs and
        does nothing under off."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = _failed_job(LANE_PROJECT, error="projection yielded 0 rows")
        out, seen = self._escalate(monkeypatch, job, env="off")

        assert out is None
        assert "new_id" not in seen
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0


# ─────────────────────── A4: approval-gate wiring ───────────────────────────


class TestApprovalGateWiring:
    def test_interrupt_map_has_triage_escalation(self):
        from scraper.services import INTERRUPT_TO_APPROVAL_TYPE

        assert (
            INTERRUPT_TO_APPROVAL_TYPE.get("triage_escalation")
            == "triage_escalation"
        ), "A4: the new interrupt reason must map to its Approval type"

    def test_approval_type_triage_escalation_exists(self):
        from scraper import models

        assert models.Approval.TYPE_TRIAGE_ESCALATION == "triage_escalation"
        assert models.Approval.TYPE_TRIAGE_ESCALATION in dict(
            models.Approval.TYPE_CHOICES
        ), "the Approval type must be a declared choice"


# ──────────────────────── the celery lane router ────────────────────────────


class TestRouter:
    def _route(self, monkeypatch, job, *, env="on", rescrape=True):
        import scraper.tasks as tasks_mod

        monkeypatch.setenv("RERUN_TRIAGE", env)
        return tasks_mod._route_job_lane(job, rescrape=rescrape)

    def test_off_mode_never_calls_llm(self, monkeypatch):
        """The kill switch: env off → the router goes straight to the graph;
        Layer 1 is never invoked (and lane executors never run)."""
        import scraper.tasks as tasks_mod
        import scraper.triage as triage_mod

        monkeypatch.setenv("RERUN_TRIAGE", "off")

        def _boom(*a, **k):
            raise AssertionError("Layer 1 LLM must not run under off mode")

        monkeypatch.setattr(triage_mod, "run_layer1_triage", _boom)
        graph_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_graph_job",
            lambda job, **k: graph_calls.append(job.id),
        )
        job = _running_job(["title", "price", "rating"], lane="")

        self._route(monkeypatch, job, env="off", rescrape=True)

        assert graph_calls == [job.id], "off mode takes today's graph path"

    def test_layer1_stamps_and_dispatches_by_lane(self, monkeypatch):
        """on + rescrape + empty lane + FIX-SHAPED (A3: the row's fix
        intent differs from its parent) → ONE Layer-1 call stamps the lane,
        audits it, and dispatches by the stamped value (lane 4 executes via
        the graph — today's selective path — so this is stable across
        waves 80/81)."""
        import scraper.tasks as tasks_mod
        import scraper.triage as triage_mod

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        layer1_calls = []
        monkeypatch.setattr(
            triage_mod, "run_layer1_triage",
            lambda job: layer1_calls.append(job.id) or LANE_SELECTIVE,
        )
        graph_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_graph_job",
            lambda job, **k: graph_calls.append(job.id),
        )
        parent = _prior_job(notes="old run")
        job = _running_job(
            ["title", "price", "rating"], lane="", parent=parent,
            notes="also grab the rating",
        )

        self._route(monkeypatch, job, env="on", rescrape=True)
        job.refresh_from_db()

        assert layer1_calls == [job.id], "exactly one Layer-1 triage call"
        assert job.triage_lane == LANE_SELECTIVE, "the verdict is stamped"
        assert graph_calls == [job.id], "lane 4 executes via the graph"
        rows = _session_rows(job.id, contains="[TRIAGE]")
        assert rows and any("layer=1" in r.content for r in rows)

    def test_layer1_skipped_for_non_rescrape(self, monkeypatch):
        """Fresh dispatches (rescrape=False) are never triaged."""
        import scraper.tasks as tasks_mod
        import scraper.triage as triage_mod

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        monkeypatch.setattr(
            triage_mod, "run_layer1_triage",
            lambda job: (_ for _ in ()).throw(AssertionError("non-rescrape")),
        )
        graph_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_graph_job",
            lambda job, **k: graph_calls.append(job.id),
        )
        job = _running_job(["title", "price", "rating"], lane="")

        self._route(monkeypatch, job, env="on", rescrape=False)

        assert graph_calls == [job.id]

    def test_layer1_skipped_for_plain_no_change_rerun(self, monkeypatch):
        """A3 task-level arm: under mode=on a PLAIN re-run (rescrape=True,
        empty lane, fix intent IDENTICAL to the parent — the job-736 shape)
        pays NO Layer-1 LLM call and takes today's graph path. The
        fix-shaped gate runs before ANY triage."""
        import scraper.tasks as tasks_mod
        import scraper.triage as triage_mod
        from scraper import models

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        monkeypatch.setattr(
            triage_mod, "run_layer1_triage",
            lambda job: (_ for _ in ()).throw(
                AssertionError("plain rerun must not reach Layer 1")
            ),
        )
        graph_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_graph_job",
            lambda job, **k: graph_calls.append(job.id),
        )
        parent = _prior_job(notes="same instruction")
        job = _running_job(
            ["title", "price", "currency"], lane="", parent=parent,
            notes="same instruction",
        )
        # nav/criteria identical too (the row copies its parent's shape)
        parent.input_mode = "list_page"
        parent.save(update_fields=["input_mode"])

        self._route(monkeypatch, job, env="on", rescrape=True)
        job.refresh_from_db()

        assert graph_calls == [job.id], "plain rerun keeps today's path"
        assert job.triage_lane == ""
        assert _session_rows(job.id, contains="[TRIAGE]") == [], (
            "zero [TRIAGE] rows on a plain rerun (A3 byte-identical)"
        )
        assert job.status == models.ScrapeJob.STATUS_RUNNING

    def test_is_fix_shaped_rerun_keys_on_request_shape(self):
        """A3/W84: the fix-shaped gate keys on the REQUEST SHAPE (row vs
        parent), not the intake channel — MCP/API-created restart rows with
        changed notes/fields are fix-shaped exactly like web-UI ones."""
        import scraper.triage as triage_mod

        parent = _prior_job(notes="old")
        shaped = _running_job(
            ["title", "price", "rating"], lane="", parent=parent,
            notes="also grab the rating",
        )
        plain = _running_job(
            ["title", "price", "currency"], lane="", parent=parent, notes="old",
        )
        assert triage_mod.is_fix_shaped_rerun(shaped) is True
        assert triage_mod.is_fix_shaped_rerun(plain) is False

    def test_lane1_arm_routes_to_project_executor(self, monkeypatch):
        import scraper.tasks as tasks_mod

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        lane_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_project_only_job", lambda job: lane_calls.append(job.id)
        )
        graph_calls = []
        monkeypatch.setattr(
            tasks_mod, "_run_graph_job",
            lambda job, **k: graph_calls.append(job.id),
        )
        job = _running_job(["title", "price"], lane=LANE_PROJECT)

        self._route(monkeypatch, job, env="on", rescrape=True)

        assert lane_calls == [job.id], "a lane-1 stamp routes pre-graph"
        assert graph_calls == [], "the graph never runs for lane 1"

    def test_waiting_approval_after_graph_is_not_escalated(self, monkeypatch):
        """A4/B-F9: after _run_graph_job returns, the router re-fetches the
        row — a graph that parked at the triage-escalation interrupt is
        WAITING_APPROVAL, not FAILED, and must not be escalated on stale
        in-memory state."""
        import scraper.tasks as tasks_mod
        from scraper import models

        monkeypatch.setenv("RERUN_TRIAGE", "on")

        def _graph_parks(job, **k):
            models.ScrapeJob.objects.filter(pk=job.pk).update(
                status=models.ScrapeJob.STATUS_WAITING_APPROVAL
            )

        monkeypatch.setattr(tasks_mod, "_run_graph_job", _graph_parks)
        job = _running_job(["title", "price", "rating"], lane=LANE_SELECTIVE)

        self._route(monkeypatch, job, env="on", rescrape=True)
        job.refresh_from_db()

        assert job.status == models.ScrapeJob.STATUS_WAITING_APPROVAL
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0, (
            "WAITING_APPROVAL rows are the approval gate's, not escalation fodder"
        )


# ────────────────────── source threading (house style) ──────────────────────


def _fn_block(path, name):
    """Source block of a top-level function (house source-threading style)."""
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    i = src.find(f"def {name}(")
    assert i != -1, f"{name} missing from {path}"
    j = src.find("\ndef ", i + 1)
    return src[i : j if j != -1 else len(src)]


class TestThreading:
    def test_state_declares_triage_lane(self):
        """Undeclared keys are stripped by langgraph (wave-36 M7) — the
        stamp must survive into graph state for wave 81."""
        with open(STATE_PY, encoding="utf-8") as fh:
            src = fh.read()
        assert "triage_lane: str" in src

    def test_run_graph_job_threads_triage_lane(self):
        block = _fn_block(TASKS_PY, "_run_graph_job")
        assert "triage_lane" in block, (
            "_run_graph_job must accept + thread triage_lane into initial_state"
        )

    def test_finalize_tail_helper_shared(self):
        """A8: the finalize tail is ONE helper consumed by _finalize_job AND
        the lane executors — not a copy-paste."""
        block = _fn_block(TASKS_PY, "_finalize_job")
        assert "_finalize_job_tail(" in block
        lane1 = _fn_block(TASKS_PY, "_run_project_only_job")
        assert "_finalize_job_tail(" in lane1

    def test_router_runs_inside_invocation_scope(self):
        """A12: the Layer-1 LLM call rides the existing usage-recording
        path — _route_job_lane replaces the _run_graph_job call INSIDE the
        task's `with _invocation_scope(job):` block."""
        block = _fn_block(TASKS_PY, "run_scrape_task")
        i = block.find("with _invocation_scope(job):")
        assert i != -1, "the invocation scope block must stay"
        j = block.find("_route_job_lane(", i)
        assert j != -1 and j > i, "_route_job_lane must run inside the scope"
        # and the direct call is gone (replaced by the router)
        tail = block[i:]
        assert tail.count("_run_graph_job(") == 0, (
            "run_scrape_task must not call _run_graph_job directly anymore"
        )

    def test_dispatch_arms_recheck_mode(self):
        """A12/F11: every dispatch-producing arm in tasks.py re-checks
        triage_mode() at execution time."""
        with open(TASKS_PY, encoding="utf-8") as fh:
            src = fh.read()
        block = _fn_block(TASKS_PY, "_maybe_escalate_lane")
        assert "triage_mode" in block, (
            "_maybe_escalate_lane must re-check the kill switch when it runs"
        )


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
