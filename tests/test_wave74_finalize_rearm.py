"""[wave-74 T4] One-shot finalize re-arm when the COMPLETED-BAR fails a run
the tester already beat (job 1850 spotlightstores).

Job 1850's shape: the tester PASSED at 0.95 with 18/18 complete rows, the
final ``firstn=5`` execution degraded to ``{colour, price, size, url}`` (no
name, no currency), and `_finalize_job`'s COMPLETED-BAR killed the job. The
LISTING_RESCUE machinery deliberately skips this case (it only rescues
ZERO-yield runs). Desired: when the bar fails the final output but the
tester's own rows pass the same bar, re-execute ONCE (bounded) before
stamping FAILED.

Harness copied from tests/test_wave73_schema_bar_and_small_fixes.py — the
``_fm`` / ``_freeze_state`` reload-and-pin dance over a real ``ScrapeJob`` +
an ``execution`` Step. FM keys are shaped
``scrapers/{slug}/output_{date}_{clock}_{micro}_{pid}.json``: the ONLY
freshness signal an FM key carries is its own name (``_output_name_epoch``
parses ``%f`` then DISCARDS it — second granularity), which is exactly the
same-second trap test 8 pins.

Evidence window (two-sided): ``job.started_at - 5 <= name_epoch <
execution Step start`` — the lower bound mirrors `_real_items_evidence` (a
PRIOR job's bar-passing output of the same slug must not qualify); the upper
bound excludes the execution's own output except the same-second case, which
the UNION judge tolerates.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from datetime import timezone as _dttz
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
from scraper.models import ScrapeJob, SessionLog, Step  # noqa: E402

pytestmark = pytest.mark.django_db


SLUG = "spot-example"
URL = "https://spot.example/"


# ── fixtures (harness pattern copied from wave-73) ─────────────────────────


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
    deleted: list = []
    monkeypatch.setattr(real, "delete", lambda key: deleted.append(key) or True)

    def _write(key, data):
        writes[key] = bytes(data)
        payloads[key] = bytes(data).decode("utf-8")

    monkeypatch.setattr(real, "write", _write)
    return writes, payloads, deleted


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


def _timeline() -> dict:
    now = timezone.now()
    return {
        "started": now - timedelta(minutes=12),
        "tester1": now - timedelta(minutes=9),
        "tester2": now - timedelta(minutes=8),
        "exec": now - timedelta(minutes=5),
        "final": now - timedelta(minutes=1),
        "rerun": now - timedelta(seconds=30),
    }


def _fname(when, micro: int, pid: int = 7) -> str:
    utc = when.astimezone(_dttz.utc)
    return f"output_{utc.strftime('%Y-%m-%d_%H%M%S')}_{micro:06d}_{pid}.json"


def _good_rows(n: int = 3, currency: bool = True) -> list:
    rows = []
    for i in range(1, n + 1):
        row = {"title": f"Spot Hoodie {i}", "price": 19.99 + i,
               "url": f"https://spot.example/p/{i}"}
        if currency:
            row["currency"] = "USD"
        rows.append(row)
    return rows


def _degraded_rows(n: int = 5) -> list:
    """Job 1850's exact shape: colour/price/size/url — no name, no currency."""
    colours = ["Navy", "Black", "Red"]
    return [{"colour": colours[i % 3], "price": 29.99 + i, "size": "M",
             "url": f"https://spot.example/p/{i}"}
            for i in range(1, n + 1)]


def _world(monkeypatch, tmp_path, fm_payloads: dict, *, exec_start,
           job_started, state_extra=None, job_kw=None):
    """Build the job + Step + FM stub world; return (job, writes, payloads)."""
    keys = list(fm_payloads)
    payload_blobs = {k: json.dumps(v) for k, v in fm_payloads.items()}
    writes, payloads, deleted = _fm(monkeypatch, keys, payload_blobs)
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    kw = {"url": URL, "page_type": "product", "started_at": job_started}
    kw.update(job_kw or {})
    final_key = kw.pop("final_key", "")
    job = ScrapeJob.objects.create(**kw)
    Step.objects.create(
        job=job, phase="execution", status=Step.STATUS_DONE,
        started_at=exec_start)
    final_key = final_key or ""
    state = {
        "site_slug": SLUG, "input_mode": "list_page",
        "execution_status": "SUCCESS", "product_count": 5,
        "output_file": final_key, "test_report": {},
    }
    state.update(state_extra or {})
    _freeze_state(monkeypatch, state)
    return job, writes, payloads, deleted


