"""[wave-73] Schema-aware COMPLETED bar + the four small survivors (Row 92b).

The prod evidence (ledger Row 92, jobs 1790 priceline / 1772 cottonon): the
standing COMPLETED bar reads literal ``title`` + ``price`` keys (tasks.
``_real_item_bar_rows``), but partner-API jobs declare THEIR OWN field lists
(``current_price``, ``description``, ``id``, ... or the ``product name`` chip).
Wave-36's rename never fires for them (the api carve-out returns the mapping
identity deliberately — the request body IS the contract), so the bar judged
real rows against keys their schema does not contain and killed honest hauls.

Fix 1 — the bar learns the job's schema: a resolver
(``_schema_bar_keys``) maps the declared fields to the title-ish / price-ish
keys via literal → alias table (ALIAS_FIELDS) → chip heuristics → the
product-analyzer's artifact field map (``content_analysis.fields[].selector``),
falling back to exactly today's literal behavior (canonical mode) so no
existing verdict moves. Row-ness in the non-canonical forms is hardened per
the S6 evidence-walk: price-ish values must be numeric > 0, text values must
carry substance (length ≥ 2, not a placeholder like "In Stock"/"-"/"N/A", no
challenge-page marker), a haul whose rows all repeat one identical declared
value tuple is one record, not N.

Fixes 2-5 — the small survivors: absolutize the draft's relative ``--input``
seed (the abercrombie lane divergence: local lane ran with cwd=project-root,
the seed sits next to the draft), attach the captured stdout/stderr to the
run_scraper timeout report (the revolve hang forensics void), a writer-scoped
waste guard (two consecutive full-draft timeouts refuse further full-draft
runs — probe scripts stay allowed), and the admission-probe handoff (the
admission gate's full ladder result is stashed so check_accessibility
reuses it instead of re-walking the identical ladder ~75s later).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.conf import settings  # noqa: E402
from django.utils import timezone  # noqa: E402

from scraper import tasks  # noqa: E402
from scraper.models import ScrapeJob, Step  # noqa: E402

pytestmark = pytest.mark.django_db


# ── fixtures ────────────────────────────────────────────────────────────────

PLICELINE_CHIPS = [
    "current_price", "description", "id", "previous_price",
    "ratings", "remarks", "scraped_at", "src_url", "status_code", "url",
]


def _priceline_row(i: int, price) -> dict:
    """Job 1790's real row shape (ledger Row 92): the partner's schema, no
    title key anywhere."""
    return {
        "current_price": price,
        "description": f"Pain relief capsule pack {i}",
        "id": str(50000 + i),
        "previous_price": "",
        "ratings": "4.5",
        "remarks": "In Stock",
        "scraped_at": "2026-11-18T10:00:00Z",
        "src_url": f"https://priceline.example/p/{i}",
        "status_code": 200,
        "url": f"https://priceline.example/p/{i}",
    }


def _s6_junk_row() -> dict:
    """The constructed false-pass from the evidence simulation (S6): every
    value is a placeholder — the bar must hold the line on this shape."""
    return {
        "current_price": 0.0,
        "description": "-",
        "id": "0",
        "remarks": "In Stock",
        "status_code": 200,
        "url": "https://junk.example/p/1",
        "scraped_at": "2026-11-18T10:00:00Z",
        "src_url": "https://junk.example/p/1",
        "previous_price": "",
        "ratings": "",
    }


def _keys(title, price, declared, mode):
    return {"title": title, "price": price, "declared": declared, "mode": mode}


# ── Fix 1a: the resolver ────────────────────────────────────────────────────


class TestSchemaBarKeys:
    def test_literal_title_and_price_stay_canonical(self):
        keys = tasks._schema_bar_keys(["title", "price", "image"])
        assert keys["title"] == "title"
        assert keys["price"] == "price"
        assert keys["mode"] == "canonical"

    def test_empty_declared_is_canonical(self):
        for declared in (None, []):
            keys = tasks._schema_bar_keys(declared)
            assert keys["mode"] == "canonical"
            assert keys["title"] == "title"
            assert keys["price"] == "price"

    def test_alias_chip_resolves_title(self):
        keys = tasks._schema_bar_keys(["product name", "price"])
        assert keys["title"] == "product name"
        assert keys["price"] == "price"
        assert keys["mode"] == "both"

    def test_current_price_beats_previous_price(self):
        keys = tasks._schema_bar_keys(
            ["previous_price", "current_price", "description"])
        assert keys["price"] == "current_price"
        assert keys["title"] is None
        assert keys["mode"] == "any"

    def test_cost_alias_resolves_price(self):
        keys = tasks._schema_bar_keys(["name", "cost"])
        assert keys["title"] == "name"
        assert keys["price"] == "cost"
        assert keys["mode"] == "both"

    def test_rrp_is_not_the_bar_price(self):
        # rrp aliases to original_price (the was-price) — a title+rrp schema
        # has no selling price, so the bar must not demand one.
        keys = tasks._schema_bar_keys(["title", "rrp"])
        assert keys["price"] is None
        assert keys["title"] == "title"
        assert keys["mode"] == "any"

    def test_artifact_field_map_resolves_hinted_chip(self):
        analysis = {
            "fields": {
                "designation": {
                    "method": "structured_data",
                    "selector": "JSON-LD Product.name",
                },
                "charge": {
                    "method": "structured_data",
                    "selector": "JSON-LD Product.offers.price",
                },
            },
        }
        keys = tasks._schema_bar_keys(["designation", "charge"], analysis)
        assert keys["title"] == "designation"
        assert keys["price"] == "charge"
        assert keys["mode"] == "both"

    def test_bookkeeping_fields_never_resolve(self):
        keys = tasks._schema_bar_keys(
            ["url", "src_url", "scraped_at", "status_code", "title", "price"])
        assert keys["mode"] == "canonical"
        assert keys["declared"] == ["title", "price"]


# ── Fix 1b: row-ness under the resolved keys ───────────────────────────────


class TestRealItemBarRowsWithKeys:
    def test_renamed_title_and_price_row_meets_bar(self):
        keys = _keys("product name", "price", ["product name", "price"], "both")
        rows = [{
            "product name": "90S Baby Tee", "price": 12.0,
            "url": "https://cottonon.example/p/1",
        }]
        assert tasks._real_item_bar_rows(rows, "product", bar_keys=keys) == rows

    def test_titleless_schema_price_row_meets_bar(self):
        keys = _keys(None, "current_price", PLICELINE_CHIPS, "any")
        rows = [_priceline_row(1, 24.99)]
        assert tasks._real_item_bar_rows(rows, "product", bar_keys=keys) == rows

    def test_the_s6_junk_row_fails_any_mode(self):
        keys = _keys(None, "current_price", PLICELINE_CHIPS, "any")
        assert tasks._real_item_bar_rows(
            [_s6_junk_row()], "product", bar_keys=keys) == []

    def test_substance_via_description_carries_a_row(self):
        keys = _keys(None, "current_price", PLICELINE_CHIPS, "any")
        row = _priceline_row(2, None)
        assert tasks._real_item_bar_rows(rows=[row], page_type="product",
                                         bar_keys=keys) == [row]

    def test_canonical_zero_price_row_still_meets_the_bar(self):
        # job-468: a typed numeric zero is data. Canonical mode is byte-for-
        # byte today's bar — this pin must never move.
        keys = _keys("title", "price", ["title", "price"], "canonical")
        rows = [{"title": "Wool Rug", "price": 0,
                 "url": "https://x.example/p/1"}]
        assert tasks._real_item_bar_rows(rows, "product", bar_keys=keys) == rows

    def test_canonical_priced_no_title_row_still_fails(self):
        keys = _keys("title", "price", ["title", "price"], "canonical")
        rows = [{"title": "", "price": 9.99, "url": "https://x.example/p/1"}]
        assert tasks._real_item_bar_rows(rows, "product", bar_keys=keys) == []

    def test_one_char_title_fails_both_mode(self):
        keys = _keys("product name", "price", ["product name", "price"], "both")
        rows = [{"product name": "Y", "price": 5.0,
                 "url": "https://x.example/p/1"}]
        assert tasks._real_item_bar_rows(rows, "product", bar_keys=keys) == []

    def test_challenge_marker_title_fails(self):
        keys = _keys("product name", "price", ["product name", "price"], "both")
        rows = [{"product name": "Just a moment...", "price": 9.99,
                 "url": "https://x.example/p/1"}]
        assert tasks._real_item_bar_rows(rows, "product", bar_keys=keys) == []

    def test_placeholder_text_values_are_not_substance(self):
        keys = _keys(None, "current_price", PLICELINE_CHIPS, "any")
        for placeholder in ("-", "N/A", "null", "none", "In Stock",
                            "Available"):
            row = _priceline_row(3, None)
            row["description"] = placeholder
            row["id"] = ""
            row["ratings"] = ""
            assert tasks._real_item_bar_rows(
                [row], "product", bar_keys=keys) == [], placeholder


# ── Fix 1c: the reason, uniformity, wall, M15 ──────────────────────────────


class TestBarReasonAndGuards:
    def test_failure_reason_names_the_declared_fields(self):
        keys = _keys(None, "current_price", PLICELINE_CHIPS, "any")
        rows = [_s6_junk_row(), _s6_junk_row()]
        reason = tasks._completed_bar_reason(rows, 0, "product", bar_keys=keys)
        assert "COMPLETED-BAR" in reason
        assert "current_price" in reason

    def test_uniform_haul_fails_any_mode(self):
        keys = _keys(None, "current_price", PLICELINE_CHIPS, "any")
        row = {
            "current_price": 2.5, "description": "Same text",
            "id": "1", "remarks": "", "ratings": "",
            "previous_price": "", "scraped_at": "t", "src_url": "s",
            "status_code": 200, "url": "https://u.example/p/1",
        }
        rows = [dict(row, url=f"https://u.example/p/{i}") for i in range(4)]
        reason = tasks._completed_bar_reason(rows, 0, "product", bar_keys=keys)
        assert reason, "a haul of identical declared tuples is one record"

    def test_partial_duplicates_do_not_trip_uniformity(self):
        # job 1772's shape: 2 of 5 rows repeat a name+price — legit variants.
        keys = _keys("product name", "price", ["product name", "price"], "both")
        names = ["90S Baby Tee", "Sunny Hoodie", "90S Baby Tee",
                 "Canvas Tote", "Beach Short"]
        rows = [
            {"product name": n, "price": 12.0 + i,
             "url": f"https://cottonon.example/p/{i}"}
            for i, n in enumerate(names)
        ]
        assert tasks._completed_bar_reason(
            rows, 0, "product", bar_keys=keys) == ""

    def test_price_wall_generalizes_to_resolved_keys(self):
        keys = _keys("product name", "price", ["product name", "price"], "both")
        rows = [{
            "product name": f"Lamp {i}", "price": None,
            "url": f"https://x.example/p/item-{i}",
        } for i in range(3)]
        assert tasks._completed_bar_reason(
            rows, 0, "product", bar_keys=keys) == ""

    def test_m15_reads_the_resolved_title_key(self):
        rows = [{"product name": "Same Hoodie",
                 "url": f"https://x.example/p/{i}"} for i in range(4)]
        note = tasks._variant_collapse_note(rows, title_key="product name")
        assert "VARIANT-COLLAPSE" in note
        assert tasks._variant_collapse_note(
            [{"product name": f"Rug {i}"} for i in range(4)],
            title_key="product name") == ""


# ── Fix 1d: the stamp wiring ────────────────────────────────────────────────


def _fm(monkeypatch, keys, payloads):
    """Stub the File Master client to `(keys, payloads)`; return the write log.
    (Same reload-and-pin dance test_wave55_finalize_gates documents.)"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "src.artifacts", ROOT / "src" / "artifacts.py")
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setitem(sys.modules, "src.artifacts", real)
    import src as _src_pkg

    monkeypatch.setattr(_src_pkg, "artifacts", real, raising=False)
    writes: dict = {}
    monkeypatch.setattr(real, "list_keys", lambda prefix="": keys)
    monkeypatch.setattr(real, "read_text", lambda key: payloads.get(key, ""))
    monkeypatch.setattr(real, "exists", lambda key: key in payloads)
    monkeypatch.setattr(real, "read_json",
                        lambda key: json.loads(payloads[key]) if key in
                        payloads else None)

    def _write(key, data):
        writes[key] = bytes(data)
        payloads[key] = bytes(data).decode("utf-8")

    monkeypatch.setattr(real, "write", _write)
    return writes


