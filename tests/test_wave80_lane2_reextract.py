"""Wave 80: lane 2 (RE-EXTRACT) via the shared scraper execution primitive.

Context (plan §7 + AMENDMENTS A2/A9/A12): when Layer 1 believes the newly
asked field is ALREADY captured by the existing scraper, lane 2 runs that
scraper UNCHANGED (bytes untouched — no writer, no tester, no graph) and
re-projects the fresh output through the new schema. The execution core is
lifted out of the synchronous ``site_rerun`` view into
``webapp/scraper/scraper_exec.run_existing_scraper`` so the view and the
lane task share ONE implementation (double-maintenance is the attack the
plan's OPEN QUESTION 3 names).

Amendment mechanics pinned here:

- **A2** lane-2 scraper binding is lineage-bound: the SOURCE job's per-job
  artifact ``scrapers/{slug}/jobs/scraper-{source_id}.py`` is preferred
  when present; the FM production ``scraper.py`` is the logged fallback —
  never newest-wins.
- **A9/F8** the lane executor stamps ``started_at`` and emits
  ``[TRIAGE-EXEC]`` SessionLog heartbeat rows (otherwise the run is a
  bounded corpse window invisible to the Q5 redrive predicate).
- **A12** on success the finalize stamps
  ``job.field_mapping["resolved_fields"]`` = the projected superset AND
  refreshes the Site field-mapping cache — the mapper GROWS instead of
  being reset.
- Escalation to lane 3 is SILENT (bounded → bounded) and finalizes the
  failed row BEFORE the dispatch (B-F9), re-checking ``triage_mode() !=
  "off"`` at execution time (A12/F11 — pinned in wave 79's file).

RED-FIRST NOTE: written BEFORE the implementation —
``scraper.scraper_exec`` does not exist (ModuleNotFoundError), tasks.py has
no ``_run_reextract_job``, the router has no lane-2 arm, and the model has
no ``triage_lane`` column (TypeError on create). That is the point.

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave80_lane2_reextract.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes)
════════════════════════════════════════════════════════════════════════════

1. CREATE webapp/scraper/scraper_exec.py — the shared primitive, lifted
   VERBATIM from views.site_rerun's two arms (2097-2253):

       import subprocess  # module-level so tests can monkeypatch it

       BROWSER_METHODS = {"undetected_chromedriver", "seleniumbase_uc",
                          "playwright", "undetected_chromedriver_scraper",
                          "stealth_browser", "uc_chrome"}

       def _gate_rerun_output(data):
           # relocated verbatim from views.py:128 (views may re-import it;
           # the AUTHORITY lives here).

       def run_existing_scraper(site, scraper_key=None):
           # -> (output_payload | None, product_count, error)
           #
           # key = scraper_key or site.default_scraper_path
           # _source = _fm_read_text(key) or ""
           # BROWSER arm (site.scraping_method in BROWSER_METHODS):
           #   stage sibling files from FM (input_urls.json /
           #   discovery_config.json) with the wave-14 full-host seed
           #   filter; POST {service_url}/scrape with payload
           #   {scraper_source: _source, scraper_name: basename(key),
           #    extra_files, args: [], timeout: min(3600, 1200),
           #    max_retries: 1} via lazy agents.tools.browser_http
           #   .post_scrape_with_retry(url, payload,
           #   timeout=payload_timeout + 60); env_overrides cloak when the
           #   site needs akamai bypass; gate + count + publish the output
           #   to FM scrapers/{slug}/{output_name}; non-ok -> (None, 0,
           #   error).
           # LOCAL arm: tempfile staging + subprocess.run(["python3",
           #   staged], capture_output=True, text=True, timeout=3600,
           #   cwd=staging_dir); newest output_*.json picked up, gated,
           #   published; any failure -> (None, 0, error).
           # Never raises — errors come back in the tuple.

2. MODIFY webapp/scraper/views.py ``site_rerun``: both arms delegate to
   run_existing_scraper (behavior-identical — its redirect/messages flow is
   kept; only the execution core moves).

3. MODIFY webapp/scraper/tasks.py — CREATE the lane-2 executor:

       def _run_reextract_job(job) -> None:
           # [A9] conditional started_at stamp at entry (never resurrect a
           # terminal row — _finalize_job_tail discipline, wave 79).
           # [A9/F8] [TRIAGE-EXEC] SessionLog heartbeat rows at entry and
           # around the execution call.
           # site = site_match.find_site(job.url); None -> FAILED honest.
           # A2 binding: source = triage._source_job(job); prefer
           #   scrapers/{slug}/jobs/scraper-{source.id}.py in FM, else
           #   site.default_scraper_path (log the fallback).
           # payload, count, error = scraper_exec.run_existing_scraper(
           #     site, scraper_key=bound_key)
           # Bounded failures -> FAILED + _maybe_escalate_lane(job) (lane 3):
           #   error truthy, count == 0, OR the newly-required field key
           #   absent across ALL rows (Layer 1's belief falsified).
           # Success -> lane-1 projection discipline (resolve via
           #   resolve_mapping(..., llm_fn=None), new timestamped output
           #   key, never overwrite) + COMPLETED via _finalize_job_tail.
           # [A12] stamp job.field_mapping = {"mapping": ...,
           #   "resolved_fields": projected superset, ...} and refresh
           #   Site.field_mapping_cache[content_hash_for(chips, page_type)]
           #   with the same blob (the mapper grows).
           # Publish the A1 triage_decision to FM analysis/.
           # scraper.py bytes are NEVER written (md5 invariant).

4. MODIFY the wave-79 router: lane 2 -> _run_reextract_job(job) (replacing
   the W79 placeholder arm; the placeholder stays only for lane 3 until
   wave 81).

MUST-NOT (plan §7 + brief): site_rerun's redirect/messages contract
unchanged; no writer/tester/graph involvement in lane 2; no new env vars;
do not modify existing tests; do not touch W81 files (stream C).
════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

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

VIEWS_PY = os.path.join(ROOT, "webapp", "scraper", "views.py")
TASKS_PY = os.path.join(ROOT, "webapp", "scraper", "tasks.py")

LANE_REEXTRACT = "2_reextract"
LANE_PATCH = "3_patch"

URL = "https://w80-lane2.example/products"
SLUG = "w80-lane2-example"
PROD_SCRAPER_KEY = f"scrapers/{SLUG}/scraper.py"
PROD_SCRAPER_BYTES = "# PRODUCTION SCRAPER v3\n"
PRIOR_KEY = f"scrapers/{SLUG}/output_2026-11-01_000000.json"

# Fresh rows carrying the newly re-added field everywhere.
ROWS_WITH_NEW_FIELD = {
    "products": [
        {"title": "Book A", "price": 51.77, "availability": "In stock"},
        {"title": "Book B", "price": 53.74, "availability": "In stock"},
        {"title": "Book C", "price": 50.10, "availability": "Out of stock"},
    ]
}
ROWS_WITHOUT_NEW_FIELD = {
    "products": [
        {"title": "Book A", "price": 51.77},
        {"title": "Book B", "price": 53.74},
    ]
}


# ───────────────────────────── FM stand-in ──────────────────────────────────


class _FakeFM:
    """In-memory src.artifacts stand-in (wave-43 FakeFM pattern)."""

    def __init__(self, initial=None):
        self.files: dict[str, str] = {
            k: (v if isinstance(v, str) else json.dumps(v))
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


# ─────────────────────────── setup helpers ─────────────────────────────────


def _make_site(**extra):
    from scraper import models

    kw = dict(
        url=URL,
        slug=SLUG,
        status="complete",
        has_scraper=True,
        default_scraper_path=PROD_SCRAPER_KEY,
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
        target_fields=["title", "price"],
        output_file=PRIOR_KEY,
        product_count=2,
        completed_at=datetime(2026, 11, 1, tzinfo=dt_tz.utc),
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _lane2_job(chips, parent, **extra):
    from scraper import models

    kw = dict(
        url=URL,
        status=models.ScrapeJob.STATUS_RUNNING,
        input_mode="list_page",
        page_type="product",
        target_fields=chips,
        parent_job=parent,
        triage_lane=LANE_REEXTRACT,
        fields_unavailable=[],
        notes="also grab availability",
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _base_fm(monkeypatch, extra=None):
    fm = _FakeFM({
        PROD_SCRAPER_KEY: PROD_SCRAPER_BYTES,
        PRIOR_KEY: ROWS_WITHOUT_NEW_FIELD,
        f"scrapers/{SLUG}/input_urls.json": json.dumps(
            {"urls": [f"{URL}/p/1", f"{URL}/p/2"]}
        ),
    })
    for k, v in (extra or {}).items():
        fm.files[k] = v if isinstance(v, str) else json.dumps(v)
    fm.install(monkeypatch)
    return fm


def _run_lane2(monkeypatch, tmp_path, job, exec_result):
    """Run _run_reextract_job with the shared primitive stubbed."""
    import scraper.scraper_exec as se
    import scraper.tasks as tasks_mod
    from django.test.utils import override_settings

    if exec_result is not None:
        monkeypatch.setattr(
            se, "run_existing_scraper",
            lambda site, scraper_key=None: exec_result,
        )
    with patch.object(tasks_mod, "dispatch_scrape_job"):
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            tasks_mod._run_reextract_job(job)


def _ok_scrape_result(payload, output_name="output_2026-12-02_120000.json"):
    from agents.tools.browser_http import ScrapeResult

    res = ScrapeResult()
    res.ok = True
    res.data = {
        "output_content": json.dumps(payload),
        "output_name": output_name,
        "product_count": 99,  # the service's UNGATED count — must be recomputed
    }
    return res


# ───────────────────── TestSharedExec: the primitive ────────────────────────


class TestSharedExec:
    def test_browser_method_posts_to_service(self, monkeypatch):
        """The browser arm POSTs the scraper SOURCE read from FM, sibling
        files staged from FM, and the W8 synchronous-hold cap (timeout ≤
        1200s, max_retries=1 — no crash-retry ladder on a user-facing
        hold). The shipped count is RECOMPUTED from the gated payload, not
        the service's own product_count."""
        import scraper.scraper_exec as se
        from agents.tools import browser_http

        _make_site()
        fm = _base_fm(monkeypatch)
        captured = {}

        def _fake_post(url, payload, *, timeout, **k):
            captured["url"] = url
            captured["payload"] = payload
            captured["timeout"] = timeout
            return _ok_scrape_result(ROWS_WITH_NEW_FIELD)

        monkeypatch.setattr(browser_http, "post_scrape_with_retry", _fake_post)

        out_payload, count, error = se.run_existing_scraper(_site_row())

        assert captured["url"].endswith("/scrape")
        payload = captured["payload"]
        assert payload["scraper_source"] == PROD_SCRAPER_BYTES, (
            "scraper_source is the FM bytes at the bound key"
        )
        assert payload["scraper_name"] == "scraper.py"
        assert payload["timeout"] <= 1200, "the W8 synchronous-hold cap"
        assert payload["max_retries"] == 1
        assert "input_urls.json" in payload["extra_files"], (
            "sibling files staged from FM"
        )
        assert error is None
        assert count == 3, "count recomputed from the GATED payload (3 rows)"
        assert out_payload["products"][0]["title"] == "Book A"
        published = json.loads(
            fm.files[f"scrapers/{SLUG}/output_2026-12-02_120000.json"]
        )
        assert published == ROWS_WITH_NEW_FIELD, (
            "the output is published back to FM"
        )

    def test_local_exec_stages_and_runs(self, monkeypatch):
        """The local arm stages the FM source to a tmp dir, runs it with
        python3 (3600s cap, cwd = staging dir), and picks up the newest
        output_*.json it produced."""
        import scraper.scraper_exec as se

        _make_site(scraping_method="requests")
        _base_fm(monkeypatch)
        seen = {}

        class _FakeSubprocess:
            @staticmethod
            def run(args, **kwargs):
                seen["args"] = args
                seen["kwargs"] = kwargs
                staged = args[1]
                seen["staged_source"] = open(staged, encoding="utf-8").read()
                out = os.path.join(kwargs["cwd"], "output_2026-12-02_130000.json")
                with open(out, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(ROWS_WITH_NEW_FIELD))
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(se, "subprocess", _FakeSubprocess)

        payload, count, error = se.run_existing_scraper(_site_row())

        assert error is None
        assert count == 3
        assert seen["args"][0] == "python3"
        assert seen["staged_source"] == PROD_SCRAPER_BYTES, (
            "the FM source is staged verbatim to the run dir"
        )
        assert seen["kwargs"]["timeout"] == 3600
        assert seen["kwargs"]["cwd"] == os.path.dirname(seen["args"][1])

    def test_gate_rerun_output_lives_in_scraper_exec(self):
        """The output gate relocates WITH the primitive (views re-imports it
        if it still needs it — the authority is scraper_exec)."""
        from scraper.scraper_exec import _gate_rerun_output  # noqa: F401

    def test_site_rerun_view_uses_shared_helper(self):
        """Source threading (plan §1.5): the view becomes a thin caller —
        the execution core (post_scrape_with_retry call, tmp-dir staging)
        no longer lives in views.py's site_rerun."""
        with open(VIEWS_PY, encoding="utf-8") as fh:
            src = fh.read()
        i = src.find("def site_rerun(")
        assert i != -1
        j = src.find("\ndef ", i + 1)
        block = src[i:j if j != -1 else len(src)]
        assert "run_existing_scraper" in block, (
            "site_rerun must delegate to the shared primitive"
        )
        assert "post_scrape_with_retry" not in block, (
            "the browser execution core moves OUT of the view"
        )