def _mock_rerun(monkeypatch, tmp_path, *, rows, when, status="SUCCESS",
                payload_extra=None, exc=None):
    """Replace agents.nodes.run_execution.run_execution (the lazy import in
    `_try_finalize_rearm` resolves the attribute at call time). The fake
    mirrors the real node's workspace contract: it writes the run's output
    into workspace/{slug}/output_*.json and returns its path."""
    calls: list = []

    def fake_run(state, config=None):
        calls.append({"state": dict(state), "config": config})
        if exc is not None:
            raise exc
        out = Path(tmp_path) / "workspace" / SLUG / _fname(when, 1)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"products": rows}
        if payload_extra:
            payload.update(payload_extra)
        out.write_text(json.dumps(payload), encoding="utf-8")
        return {"execution_status": status, "output_file": str(out),
                "product_count": len(rows), "error_message": ""}

    # importlib, not `from agents.nodes import run_execution`: the package's
    # __init__ re-exports the FUNCTION (agents/nodes/__init__.py:15) and the
    # function shadows the submodule attribute — import_module returns the
    # module object the helper's lazy `from agents.nodes.run_execution import
    # run_execution` will read.
    import importlib

    rx = importlib.import_module("agents.nodes.run_execution")
    monkeypatch.setattr(rx, "run_execution", fake_run)
    # The helper restores the draft BEFORE dispatching (so a hopeless path
    # cannot corrupt the execution Step's epoch forensics via _notify_phase).
    # The fixture has no FM draft archive, so stub the restore seam itself —
    # "draft present, proceed" — the draft mechanics are wave-40 T10's
    # coverage, not this task's.
    monkeypatch.setattr(rx, "_ensure_draft_or_restore",
                        lambda *a, **kw: None)
    return calls


def _finalize(job) -> ScrapeJob:
    tasks._finalize_job(job)
    job.refresh_from_db()
    return job


def _admissions(job) -> str:
    return "\n".join(
        SessionLog.objects.filter(job=job, agent="finalize")
        .order_by("seq").values_list("content", flat=True)
    )


def _flagship_world(monkeypatch, tmp_path, *, tester_payload_extra=None,
                    job_kw=None, state_extra=None):
    """The 1850 world: degraded final FM output (what job.output_file names),
    plus two earlier tester FM copies whose rows clear the bar."""
    tl = _timeline()
    final_key = f"scrapers/{SLUG}/{_fname(tl['final'], 1)}"
    t1 = f"scrapers/{SLUG}/{_fname(tl['tester1'], 1)}"
    t2 = f"scrapers/{SLUG}/{_fname(tl['tester2'], 2)}"
    tester_payload = {"products": _good_rows(3)}
    if tester_payload_extra:
        tester_payload.update(tester_payload_extra)
    fm = {
        final_key: {"products": _degraded_rows(5)},
        t1: tester_payload,
        t2: {"products": _good_rows(2)},
    }
    kw = dict(job_kw or {})
    kw["final_key"] = final_key
    job, writes, payloads, deleted = _world(
        monkeypatch, tmp_path, fm,
        exec_start=tl["exec"], job_started=tl["started"],
        state_extra=state_extra, job_kw=kw)
    return job, writes, payloads, deleted, tl, final_key


# ── the flagship (job 1850) ─────────────────────────────────────────────────


class TestRearmFires:
    def test_degraded_final_with_passing_test_rows_rearms_to_completed(
            self, monkeypatch, tmp_path):
        job, writes, payloads, _deleted, tl, final_key = _flagship_world(
            monkeypatch, tmp_path)
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(4),
                            when=tl["rerun"])
        _finalize(job)
        assert len(calls) == 1, "the re-arm must call run_execution exactly once"
        deadline = ((calls[0]["config"] or {}).get("configurable") or {}).get(
            "task_deadline")
        assert deadline and deadline > 0, "the fresh budget stamp must bound the re-run"
        assert job.status == ScrapeJob.STATUS_COMPLETED, job.error_message
        assert "[REARM]" in (job.error_message or "")
        assert job.output_file and job.output_file != final_key
        adopted = json.loads(writes[job.output_file])
        rows = adopted["products"]
        assert len(rows) == 4
        assert all(r.get("title") for r in rows), rows
        assert job.product_count == 4
        adm = _admissions(job)
        assert "rearm_fired" in adm
        assert '"adopted"' in adm

    def test_adopted_output_is_schema_renamed_and_pruned(
            self, monkeypatch, tmp_path):
        blob = {
            "colour": {"target": "CUSTOM"},
            "name": {"target": "title"},
            "cost": {"target": "price"},
        }
        job, writes, payloads, _deleted, tl, _final_key = _flagship_world(
            monkeypatch, tmp_path, job_kw={"field_mapping": blob})
        raw_rows = [
            {"colour": "Red", "name": f"Trail Shoe {i}", "cost": 10.0 + i,
             "junk": "x", "url": f"https://spot.example/p/{i}"}
            for i in range(1, 5)
        ]
        calls = _mock_rerun(monkeypatch, tmp_path, rows=raw_rows,
                            when=tl["rerun"])
        _finalize(job)
        assert len(calls) == 1
        assert job.status == ScrapeJob.STATUS_COMPLETED, job.error_message
        adopted = json.loads(writes[job.output_file])
        rows = adopted["products"]
        assert rows, "adopted artifact must carry the re-run rows"
        for row in rows:
            assert "junk" not in row, f"non-schema key shipped: {row}"
            assert row.get("title"), f"raw key not renamed: {row}"
            assert isinstance(row.get("price"), (int, float))
            assert "colour" in row, "CUSTOM chip must survive the prune"


