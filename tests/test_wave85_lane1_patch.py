"""Wave 85 stream B: lane-1 mechanical scraper patch + deterministic test gate.

Context (scratch/wave85/plan.md §3 + plan_fold.md items 2,3,5,6,7,8,10-14):
when lane 1 (``1_project``) re-projects a prior output through a NEW schema,
it additionally patches the production ``scrapers/{slug}/scraper.py`` (via the
pure ``scraper_patch.apply_schema_patch``) so standalone code emits the NEW
schema — gated by a DETERMINISTIC test run of the patched bytes (no LLM).
Every refusal/failure escalates STRAIGHT to lane 3 (``3_patch`` — the
tester-first lane), bypassing lane 2 (lane 2 can ship the projected OUTPUT
but cannot fix the code; a lane-2 success would end the chain with a
still-old-schema scraper).

Fold dispositions pinned here:
- #2  site = find_site(job.url); None → fail + escalate lane 3 ("no Site row
      — tester unbounded"); the tester is NEVER called.
- #3  sample scoping: ``--sample`` argparse support string-check on the
      patched source → cli_args ["--sample"] / [].
- #5  ONE Step row phase="testing" (graph._notify_phase seam) on the ACTIVE
      patch path only: RUNNING at test start → done on pass / failed on
      failure. Not on already-applied, not on skip paths, not under the kill
      switch.
- #6  same-site concurrent patch = last-writer-wins (noted in the decision).
- #7  tester gate = terror OR zero fresh rows OR a chip substantively present
      in the PROJECTED rows but absent in ALL fresh rows (patch-regression
      signal — NOT every-chip-in-fresh-rows).
- #8  production scraper.py ABSENT → skip patch+test with an honest
      decision record, CONTINUE to the publish path (fast COMPLETED). NOT an
      escalation (escalation is for patch-REFUSAL classes).
- #9  already-applied requires BOTH the stamp and byte identity (embedded
      md5); bytes changed under a matching stamp → cut + re-patch + re-test.
- #11 budget = min(LANE1_TEST_BUDGET_SECONDS, remaining celery soft window);
      non-positive → feature-off skip (honest record, still COMPLETED).
- #12 timeout/transport-class tester errors are labeled "inconclusive" in
      the decision block; escalation still fires.
- #13 candidate FM key best-effort deleted on tester failure/escalation.

RED-FIRST NOTE: written BEFORE the implementation — tasks.py has no
``_lane1_code_patch_enabled`` / ``_lane1_test_budget``, ``_run_project_only_job``
never touches scraper bytes, and ``run_existing_scraper`` takes no
``timeout_seconds``/``cli_args`` kwargs. That is the point.

Run (single suite at a time — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave85_lane1_patch.py -q'
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import types
from datetime import datetime, timezone as dt_tz
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]

LANE_REEXTRACT = "2_reextract"
LANE_PATCH = "3_patch"

URL = "https://w85-lane1.example/products"
SLUG = "w85-lane1-example"
PROD_KEY = f"scrapers/{SLUG}/scraper.py"
PRIOR_KEY = f"scrapers/{SLUG}/output_2026-11-01_000000.json"

ANCHOR_LINE = "json.dump(output, f, indent=2)"

# One-anchor synthetic production scraper (patchable by stream A's module).
# Never executed here — the tester is stubbed.
SCRAPER_SOURCE = '''\
import json

OUTPUT_KEY = "products"
output = {"products": [
    {"title": "A", "price": 1.0, "legacy_extra": "x"},
    {"title": "B", "price": 2.0, "legacy_extra": "y"},
]}

f = open("output_example.json", "w")
''' + ANCHOR_LINE + "\n"

AMBIGUOUS_SOURCE = SCRAPER_SOURCE.replace(
    ANCHOR_LINE, ANCHOR_LINE + "\n" + ANCHOR_LINE
)

# The prior run's artifact: the schema the job is narrowing down from.
PRIOR_ROWS = {
    "products": [
        {"title": "A", "price": 1.0, "legacy_extra": "x"},
        {"title": "B", "price": 2.0, "legacy_extra": "y"},
    ]
}
# Fresh rows from the patched scraper carrying ALL resolved chips (pass).
FRESH_ROWS = {
    "products": [
        {"title": "A", "price": 1.0},
        {"title": "B", "price": 2.0},
    ]
}
FRESH_ROWS_MISSING_PRICE = {"products": [{"title": "A"}, {"title": "B"}]}


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


# ───────────────────────────── FM stand-in ──────────────────────────────────


class _FakeFM:
    """In-memory src.artifacts stand-in (wave-43 FakeFM pattern)."""

    def __init__(self, initial=None):
        self.files: dict[str, str] = {
            k: (v if isinstance(v, str) else json.dumps(v))
            for k, v in (initial or {}).items()
        }
        self.writes: list[str] = []
        self.deleted: list[str] = []

    def install(self, monkeypatch):
        import src.artifacts as artifacts

        for name in (
            "write", "write_text", "write_json", "read", "read_text",
            "read_json", "exists", "list_keys", "latest_output_key", "delete",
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
        return self._write(key, json.dumps(obj, indent=2, ensure_ascii=False))

    def _read(self, key, timeout=None):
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

    def _delete(self, key, timeout=None):
        self.deleted.append(key)
        return self.files.pop(key, None) is not None


# ─────────────────────────── setup helpers ─────────────────────────────────


def _make_site(**extra):
    from scraper import models

    kw = dict(
        url=URL,
        slug=SLUG,
        status="complete",
        has_scraper=True,
        default_scraper_path=PROD_KEY,
        scraping_method="playwright",
    )
    kw.update(extra)
    return models.Site.objects.create(**kw)


def _prior_job(**extra):
    from scraper import models

    kw = dict(
        url=URL,
        status=models.ScrapeJob.STATUS_COMPLETED,
        input_mode="list_page",
        page_type="product",
        target_fields=["title", "price", "legacy_extra"],
        output_file=PRIOR_KEY,
        product_count=2,
        completed_at=datetime(2026, 11, 1, tzinfo=dt_tz.utc),
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _lane1_job(chips=("title", "price"), parent=None, **extra):
    from scraper import models

    kw = dict(
        url=URL,
        status=models.ScrapeJob.STATUS_RUNNING,
        input_mode="list_page",
        page_type="product",
        target_fields=list(chips),
        parent_job=parent,
        triage_lane="1_project",
        fields_unavailable=[],
        notes="",
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _base_fm(monkeypatch, extra=None):
    fm = _FakeFM({PRIOR_KEY: PRIOR_ROWS})
    for k, v in (extra or {}).items():
        fm.files[k] = v if isinstance(v, str) else json.dumps(v)
    fm.install(monkeypatch)
    return fm


def _run_lane1(monkeypatch, tmp_path, job, exec_result):
    """Run _run_project_only_job with the shared exec primitive stubbed.

    Returns the recorded (scraper_key, timeout_seconds, cli_args) calls —
    empty when the tester was never invoked."""
    import scraper.scraper_exec as se
    import scraper.tasks as tasks_mod
    from django.test.utils import override_settings

    calls: list[dict] = []

    def _stub(site, scraper_key=None, timeout_seconds=None, cli_args=None):
        calls.append({
            "scraper_key": scraper_key,
            "timeout_seconds": timeout_seconds,
            "cli_args": list(cli_args or []),
        })
        return exec_result

    monkeypatch.setattr(se, "run_existing_scraper", _stub)
    with patch.object(tasks_mod, "dispatch_scrape_job"):
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            tasks_mod._run_project_only_job(job)
    return calls


def _decision(fm) -> dict:
    return json.loads(
        fm.files[f"scrapers/{SLUG}/analysis/triage_decision.json"]
    )


def _patch_block(fm) -> dict:
    return (_decision(fm).get("wave85_patch") or {})


def _step(job):
    from scraper import models

    return models.Step.objects.filter(job=job, phase="testing").first()


def _escalated(job):
    from scraper import models

    return models.ScrapeJob.objects.filter(parent_job=job).first()


# ═════════════════════ the lane-1 patch path (integration) ═════════════════


class TestLane1Patch:
    def _setup(self, monkeypatch, source=SCRAPER_SOURCE, chips=("title", "price")):
        _make_site()
        prior = _prior_job()
        fm = _base_fm(monkeypatch, {PROD_KEY: source})
        job = _lane1_job(chips, parent=prior)
        return job, prior, fm

    def test_promote_on_pass(self, monkeypatch, tmp_path):
        """Clean patch + passing tester → production md5 CHANGES, restore
        key holds the PRE-patch bytes, candidate + test report exist, the
        projected output is published, COMPLETED, Step("testing") done, and
        the decision carries the wave85_patch block."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        # production md5 CHANGED and the new bytes carry the patch stamp
        prod = fm.files[PROD_KEY]
        assert prod != SCRAPER_SOURCE
        assert "# _SCHEMA_PRUNE_APPLIED:" in prod
        assert _md5(prod) != _md5(SCRAPER_SOURCE)
        # restore key = the PRE-patch bytes
        restore_key = f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85prepatch.py"
        assert fm.files.get(restore_key) == SCRAPER_SOURCE
        # candidate + test report exist
        cand_key = f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85candidate.py"
        report_key = f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85test.json"
        assert fm.files.get(cand_key) == prod, "candidate == promoted bytes"
        assert report_key in fm.files
        report = json.loads(fm.files[report_key])
        assert report["verdict"] == "pass"
        assert report["rows"] == 2
        # projected output published, COMPLETED, count honest
        assert job.output_file and job.output_file.startswith(
            f"scrapers/{SLUG}/output_"
        )
        assert job.output_file != PRIOR_KEY
        assert job.product_count == 2
        # Step("testing") DONE
        step = _step(job)
        assert step is not None and step.status == "done"
        # the tester was called on the CANDIDATE key with a positive budget
        assert calls and calls[0]["scraper_key"] == cand_key
        assert (calls[0]["timeout_seconds"] or 0) > 0
        # decision wave85_patch block
        block = _patch_block(fm)
        assert block["attempted"] is True
        assert block["applied"] is True
        assert block["already_applied"] is False
        assert block["promoted"] is True
        assert block["scraper_md5_before"] == _md5(SCRAPER_SOURCE)
        assert block["scraper_md5_after"] == _md5(prod)
        assert block["tester"]["verdict"] == "pass"
        assert block["tester"]["mode"] == "full", (
            "no --sample support in the source → full run"
        )
        assert block["restore_key"] == restore_key
        # no escalation row minted
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0

    def test_patch_refusal_escalates_lane3(self, monkeypatch, tmp_path):
        """Ambiguous anchor (2 json.dump anchors) → FAILED, production md5
        UNCHANGED, no projected publish, silent escalation to lane 3
        (triage_lane="3_patch"), no candidate left behind, tester not run."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch, source=AMBIGUOUS_SOURCE)
        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert job.status == models.ScrapeJob.STATUS_FAILED
        assert calls == [], "the tester must never run on a refusal"
        assert fm.files[PROD_KEY] == AMBIGUOUS_SOURCE, "md5 invariant holds"
        assert not any(
            k.startswith(f"scrapers/{SLUG}/output_") and k != PRIOR_KEY
            for k in fm.writes
        ), "nothing projected/published on a refusal"
        assert f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85candidate.py" \
            not in fm.files, "no candidate staged on a refusal"
        esc = _escalated(job)
        assert esc is not None and esc.triage_lane == LANE_PATCH
        assert _step(job) is not None and _step(job).status == "failed"

    @pytest.mark.parametrize(
        "exec_result, rows_want",
        [
            ((None, 0, "service refused"), 0),          # transport error
            (({"products": []}, 0, None), 0),           # zero fresh rows
            ((FRESH_ROWS_MISSING_PRICE, 2, None), 2),   # chip regressed
        ],
        ids=["terror", "zero-rows", "missing-chip"],
    )
    def test_tester_failure_escalates_lane3(
        self, monkeypatch, tmp_path, exec_result, rows_want
    ):
        """Tester failure (terror / zero rows / missing chip) → FAILED +
        md5 unchanged + candidate CLEANED + lane-3 escalation. Never ships
        untested bytes."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        calls = _run_lane1(monkeypatch, tmp_path, job, exec_result)
        job.refresh_from_db()

        assert calls, "the tester ran"
        assert job.status == models.ScrapeJob.STATUS_FAILED
        assert fm.files[PROD_KEY] == SCRAPER_SOURCE, "md5 unchanged"
        assert f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85candidate.py" \
            not in fm.files, "fold #13: candidate cleaned"
        assert f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85test.json" \
            in fm.files, "the test report is honest evidence"
        esc = _escalated(job)
        assert esc is not None and esc.triage_lane == LANE_PATCH
        step = _step(job)
        assert step is not None and step.status == "failed"
        # the report labels transport-class terrors inconclusive (fold #12)
        report = json.loads(
            fm.files[f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85test.json"]
        )
        if exec_result[2]:
            assert report["verdict"] == "inconclusive"
        else:
            assert report["verdict"] == "fail"

    def test_site_none_escalates_lane3_tester_never_called(
        self, monkeypatch, tmp_path
    ):
        """Fold #2: no Site row → the tester is UNBOUNDED (no slug) — fail +
        escalate lane 3 before anything runs."""
        from scraper import models

        prior = _prior_job()
        fm = _base_fm(monkeypatch, {PROD_KEY: SCRAPER_SOURCE})
        job = _lane1_job(parent=prior)
        assert models.Site.objects.filter(url=URL.rstrip("/")).count() == 0

        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert calls == [], "tester never called without a Site row"
        assert job.status == models.ScrapeJob.STATUS_FAILED
        esc = _escalated(job)
        assert esc is not None and esc.triage_lane == LANE_PATCH
        assert "no Site row" in (job.error_message or "")
        assert fm.files[PROD_KEY] == SCRAPER_SOURCE, "md5 invariant holds"

    def test_no_production_scraper_skips_fast_completed(
        self, monkeypatch, tmp_path
    ):
        """Fold #8: production scraper.py ABSENT → skip patch+test with an
        honest decision record and CONTINUE to the publish path (fast
        COMPLETED). NOT an escalation; no Step row."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        fm.files.pop(PROD_KEY)  # no production scraper staged
        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert calls == [], "nothing to test without production bytes"
        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0
        assert _step(job) is None, "no Step row on the skip path"
        block = _patch_block(fm)
        assert block["attempted"] is True
        assert block["applied"] is False
        assert block["no_production_scraper"] is True
        # the projected output IS still published (today's fast path)
        assert job.output_file and job.output_file.startswith(
            f"scrapers/{SLUG}/output_"
        )

    def test_already_applied_skips_test(self, monkeypatch, tmp_path):
        """Fold #9: a production scraper already carrying THIS contract's
        stamp + byte identity was patched+tested by a prior run → skip the
        test run entirely (fold #9 md5 requires BOTH stamp and bytes)."""
        from scraper import models
        from scraper.scraper_patch import apply_schema_patch
        from src.field_mapping import (
            rename_map_from_mapping,
            resolve_mapping,
            resolved_fields_from_mapping,
        )

        job, prior, fm = self._setup(monkeypatch)
        mapping, _w = resolve_mapping(
            list(job.target_fields), job.page_type or "product", llm_fn=None
        )
        resolved = resolved_fields_from_mapping({"mapping": mapping}) or list(
            job.target_fields
        )
        assert rename_map_from_mapping({"mapping": mapping}) == {}
        patched, reason = apply_schema_patch(SCRAPER_SOURCE, mapping, resolved)
        assert reason == "" and patched is not None
        fm.files[PROD_KEY] = patched

        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert calls == [], "already-applied must NOT re-run the tester"
        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert fm.files[PROD_KEY] == patched, "md5 unchanged"
        assert _step(job) is None, "no fresh Step row without a test run"
        block = _patch_block(fm)
        assert block["already_applied"] is True
        assert block["applied"] is False
        assert block["attempted"] is True
        assert block["stamp"], "the stamp is recorded"
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0

    def test_bytes_changed_under_stamp_repatches(
        self, monkeypatch, tmp_path
    ):
        """Fold #9: bytes mutated under a matching stamp → NOT already-
        applied — cut the stale block, re-patch, re-test, promote."""
        from scraper import models
        from scraper.scraper_patch import SCHEMA_PRUNE_MARKER, apply_schema_patch
        from src.field_mapping import (
            resolve_mapping,
            resolved_fields_from_mapping,
        )

        job, prior, fm = self._setup(monkeypatch)
        mapping, _w = resolve_mapping(
            list(job.target_fields), job.page_type or "product", llm_fn=None
        )
        resolved = resolved_fields_from_mapping({"mapping": mapping}) or list(
            job.target_fields
        )
        patched, _ = apply_schema_patch(SCRAPER_SOURCE, mapping, resolved)
        mutated = patched.replace('"A"', '"Z"')
        assert mutated != patched and SCHEMA_PRUNE_MARKER in mutated
        fm.files[PROD_KEY] = mutated
        before = _md5(mutated)

        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert len(calls) == 1, "re-patch → re-test"
        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        prod = fm.files[PROD_KEY]
        assert prod != mutated, "the stale bytes were replaced"
        assert prod.count(SCHEMA_PRUNE_MARKER) == 1
        assert _md5(prod) != before
        block = _patch_block(fm)
        assert block["already_applied"] is False
        assert block["applied"] is True
        assert block["promoted"] is True
        assert block["scraper_md5_after"] == _md5(prod)

    def test_lane1_code_patch_off_inert(self, monkeypatch, tmp_path):
        """Kill switch: LANE1_CODE_PATCH=0 → lane 1 byte-identical to today:
        no patch, no candidate/restore/report keys, no Step rows, the
        production md5 untouched, and NO wave85_patch key in the decision."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        monkeypatch.setenv("LANE1_CODE_PATCH", "0")
        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert calls == []
        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert fm.files[PROD_KEY] == SCRAPER_SOURCE, "md5 untouched"
        assert not any(".w85" in k for k in fm.writes), "no wave-85 artifacts"
        assert _step(job) is None, "no Step rows under the kill switch"
        assert "wave85_patch" not in _decision(fm), (
            "the decision block is byte-identical to today's under off"
        )
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0

    def test_budget_seconds_honored(self, monkeypatch, tmp_path):
        """Fold #11: the bounded wall is LANE1_TEST_BUDGET_SECONDS (when no
        celery soft window applies — claimed_at is None here) and it is
        passed to run_existing_scraper as timeout_seconds."""
        job, prior, fm = self._setup(monkeypatch)
        monkeypatch.setenv("LANE1_TEST_BUDGET_SECONDS", "123")
        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert calls and calls[0]["timeout_seconds"] == 123.0
        assert job.status == "completed"

    def test_budget_nonpositive_skips_patch_and_test(
        self, monkeypatch, tmp_path
    ):
        """Fold #11: a non-positive budget → feature-off skip: no test run,
        nothing promoted (md5 untouched), honest record, still COMPLETED
        via today's publish path."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        monkeypatch.setenv("LANE1_TEST_BUDGET_SECONDS", "0")
        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert calls == []
        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert fm.files[PROD_KEY] == SCRAPER_SOURCE, "md5 untouched"
        assert f"scrapers/{SLUG}/jobs/scraper-{job.id}.w85candidate.py" \
            not in fm.files
        assert _step(job) is None
        block = _patch_block(fm)
        assert block["attempted"] is True
        assert block["applied"] is False
        assert block["refusal_reason"] == "budget-off"
        assert models.ScrapeJob.objects.filter(parent_job=job).count() == 0

    def test_reorder_only_contract_repatches(self, monkeypatch, tmp_path):
        """Fold #1: the stamp is ORDER-SENSITIVE on resolved_fields — a
        reorder-only contract on an already-patched scraper produces a
        DIFFERENT stamp → NOT already-applied: re-patch + re-test."""
        from scraper import models
        from scraper.scraper_patch import apply_schema_patch
        from src.field_mapping import (
            resolve_mapping,
            resolved_fields_from_mapping,
        )

        job, prior, fm = self._setup(
            monkeypatch, chips=("price", "title")
        )
        # stage the OTHER contract's patched bytes (title-first stamp)
        old_mapping, _w = resolve_mapping(
            ["title", "price"], "product", llm_fn=None
        )
        old_resolved = resolved_fields_from_mapping(
            {"mapping": old_mapping}
        ) or ["title", "price"]
        patched_old, _ = apply_schema_patch(
            SCRAPER_SOURCE, old_mapping, old_resolved
        )
        fm.files[PROD_KEY] = patched_old

        calls = _run_lane1(monkeypatch, tmp_path, job, (FRESH_ROWS, 2, None))
        job.refresh_from_db()

        assert len(calls) == 1, "different stamp → re-patch + re-test"
        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        block = _patch_block(fm)
        assert block["already_applied"] is False
        assert block["applied"] is True
        prod = fm.files[PROD_KEY]
        assert prod != patched_old, "the reordered block was re-inserted"
        # the projected artifact obeys the new order
        new_rows = json.loads(fm.files[job.output_file])["products"]
        assert list(new_rows[0].keys())[:2] == ["price", "title"]


# ═════════════════════ escalation override (fold, plan §0.1) ═══════════════


class TestEscalateOverride:
    def _failed_lane1_job(self, error="lane 1 patch refusal: no-anchor"):
        from scraper import models

        return models.ScrapeJob.objects.create(
            url=URL,
            status=models.ScrapeJob.STATUS_FAILED,
            input_mode="list_page",
            page_type="product",
            target_fields=["title", "price"],
            triage_lane="1_project",
            error_message=error,
            completed_at=datetime(2026, 12, 1, tzinfo=dt_tz.utc),
        )

    def test_default_call_maps_lane1_to_lane2(self, monkeypatch):
        """Regression contract: the DEFAULT call keeps today's silent
        1→2 hop exactly (pre-existing bounded failures)."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = self._failed_lane1_job()
        seen = {}
        monkeypatch.setattr(
            tasks_mod, "dispatch_scrape_job",
            lambda job_id, **kw: seen.update(new_id=job_id, kwargs=kw),
        )
        out = tasks_mod._maybe_escalate_lane(job)

        assert out is not None
        new = models.ScrapeJob.objects.get(pk=seen["new_id"])
        assert new.triage_lane == LANE_REEXTRACT

    def test_override_routes_lane1_to_lane3(self, monkeypatch):
        """The wave-85 arms pass next_lane_override=LANE_PATCH: patch
        refusals and tester failures bypass lane 2 (a lane-2 success cannot
        fix the code)."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = self._failed_lane1_job()
        seen = {}
        monkeypatch.setattr(
            tasks_mod, "dispatch_scrape_job",
            lambda job_id, **kw: seen.update(new_id=job_id, kwargs=kw),
        )
        out = tasks_mod._maybe_escalate_lane(
            job, next_lane_override=LANE_PATCH
        )

        assert out is not None
        new = models.ScrapeJob.objects.get(pk=seen["new_id"])
        assert new.triage_lane == LANE_PATCH
        assert new.parent_job_id == job.id
        assert seen["kwargs"].get("rescrape") is True

    def test_override_never_touches_gate_branches(self, monkeypatch):
        """An override must NOT convert the lane-3 → 4 APPROVAL gate into a
        silent mint: a failed lane-3 row stays gated (WAITING_APPROVAL)."""
        import scraper.tasks as tasks_mod
        from scraper import models

        job = models.ScrapeJob.objects.create(
            url=URL,
            status=models.ScrapeJob.STATUS_FAILED,
            input_mode="list_page",
            page_type="product",
            target_fields=["title", "price"],
            triage_lane=LANE_PATCH,
            error_message="tester bound exhausted",
            completed_at=datetime(2026, 12, 1, tzinfo=dt_tz.utc),
        )
        seen = {}
        monkeypatch.setattr(
            tasks_mod, "dispatch_scrape_job",
            lambda job_id, **kw: seen.update(new_id=job_id),
        )
        out = tasks_mod._maybe_escalate_lane(
            job, next_lane_override="4_selective"
        )

        assert out is None
        assert "new_id" not in seen
        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_WAITING_APPROVAL


# ═══════════ run_existing_scraper additive params (byte-identical) ═════════


class TestRunExistingScraperParams:
    def _browser_site(self):
        return _make_site()

    def _ok_scrape_result(self, payload, output_name="output_2026-12-03_090000.json"):
        from agents.tools.browser_http import ScrapeResult

        res = ScrapeResult()
        res.ok = True
        res.data = {
            "output_content": json.dumps(payload),
            "output_name": output_name,
            "product_count": 99,
        }
        return res

    def test_defaults_byte_identical(self, monkeypatch):
        """Omitted params → exactly today's browser arm: min(3600, 1200)
        = 1200 synchronous hold and args []."""
        import scraper.scraper_exec as se
        from agents.tools import browser_http

        self._browser_site()
        fm = _base_fm(
            monkeypatch,
            {
                PROD_KEY: SCRAPER_SOURCE,
                f"scrapers/{SLUG}/input_urls.json": json.dumps(
                    {"urls": [f"{URL}/p/1"]}
                ),
            },
        )
        captured = {}

        def _fake_post(url, payload, *, timeout, **k):
            captured["payload"] = payload
            captured["timeout"] = timeout
            return self._ok_scrape_result(FRESH_ROWS)

        monkeypatch.setattr(browser_http, "post_scrape_with_retry", _fake_post)

        site = types.SimpleNamespace(
            slug=SLUG,
            url=URL,
            scraping_method="playwright",
            default_scraper_path=PROD_KEY,
            input_urls=[f"{URL}/p/1"],
            needs_akamai_bypass=False,
        )
        payload, count, error = se.run_existing_scraper(site)

        assert error is None and count == 2
        assert captured["payload"]["timeout"] == 1200, (
            "omitted param → today's min(3600, 1200) hold"
        )
        assert captured["payload"]["args"] == []
        assert captured["timeout"] == 1260, "client timeout = hold + 60"

    def test_explicit_timeout_and_args_honored(self, monkeypatch):
        """timeout_seconds=600 / cli_args=["--sample"] flow into the POST
        payload (hold 600 ≤ 1200, args passed through, client timeout 660)."""
        import scraper.scraper_exec as se
        from agents.tools import browser_http

        fm = _base_fm(
            monkeypatch,
            {
                PROD_KEY: SCRAPER_SOURCE,
                f"scrapers/{SLUG}/input_urls.json": json.dumps(
                    {"urls": [f"{URL}/p/1"]}
                ),
            },
        )
        captured = {}

        def _fake_post(url, payload, *, timeout, **k):
            captured["payload"] = payload
            captured["timeout"] = timeout
            return self._ok_scrape_result(FRESH_ROWS)

        monkeypatch.setattr(browser_http, "post_scrape_with_retry", _fake_post)

        site = types.SimpleNamespace(
            slug=SLUG,
            url=URL,
            scraping_method="playwright",
            default_scraper_path=PROD_KEY,
            input_urls=[f"{URL}/p/1"],
            needs_akamai_bypass=False,
        )
        payload, count, error = se.run_existing_scraper(
            site, timeout_seconds=600, cli_args=["--sample"]
        )

        assert error is None and count == 2
        assert captured["payload"]["timeout"] == 600
        assert captured["payload"]["args"] == ["--sample"]
        assert captured["timeout"] == 660

    def test_local_arm_appends_args_and_timeout(self, monkeypatch):
        """The local arm appends cli_args to the command and honors
        timeout_seconds (default stays 3600)."""
        import scraper.scraper_exec as se

        fm = _base_fm(monkeypatch, {PROD_KEY: SCRAPER_SOURCE})
        seen = {}

        class _FakeSubprocess:
            @staticmethod
            def run(args, **kwargs):
                seen["args"] = args
                seen["kwargs"] = kwargs
                out = os.path.join(
                    kwargs["cwd"], "output_2026-12-03_130000.json"
                )
                with open(out, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(FRESH_ROWS))
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(se, "subprocess", _FakeSubprocess)

        site = types.SimpleNamespace(
            slug=SLUG,
            url=URL,
            scraping_method="requests",
            default_scraper_path=PROD_KEY,
            input_urls=[],
            needs_akamai_bypass=False,
        )
        payload, count, error = se.run_existing_scraper(
            site, timeout_seconds=123, cli_args=["--sample"]
        )

        assert error is None and count == 2
        assert seen["kwargs"]["timeout"] == 123
        assert seen["args"][:2] == ["python3", seen["args"][1]]
        assert seen["args"][2:] == ["--sample"], "cli_args appended"

    def test_local_arm_default_timeout_unchanged(self, monkeypatch):
        import scraper.scraper_exec as se

        _base_fm(monkeypatch, {PROD_KEY: SCRAPER_SOURCE})
        seen = {}

        class _FakeSubprocess:
            @staticmethod
            def run(args, **kwargs):
                seen["kwargs"] = kwargs
                out = os.path.join(
                    kwargs["cwd"], "output_2026-12-03_130000.json"
                )
                with open(out, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(FRESH_ROWS))
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(se, "subprocess", _FakeSubprocess)

        site = types.SimpleNamespace(
            slug=SLUG,
            url=URL,
            scraping_method="requests",
            default_scraper_path=PROD_KEY,
            input_urls=[],
            needs_akamai_bypass=False,
        )
        payload, count, error = se.run_existing_scraper(site)

        assert error is None and count == 2
        assert seen["kwargs"]["timeout"] == 3600, "local default stays 3600"


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