def _site_row():
    from scraper import models

    return models.Site.objects.get(slug=SLUG)


# ──────────────────── TestReextractLane: the executor ───────────────────────


class TestReextractLane:
    def _setup(self, monkeypatch, chips=("title", "price", "availability")):
        _make_site()
        prior = _prior_job()
        fm = _base_fm(monkeypatch)
        job = _lane2_job(list(chips), prior)
        return job, prior, fm

    def test_reextract_runs_existing_scraper_unchanged(
        self, monkeypatch, tmp_path
    ):
        """The existing scraper's bytes are untouched and NO writer/tester
        machinery runs — lane 2 is browser+projection only."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        _run_lane2(
            monkeypatch, tmp_path, job, (ROWS_WITH_NEW_FIELD, 3, None)
        )
        job.refresh_from_db()

        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert fm.files[PROD_SCRAPER_KEY] == PROD_SCRAPER_BYTES, (
            "scraper.py bytes are the md5 invariant"
        )
        assert not any(
            k.endswith("scraper.py") and k != PROD_SCRAPER_KEY
            for k in fm.writes
        ), "lane 2 never writes any scraper artifact"
        agents = set(
            models.SessionLog.objects.filter(job_id=job.id)
            .exclude(agent="")
            .values_list("agent", flat=True)
        )
        assert not agents & {"code-writer", "code-tester", "code_writer",
                             "code_tester"}, (
            "no writer/tester SessionLog rows on a lane-2 run"
        )

    def test_new_field_present_projects_and_completes(
        self, monkeypatch, tmp_path
    ):
        """Field present across rows → COMPLETED with the projected schema,
        the mapper superset stamped on the job (A12), and the Site cache
        refreshed so the mapper GROWS."""
        from src import field_mapping as fm_mod

        job, prior, fm = self._setup(monkeypatch)
        _run_lane2(
            monkeypatch, tmp_path, job, (ROWS_WITH_NEW_FIELD, 3, None)
        )
        job.refresh_from_db()

        from scraper import models

        assert job.status == models.ScrapeJob.STATUS_COMPLETED
        assert job.product_count == 3
        new_keys = [
            k for k in fm.writes
            if k.startswith(f"scrapers/{SLUG}/output_") and k != PRIOR_KEY
        ]
        assert len(new_keys) == 1, "a NEW timestamped output artifact"
        rows = json.loads(fm.files[new_keys[0]])["products"]
        assert list(rows[0].keys())[:3] == ["title", "price", "availability"], (
            "projected to the user's new schema, in chip order"
        )

        # A12: the mapper superset is stamped on the job row...
        resolved = (job.field_mapping or {}).get("resolved_fields")
        assert resolved == ["title", "price", "availability"], (
            "resolved_fields = the projected superset"
        )
        # ...and the Site field-mapping cache is refreshed (mapper grows).
        site = models.Site.objects.get(slug=SLUG)
        cache = site.field_mapping_cache or {}
        want_hash = fm_mod.content_hash_for(
            job.target_fields, job.page_type
        )
        assert want_hash in cache, "the new chip contract is cached"
        assert cache[want_hash].get("resolved_fields") == [
            "title", "price", "availability",
        ]

    def test_new_field_absent_across_rows_escalates_to_lane3(
        self, monkeypatch, tmp_path
    ):
        """Layer 1's belief falsified: the field key is absent across ALL
        fresh rows → the field was NOT already captured → bounded failure,
        silent escalation to lane 3."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        seen = {}

        import scraper.tasks as tasks_mod

        def _dispatch_spy(job_id, **kwargs):
            from scraper import models as m

            # finalize-before-dispatch: read the FAILED row's status at the
            # moment the escalation dispatch fires (job_id is the NEW row).
            seen["status_at_dispatch"] = m.ScrapeJob.objects.get(
                pk=job.pk
            ).status
            seen["kwargs"] = kwargs
            seen["new_id"] = job_id

        with patch.object(tasks_mod, "dispatch_scrape_job", _dispatch_spy):
            from django.test.utils import override_settings

            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_reextract_job(job)
        job.refresh_from_db()

        assert job.status == models.ScrapeJob.STATUS_FAILED
        assert seen.get("status_at_dispatch") == models.ScrapeJob.STATUS_FAILED, (
            "finalize BEFORE dispatch (B-F9)"
        )
        assert seen["kwargs"].get("rescrape") is True
        escalated = models.ScrapeJob.objects.get(pk=seen["new_id"])
        assert escalated.triage_lane == LANE_PATCH
        assert escalated.parent_job_id == job.id
        assert f"[TRIAGE-ESCALATE] from job {job.id}" in (escalated.notes or "")

    def test_exec_failure_escalates_to_lane3(self, monkeypatch, tmp_path):
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        _run_lane2(monkeypatch, tmp_path, job, (None, 0, "service refused"))

        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_FAILED
        assert models.ScrapeJob.objects.filter(
            parent_job=job, triage_lane=LANE_PATCH
        ).exists()

    def test_zero_rows_escalates_to_lane3(self, monkeypatch, tmp_path):
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        _run_lane2(monkeypatch, tmp_path, job, ({"products": []}, 0, None))

        job.refresh_from_db()
        assert job.status == models.ScrapeJob.STATUS_FAILED
        assert models.ScrapeJob.objects.filter(
            parent_job=job, triage_lane=LANE_PATCH
        ).exists()

    def test_lane2_stamps_started_at_and_heartbeats(
        self, monkeypatch, tmp_path
    ):
        """A9/F8: started_at stamped at entry and [TRIAGE-EXEC] heartbeat
        SessionLog rows emitted around the execution (the redrive predicate
        excludes rows with SessionLog activity — without heartbeats a slow
        lane-2 run looks like a corpse)."""
        from scraper import models

        job, prior, fm = self._setup(monkeypatch)
        _run_lane2(
            monkeypatch, tmp_path, job, (ROWS_WITH_NEW_FIELD, 3, None)
        )
        job.refresh_from_db()

        assert job.started_at is not None
        beats = list(
            models.SessionLog.objects.filter(
                job_id=job.id, content__startswith="[TRIAGE-EXEC]"
            )
        )
        assert beats, "lane 2 emits [TRIAGE-EXEC] heartbeat rows"

    def test_source_job_scraper_preferred_over_production(
        self, monkeypatch, tmp_path
    ):
        """A2 lane-2 binding: the source job's per-job scraper artifact
        (scrapers/{slug}/jobs/scraper-{source_id}.py) is PREFERRED when
        present — the production scraper.py is only the fallback."""
        from agents.tools import browser_http

        _make_site()
        prior = _prior_job()
        per_job_key = f"scrapers/{SLUG}/jobs/scraper-{prior.id}.py"
        fm = _base_fm(
            monkeypatch, {per_job_key: "# PER-JOB SCRAPER v3\n"}
        )
        job = _lane2_job(["title", "price", "availability"], prior)
        captured = {}

        def _fake_post(url, payload, *, timeout, **k):
            captured["payload"] = payload
            return _ok_scrape_result(ROWS_WITH_NEW_FIELD)

        monkeypatch.setattr(
            browser_http, "post_scrape_with_retry", _fake_post
        )

        import scraper.tasks as tasks_mod
        from django.test.utils import override_settings

        with patch.object(tasks_mod, "dispatch_scrape_job"):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_reextract_job(job)

        assert captured["payload"]["scraper_source"] == "# PER-JOB SCRAPER v3\n", (
            "the lineage-bound per-job scraper wins over production"
        )

    def test_production_scraper_fallback(self, monkeypatch, tmp_path):
        """A2 fallback: no per-job artifact → the FM production scraper runs
        (logged fallback, still a lane-2 run)."""
        from agents.tools import browser_http

        _make_site()
        prior = _prior_job()
        fm = _base_fm(monkeypatch)  # no per-job key planted
        job = _lane2_job(["title", "price", "availability"], prior)
        captured = {}

        def _fake_post(url, payload, *, timeout, **k):
            captured["payload"] = payload
            return _ok_scrape_result(ROWS_WITH_NEW_FIELD)

        monkeypatch.setattr(
            browser_http, "post_scrape_with_retry", _fake_post
        )

        import scraper.tasks as tasks_mod
        from django.test.utils import override_settings

        with patch.object(tasks_mod, "dispatch_scrape_job"):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                tasks_mod._run_reextract_job(job)

        assert captured["payload"]["scraper_source"] == PROD_SCRAPER_BYTES