def _freeze_state(monkeypatch, state):
    class _FakeGraph:
        def get_state(self, config):
            return SimpleNamespace(values=state)

    class _FakeService:
        def __init__(self, *a, **kw):
            pass

        def build_graph(self):
            return _FakeGraph()

        @staticmethod
        def get_config(thread_id):
            return {"configurable": {"thread_id": thread_id}}

    monkeypatch.setattr(tasks, "LangGraphService", _FakeService)


def _finalize(monkeypatch, tmp_path, rows, *, state_extra=None, **job_kw):
    """Drive `_finalize_job` over one artifact; return the refreshed job."""
    key = "scrapers/x-example/output_2026-11-18_100000_000001_1.json"
    _fm(monkeypatch, [key], {key: json.dumps({"products": rows})})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    job_kw.setdefault("url", "https://x.example/")
    job_kw.setdefault("page_type", "product")
    job = ScrapeJob.objects.create(**job_kw)
    Step.objects.create(
        job=job, phase="execution", status=Step.STATUS_DONE,
        started_at=timezone.now() - timezone.timedelta(minutes=5))
    state = {
        "site_slug": "x-example", "input_mode": "url_list",
        "execution_status": "SUCCESS", "product_count": len(rows),
        "output_file": key, "test_report": {},
    }
    state.update(state_extra or {})
    _freeze_state(monkeypatch, state)
    tasks._finalize_job(job)
    job.refresh_from_db()
    return job