class TestRearmRefuses:
    def test_rerun_that_still_fails_the_bar_stamps_todays_failed(
            self, monkeypatch, tmp_path):
        job, _writes, _payloads, _deleted, tl, _final_key = _flagship_world(
            monkeypatch, tmp_path)
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_degraded_rows(4),
                            when=tl["rerun"])
        _finalize(job)
        assert len(calls) == 1, "the re-arm must actually attempt one re-run"
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "[COMPLETED-BAR]" in (job.error_message or "")
        assert "; [REARM] re-run did not clear the bar" in (job.error_message or "")
        adm = _admissions(job)
        assert "rearm_fired" in adm
        assert '"rerun_failed"' in adm
        assert '"adopted"' not in adm

    def test_test_rows_that_also_fail_the_bar_never_rearm(
            self, monkeypatch, tmp_path):
        tl = _timeline()
        final_key = f"scrapers/{SLUG}/{_fname(tl['final'], 1)}"
        t1 = f"scrapers/{SLUG}/{_fname(tl['tester1'], 1)}"
        t2 = f"scrapers/{SLUG}/{_fname(tl['tester2'], 2)}"
        fm = {
            final_key: {"products": _degraded_rows(5)},
            t1: {"products": _degraded_rows(3)},
            t2: {"products": _degraded_rows(2)},
        }
        kw = {"final_key": final_key}
        job, _writes, _payloads, _deleted = _world(
            monkeypatch, tmp_path, fm,
            exec_start=tl["exec"], job_started=tl["started"], job_kw=kw)
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(3),
                            when=tl["rerun"])
        _finalize(job)
        assert calls == [], "a draft that never produced bar-passing rows must not re-run"
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "[COMPLETED-BAR]" in (job.error_message or "")
        assert "[REARM]" not in (job.error_message or "")
        assert "skip_test_rows_fail_bar" in _admissions(job)

    def test_rearm_marker_makes_second_pass_a_noop(self, monkeypatch, tmp_path):
        # Review Focus #5: the one-shot bound is the durable "[REARM]" marker —
        # NOT a Step count (_notify_phase get_or_creates ONE (job, phase) Step
        # forever, graph.py:1590, so a 2-Step fixture is an unreachable state).
        # The marker's durable home is job.notes: the wave-19 stale-error scrub
        # (COMPLETED + error_message → "") empties error_message BEFORE the bar
        # block on every pass, so error_message alone cannot carry the bound —
        # the helper writes the marker to BOTH surfaces and gate 2 reads both.
        job, _writes, _payloads, _deleted, tl, _final_key = _flagship_world(
            monkeypatch, tmp_path,
            job_kw={"notes": "prior attempt ; [REARM] re-run did not clear "
                             "the bar"})
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(3),
                            when=tl["rerun"])
        _finalize(job)
        assert calls == [], "a re-armed row must never re-run twice"
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "skip_already_rearmed" in _admissions(job)

    def test_same_slug_running_sibling_blocks_rearm(self, monkeypatch, tmp_path):
        # Composed T3xT4 gap: mid-re-arm the row is invisible to Task 3's
        # serializer, so the helper owns its own slug-scan.
        job, _writes, _payloads, _deleted, tl, _final_key = _flagship_world(
            monkeypatch, tmp_path)
        ScrapeJob.objects.create(
            url="https://spot.example/collections/all",
            status=ScrapeJob.STATUS_RUNNING, started_at=tl["started"])
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(3),
                            when=tl["rerun"])
        _finalize(job)
        assert calls == [], "a same-slug RUNNING sibling must block the re-arm"
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "skip_sibling_running" in _admissions(job)

    def test_prior_jobs_output_is_not_tester_evidence(
            self, monkeypatch, tmp_path):
        # Critic A2: the lower bound. An output stamped BEFORE job.started_at-5
        # is a prior completed job's artifact of the same slug — not evidence.
        tl = _timeline()
        final_key = f"scrapers/{SLUG}/{_fname(tl['final'], 1)}"
        stale = f"scrapers/{SLUG}/{_fname(tl['started'] - timedelta(seconds=60), 1)}"
        fm = {
            final_key: {"products": _degraded_rows(5)},
            stale: {"products": _good_rows(3)},
        }
        kw = {"final_key": final_key}
        job, _writes, _payloads, _deleted = _world(
            monkeypatch, tmp_path, fm,
            exec_start=tl["exec"], job_started=tl["started"], job_kw=kw)
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(3),
                            when=tl["rerun"])
        _finalize(job)
        assert calls == [], "a prior job's output must not qualify as tester evidence"
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "skip_test_rows_fail_bar" in _admissions(job)

    def test_kill_switch_disables_rearm(self, monkeypatch, tmp_path):
        job, _writes, _payloads, _deleted, tl, _final_key = _flagship_world(
            monkeypatch, tmp_path)
        monkeypatch.setenv("FINALIZE_REARM_ENABLED", "0")
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(3),
                            when=tl["rerun"])
        _finalize(job)
        assert calls == []
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "skip_disabled" in _admissions(job)

    def test_rerun_exception_keeps_todays_stamp(self, monkeypatch, tmp_path):
        # incl. the bare state["site_slug"] read at run_execution.py:1462 —
        # whatever the re-run raises, the finalize pass must survive.
        job, _writes, _payloads, _deleted, tl, _final_key = _flagship_world(
            monkeypatch, tmp_path)
        calls = _mock_rerun(
            monkeypatch, tmp_path, rows=_good_rows(3), when=tl["rerun"],
            exc=KeyError("site_slug"))
        _finalize(job)
        assert len(calls) == 1
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "[COMPLETED-BAR]" in (job.error_message or "")
        assert "; [REARM] re-run did not clear the bar" in (job.error_message or "")
        assert '"rerun_error"' in _admissions(job)
        assert job.completed_at is not None, "the finalize pass must still land"