# ─────────────────── router wiring (source threading) ───────────────────────


class TestRouterLane2:
    def test_router_has_lane2_arm(self):
        """The wave-79 router's lane-2 arm now dispatches to the real
        executor (the W79 placeholder is gone for lane 2)."""
        with open(TASKS_PY, encoding="utf-8") as fh:
            src = fh.read()
        i = src.find("def _route_job_lane(")
        assert i != -1, "_route_job_lane (wave 79) must exist"
        j = src.find("\ndef ", i + 1)
        block = src[i:j if j != -1 else len(src)]
        assert "_run_reextract_job(" in block, (
            "lane 2 routes to the re-extract executor"
        )

    def test_executor_uses_finalize_tail_and_shared_primitive(self):
        """The lane-2 executor consumes the shared finalize tail (A8) and
        the shared execution primitive — never its own copies."""
        block = _fn_block(TASKS_PY, "_run_reextract_job")
        assert "_finalize_job_tail(" in block
        assert "run_existing_scraper" in block
        assert "find_site" in block, "site binding goes through W76 find_site"


def _fn_block(path, name):
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    i = src.find(f"def {name}(")
    assert i != -1, f"{name} missing from {path}"
    j = src.find("\ndef ", i + 1)
    return src[i : j if j != -1 else len(src)]


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