class TestStampWiring:
    def test_job_1790_real_rows_complete(self, monkeypatch, tmp_path):
        # The flagship: today the bar kills this haul ("0 of 5 row(s) carry a
        # real title + numeric price") because the schema has no title key.
        rows = [
            _priceline_row(1, 24.99), _priceline_row(2, 9.49),
            _priceline_row(3, 14.99), _priceline_row(4, None),
            _priceline_row(5, 6.99),
        ]
        analysis = {
            "fields": {
                "current_price": {
                    "method": "jsonld",
                    "selector": "JSON-LD Product.offers.price",
                },
            },
        }
        job = _finalize(
            monkeypatch, tmp_path, rows,
            state_extra={"content_analysis": analysis},
            target_fields=PLICELINE_CHIPS)
        assert job.status == ScrapeJob.STATUS_COMPLETED, job.error_message
        assert job.product_count >= 1

    def test_job_1772_renamed_chips_complete(self, monkeypatch, tmp_path):
        names = ["90S Baby Tee", "Sunny Hoodie", "90S Baby Tee",
                 "Canvas Tote", "Beach Short"]
        rows = [
            {"product name": n, "price": 12.0 + i,
             "url": f"https://cottonon.example/p/{i}",
             "scraped_at": "t", "src_url": f"https://cottonon.example/p/{i}"}
            for i, n in enumerate(names)
        ]
        job = _finalize(
            monkeypatch, tmp_path, rows,
            target_fields=["product name", "price", "url"])
        assert job.status == ScrapeJob.STATUS_COMPLETED, job.error_message

    def test_the_s6_junk_haul_still_fails_with_named_fields(
            self, monkeypatch, tmp_path):
        rows = [_s6_junk_row() for _ in range(3)]
        job = _finalize(
            monkeypatch, tmp_path, rows, target_fields=PLICELINE_CHIPS)
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "COMPLETED-BAR" in (job.error_message or "")
        assert "current_price" in (job.error_message or "")

    def test_canonical_job_is_untouched(self, monkeypatch, tmp_path):
        rows = [{"title": f"Rug {i}", "price": 10.0 + i,
                 "url": f"https://x.example/p/{i}"} for i in range(3)]
        job = _finalize(
            monkeypatch, tmp_path, rows, target_fields=["title", "price"])
        assert job.status == ScrapeJob.STATUS_COMPLETED
        assert "COMPLETED-BAR" not in (job.error_message or "")