class TestUnionJudge:
    def test_execution_samesecond_output_does_not_poison_the_union(
            self, monkeypatch, tmp_path):
        # 1850's exact trap: the execution's own degraded output shares the
        # second-granularity epoch window (%f discarded, tasks.py:3385-3387 —
        # execution output 10:41:29.0 vs Step start .655) AND the tester's good
        # FM copies are present -> the UNION judge still passes -> re-arm fires.
        # Also pins that a tester artifact carrying wave-72 declared-field
        # notes (price-without-currency, 1850 seq 776) is valid evidence —
        # the BAR is the judge, not gates-notes emptiness.
        tl = _timeline()
        exec_start = tl["exec"].replace(microsecond=655000)
        # the execution's own output: same whole second as the Step start, so
        # its name epoch (X.0) sorts BELOW the Step start (X.655)
        final_key = f"scrapers/{SLUG}/{_fname(exec_start.replace(microsecond=0), 1)}"
        t1 = f"scrapers/{SLUG}/{_fname(tl['tester1'], 1)}"
        t2 = f"scrapers/{SLUG}/{_fname(tl['tester2'], 2)}"
        fm = {
            final_key: {"products": _degraded_rows(5)},
            t1: {
                "products": _good_rows(3, currency=False),
                "metadata": {
                    "fields_unavailable": ["currency"],
                    "declared_field_notes": {
                        "currency": "declared unavailable on page"},
                },
            },
            t2: {"products": _good_rows(2, currency=False)},
        }
        kw = {"final_key": final_key}
        job, _writes, _payloads, _deleted = _world(
            monkeypatch, tmp_path, fm,
            exec_start=exec_start, job_started=tl["started"], job_kw=kw)
        calls = _mock_rerun(monkeypatch, tmp_path, rows=_good_rows(4),
                            when=tl["rerun"])
        _finalize(job)
        assert len(calls) == 1, (
            "the same-second self-output must not poison the union judge")
        assert job.status == ScrapeJob.STATUS_COMPLETED, job.error_message
        assert '"adopted"' in _admissions(job)