# ── Fix 2+3: run_scraper — absolutized --input, timeout forensics ──────────


def _shell_env(monkeypatch, tmp_path, record, *, raise_timeout=False):
    from agents.tools import shell_tools as st

    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "scraper_draft.py").write_text("import requests\n")
    (ws / "input_urls.json").write_text(
        json.dumps({"urls": ["https://x.example/p/1"]}))
    monkeypatch.setattr(st, "_scraper_needs_browser", lambda p: False)
    if raise_timeout:
        def _run(cmd, **kw):
            record.append(list(cmd))
            raise subprocess.TimeoutExpired(
                subprocess.list2cmdline(cmd), 5,
                output="OUT-TAIL-MARKER", stderr="ERR-TAIL-MARKER")
    else:
        def _run(cmd, **kw):
            record.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
    monkeypatch.setattr(st.subprocess, "run", _run)
    monkeypatch.setattr(
        st, "_dispatch_alive", lambda timeout=None: contextlib.nullcontext())
    tools = {t.name: t for t in st.get_shell_tools(project_root=str(tmp_path))}
    return tools["run_scraper"], ws


class TestRunScraperLocalLane:
    def test_timeout_report_carries_stdout_and_stderr(
            self, monkeypatch, tmp_path):
        record: list = []
        run_scraper, ws = _shell_env(
            monkeypatch, tmp_path, record, raise_timeout=True)
        out = run_scraper.invoke(
            {"scraper_path": str(ws / "scraper_draft.py"),
             "cli_args": "", "timeout": 5})
        assert "OUT-TAIL-MARKER" in out
        assert "ERR-TAIL-MARKER" in out

    def test_relative_input_seed_is_absolutized(self, monkeypatch, tmp_path):
        record: list = []
        run_scraper, ws = _shell_env(monkeypatch, tmp_path, record)
        run_scraper.invoke(
            {"scraper_path": str(ws / "scraper_draft.py"),
             "cli_args": "--input input_urls.json", "timeout": 5})
        assert record, "subprocess must run"
        assert str(ws / "input_urls.json") in record[0]

    def test_unresolvable_input_value_is_left_alone(
            self, monkeypatch, tmp_path):
        record: list = []
        run_scraper, ws = _shell_env(monkeypatch, tmp_path, record)
        run_scraper.invoke(
            {"scraper_path": str(ws / "scraper_draft.py"),
             "cli_args": "--input seeds.json", "timeout": 5})
        assert "seeds.json" in record[0]

    def test_url_input_value_is_left_alone(self, monkeypatch, tmp_path):
        record: list = []
        run_scraper, ws = _shell_env(monkeypatch, tmp_path, record)
        run_scraper.invoke(
            {"scraper_path": str(ws / "scraper_draft.py"),
             "cli_args": "--input https://x.example/seeds.json",
             "timeout": 5})
        assert "https://x.example/seeds.json" in record[0]


# ── Fix 4: the writer-scoped waste guard ───────────────────────────────────


class TestWriterWasteGuard:
    def test_two_draft_timeouts_arm_the_refusal(self):
        from agents.subagents import WriterWasteGuard

        g = WriterWasteGuard()
        assert g.check("scraper_draft") is None
        g.observe("scraper_draft", "Scraper timed out after 240s")
        assert g.check("scraper_draft") is None
        g.observe("scraper_draft", "Scraper timed out after 300s")
        msg = g.check("scraper_draft")
        assert msg and "timed out" in msg

    def test_probe_bucket_is_never_refused(self):
        from agents.subagents import WriterWasteGuard

        g = WriterWasteGuard()
        g.observe("scraper_draft", "Scraper timed out after 240s")
        g.observe("scraper_draft", "Scraper timed out after 300s")
        assert g.check("probe_family") is None
        assert g.check("other") is None

    def test_a_productive_run_resets_the_streak(self):
        from agents.subagents import WriterWasteGuard

        g = WriterWasteGuard()
        g.observe("scraper_draft", "Scraper timed out after 240s")
        g.observe("scraper_draft", "Scraper timed out after 300s")
        g.observe("scraper_draft", "[output_file: out.json] rc=0 ... 5 items")
        assert g.check("scraper_draft") is None

    def test_wiring_refuses_the_third_full_draft(self, monkeypatch, tmp_path):
        from agents.subagents import _apply_guards
        from agents.tools import shell_tools as st

        record: list = []
        run_scraper, ws = _shell_env(
            monkeypatch, tmp_path, record, raise_timeout=True)
        tools = st.get_shell_tools(project_root=str(tmp_path))
        guarded = _apply_guards(tools, "code_writer")
        gtool = next(t for t in guarded if getattr(t, "name", "") == "run_scraper")
        for _ in range(2):
            gtool.invoke({"scraper_path": str(ws / "scraper_draft.py"),
                          "cli_args": "", "timeout": 5})
        out = gtool.invoke({"scraper_path": str(ws / "scraper_draft.py"),
                            "cli_args": "", "timeout": 5})
        assert len(record) == 2, "the armed refusal must not reach subprocess"
        assert "timed out" in out


# ── Fix 5: the admission-probe handoff ─────────────────────────────────────


def _handoff_probe():
    return {
        "probe_failed": True,
        "methods_tried": ["direct_http", "fingerprint_chrome"],
        "rung_outcomes": [{"rung": "direct_http", "verdict": "http=403"}],
        "error": "all probe methods failed",
    }


class TestAdmissionProbeHandoff:
    def test_stash_then_take_roundtrip(self):
        from agents.tools import probe_tools

        probe_tools.stash_admission_probe(
            "https://handoff.example/", 5, _handoff_probe())
        got = probe_tools.take_admission_probe("https://handoff.example", 5)
        assert got and got["probe_failed"] is True
        assert probe_tools.take_admission_probe(
            "https://handoff.example", 5) is None, "single consumer"

    def test_take_rejects_mismatched_job_and_keeps_the_stash(self):
        from agents.tools import probe_tools

        probe_tools.stash_admission_probe(
            "https://other.example/", 7, _handoff_probe())
        assert probe_tools.take_admission_probe(
            "https://other.example/", 99) is None
        got = probe_tools.take_admission_probe("https://other.example/", 7)
        assert got and got["probe_failed"] is True

    def test_take_rejects_stale_entries(self):
        from agents.tools import probe_tools

        probe_tools.stash_admission_probe(
            "https://stale.example/", 3, _handoff_probe())
        assert probe_tools.take_admission_probe(
            "https://stale.example/", 3, max_age_s=0) is None

    def test_check_accessibility_reuses_the_handoff(self, monkeypatch):
        from agents import graph
        from agents.tools import probe_tools

        job = ScrapeJob.objects.create(
            url="https://handoff-node.example/",
            status=ScrapeJob.STATUS_PENDING, page_type="product")
        probe_tools.stash_admission_probe(job.url, job.id, _handoff_probe())

        def _boom(*a, **kw):
            raise AssertionError(
                "the ladder must not re-probe when a handoff exists")

        monkeypatch.setattr(probe_tools, "run_probe_with_captcha_check", _boom)
        cmd = graph.check_accessibility(
            {"job_id": job.id, "url": job.url, "page_type": "product"}, {})
        update = getattr(cmd, "update", None) or {}
        assert (update.get("probe_result") or {}).get("probe_failed") is True
