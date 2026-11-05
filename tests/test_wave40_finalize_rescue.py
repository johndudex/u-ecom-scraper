"""[wave-40 T9] One chokepoint at finalize: productive evidence outranks a
stale failure verdict. Prod 770 (19 products, FAILED n=0), 762 (4-17), 765
(36/36 extraction destroyed by a 2-strike abort) all died at finalize.
_finalize_job(job) reads state from the langgraph checkpoint — the tests
freeze that read; no signature change."""

import json

import pytest

from scraper import tasks
from scraper.models import ScrapeJob

pytestmark = pytest.mark.django_db


def _execution_step(job, minutes_ago=5):
    """The `execution` Step row — the phase clock `_notify_phase` stamps when
    run_execution hands the subprocess off.

    [wave-55 C4] The rescue now also demands it: `_execution_started_epoch`
    reads THIS row to decide whether a production window exists, and the
    fixtures here pin scenarios where execution genuinely ran (770's 19
    rows, 762's crashed-but-productive attempt), so they create it.
    """
    from django.utils import timezone

    from scraper.models import Step

    started = timezone.now() - timezone.timedelta(minutes=minutes_ago)
    return Step.objects.create(
        job=job, phase="execution", status=Step.STATUS_DONE,
        started_at=started, completed_at=started)


def _freeze_state(monkeypatch, state):
    """Freeze _finalize_job's checkpoint read to `state`.

    The real call chain (tasks.py `_finalize_job`) is exactly:
    ``LangGraphService()`` → ``.build_graph()`` → ``.get_config(job.id)`` →
    ``graph.get_state(config).values`` — so the double fakes that chain, not
    the function that uses it. No signature change.
    """
    from types import SimpleNamespace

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


def _fm(monkeypatch, keys, payloads):
    """Stub the File Master client to `(keys, payloads)`; return the write log.

    ADAPT (implement-time, invocation only — the brief's stub semantics are
    unchanged): the literal string-path `monkeypatch.setattr(
    "src.artifacts.list_keys", ...)` raises AttributeError in the FULL-suite
    process, because tests/test_f8_f16_output_selection.py installs a
    2-attribute stub at COLLECTION time (`sys.modules.setdefault(
    "src.artifacts", <ModuleType ...>)`) that shadows the real module — the
    same trap T8's file documents. So: re-load the real module, pin it in
    sys.modules AND on the package (the two routes `import src.artifacts as
    artifacts` resolves through), and patch the functions on that object.
    monkeypatch restores everything after each test, so nothing leaks into
    sibling files. `write` records into a dict the caller can assert on
    (promotion is observed through it); `exists` is answered from payloads.
    """
    import importlib.util
    import sys
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "src.artifacts",
        Path(__file__).resolve().parents[1] / "src" / "artifacts.py")
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setitem(sys.modules, "src.artifacts", real)
    import src as _src_pkg

    monkeypatch.setattr(_src_pkg, "artifacts", real, raising=False)
    writes: dict = {}
    monkeypatch.setattr(real, "list_keys", lambda prefix="": keys)
    monkeypatch.setattr(real, "read_text", lambda key: payloads.get(key, ""))
    monkeypatch.setattr(real, "exists", lambda key: key in payloads)
    monkeypatch.setattr(real, "write",
                        lambda key, data: writes.update({key: bytes(data)}))
    return writes


# ── the ladder arm (pure function — no fixtures) ────────────────────────────


def test_ladder_rescue_outranks_execution_failed():
    st, diag = tasks._final_status_ladder(
        {"execution_status": "FAILED", "product_count": 0},
        already_terminal=False, was_cancelled=False,
        error_message="Phase-1 discovery crashed: re.error …",
        output_file="", rescue_count=19,
        rescue_file="scrapers/x/output_1.json")
    assert st == ScrapeJob.STATUS_COMPLETED and diag == ""


def test_ladder_never_rescues_a_cancelled_job():
    st, _ = tasks._final_status_ladder(
        {"execution_status": "FAILED", "product_count": 0},
        already_terminal=False, was_cancelled=True,
        error_message="", output_file="", rescue_count=19,
        rescue_file="scrapers/x/output_1.json")
    assert st == ScrapeJob.STATUS_CANCELLED


def test_ladder_leaves_productive_execution_alone():
    st, _ = tasks._final_status_ladder(
        {"execution_status": "SUCCESS", "product_count": 7},
        already_terminal=False, was_cancelled=False,
        error_message="", output_file="scrapers/x/output_1.json",
        rescue_count=19, rescue_file="scrapers/x/output_1.json")
    assert st == ScrapeJob.STATUS_COMPLETED   # normal path, no rescue involvement


def test_ladder_holds_the_min_count_line():
    st, _ = tasks._final_status_ladder(
        {"execution_status": "FAILED", "product_count": 0,
         "input_mode": "navigation"},
        already_terminal=False, was_cancelled=False, error_message="",
        output_file="", rescue_count=2, rescue_file="scrapers/x/output_1.json")
    assert st != ScrapeJob.STATUS_COMPLETED   # 2 < 3 for navigation mode


def test_never_credits_completed_with_zero():
    st, _ = tasks._final_status_ladder(
        {"execution_status": "FAILED", "product_count": 0},
        already_terminal=False, was_cancelled=False, error_message="boom",
        output_file="", rescue_count=0, rescue_file="")
    assert st == ScrapeJob.STATUS_FAILED      # invariant stands


# ── [2026-11-05 F6] a PASS verdict never lands without an execution Step ────
#
# Workbook rows L360 marltons / L369 bonprix ("Tested PASS … execution never
# ran") + the prod eurokos hollow (COMPLETED, 0 rows): the two unguarded
# COMPLETED arms of the ladder (:2967 error-but-productive, :2970 fallthrough)
# can bless a job whose execution Step never STARTED. The caller computes
# `execution_started` from the DB (tasks.py `_execution_started_epoch`) — the
# guard turns those verdicts into an honest FAILED. Honesty-only fix: it
# renames, it does not save rows.


class TestPassVerdictRequiresExecutionStep:
    STATE = {"execution_status": "SUCCESS", "product_count": 7}

    def test_fallthrough_without_execution_step_fails(self):
        st, diag = tasks._final_status_ladder(
            dict(self.STATE),
            already_terminal=False, was_cancelled=False,
            error_message="", output_file="scrapers/x/output_1.json",
            rescue_count=0, rescue_file="",
            execution_started=False)
        assert st == ScrapeJob.STATUS_FAILED
        assert "execution Step" in diag

    def test_stale_error_note_without_execution_step_fails(self):
        st, diag = tasks._final_status_ladder(
            dict(self.STATE),
            already_terminal=False, was_cancelled=False,
            error_message="stale interrupt-era note", output_file="scrapers/x/output_1.json",
            rescue_count=0, rescue_file="",
            execution_started=False)
        assert st == ScrapeJob.STATUS_FAILED
        assert "execution Step" in diag

    def test_productive_execution_with_step_still_completes(self):
        st, _ = tasks._final_status_ladder(
            dict(self.STATE),
            already_terminal=False, was_cancelled=False,
            error_message="", output_file="scrapers/x/output_1.json",
            rescue_count=0, rescue_file="",
            execution_started=True)
        assert st == ScrapeJob.STATUS_COMPLETED

    def test_stale_error_with_step_still_completes(self):
        st, _ = tasks._final_status_ladder(
            dict(self.STATE),
            already_terminal=False, was_cancelled=False,
            error_message="stale interrupt-era note", output_file="scrapers/x/output_1.json",
            rescue_count=0, rescue_file="",
            execution_started=True)
        assert st == ScrapeJob.STATUS_COMPLETED

    def test_cancel_outranks_the_guard(self):
        st, _ = tasks._final_status_ladder(
            dict(self.STATE),
            already_terminal=False, was_cancelled=True,
            error_message="", output_file="scrapers/x/output_1.json",
            rescue_count=0, rescue_file="",
            execution_started=False)
        assert st == ScrapeJob.STATUS_CANCELLED


# ── the finalize chokepoint ─────────────────────────────────────────────────


def test_770_finalize_completes_with_19_from_fm_output(monkeypatch, tmp_path):
    from django.conf import settings
    from django.utils import timezone

    job = ScrapeJob.objects.create(
        url="https://www.sephora.cz/",   # slug "sephora-cz" via _generate_slug
        status=ScrapeJob.STATUS_RUNNING,
        started_at=timezone.now() - timezone.timedelta(hours=2))
    _execution_step(job)
    key = "scrapers/sephora-cz/output_2026-09-20_235455_000001_99.json"
    # [wave-49 F3] 770 is a same-run publish — the payload is stamped at
    # write time even though its NAME predates the window
    # (docs/plans/wave49-honest-recording-plan.md).
    _fm(monkeypatch, [key], {key: json.dumps(
        {"site": {"scraped_at": timezone.now().isoformat()},
         "products": [{"title": f"p{i}", "price": "9",
                       "url": f"https://x/p/{i}"} for i in range(19)]})})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    (tmp_path / "workspace" / "sephora-cz").mkdir(parents=True)
    _freeze_state(monkeypatch, {
        "execution_status": "FAILED", "product_count": 0,
        "last_tested_draft_fp": "abc", "input_mode": "navigation",
        "error_message": "noop draft twice"})
    tasks._finalize_job(job)
    job.refresh_from_db()
    assert job.status == ScrapeJob.STATUS_COMPLETED
    assert job.product_count == 19
    assert "noop draft" not in (job.error_message or "")
    assert job.output_file == key   # repointed at the evidence's FM key


def test_769_still_fails_honestly_when_only_prior_job_evidence_exists(
        monkeypatch, tmp_path):
    from django.conf import settings
    from django.utils import timezone

    job = ScrapeJob.objects.create(
        url="https://x.example/", status=ScrapeJob.STATUS_RUNNING,
        started_at=timezone.now() - timezone.timedelta(minutes=30))
    _fm(monkeypatch, [], {})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    _freeze_state(monkeypatch, {
        "execution_status": "FAILED", "product_count": 0,
        "no_fresh_output": True, "input_mode": "navigation",
        "error_message": "DISCOVERY_ZERO"})
    tasks._finalize_job(job)
    job.refresh_from_db()
    assert job.status == ScrapeJob.STATUS_FAILED   # prior-job evidence is not this job's
    assert job.product_count == 0                  # nothing credited


def test_promotion_skips_an_uncompilable_draft(monkeypatch, tmp_path):
    """762 lesson: the crashing draft must never be promoted. compile() only
    catches SyntaxError — pair it with draft_call_violation when importable."""
    from django.conf import settings
    from django.utils import timezone

    job = ScrapeJob.objects.create(
        url="https://x.example/", status=ScrapeJob.STATUS_RUNNING,
        started_at=timezone.now() - timezone.timedelta(hours=1))
    _execution_step(job)
    # ADAPT (slug only): `_generate_slug("https://x.example/")` is "x-example",
    # and this checkpoint carries no state site_slug to override it — so the
    # per-job draft + output keys the evidence pass must find live under
    # scrapers/x-example/ (the brief's scrapers/x/ keys are unreachable
    # through the derived slug and would leave the fixture with no provenance).
    slug = "x-example"
    draft_key = f"scrapers/{slug}/jobs/scraper-{job.id}.py"
    out_key = f"scrapers/{slug}/output_2026-09-20_040000_000001_1.json"
    # [wave-49 F3] payload stamped in-window — this test pins the promotion
    # gate, not the window (docs/plans/wave49-honest-recording-plan.md).
    _fm(monkeypatch, [draft_key, out_key], {
        draft_key: "def broken(:\n    pass\n",   # SyntaxError
        out_key: json.dumps({
            "site": {"scraped_at": timezone.now().isoformat()},
            "products": [
                {"title": "p", "price": "1", "url": "https://x/p/1"}]})})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    _freeze_state(monkeypatch, {
        "execution_status": "FAILED", "product_count": 0,
        "input_mode": "url_list", "error_message": "crashed"})
    tasks._finalize_job(job)
    job.refresh_from_db()
    assert job.status == ScrapeJob.STATUS_COMPLETED   # items still rescued...
    assert job.product_count == 1
    promoted = tmp_path / "scrapers" / slug / "scraper.py"
    assert not promoted.exists()                       # ...but nothing promoted


# ── [wave-40 T9] additive implementer coverage ──────────────────────────────


def test_promotion_publishes_a_compiling_draft(monkeypatch, tmp_path):
    """The gate's positive half: the per-job FM draft compiles and carries no
    call violation → it becomes production scraper.py (FM key + local copy)."""
    from django.conf import settings
    from django.utils import timezone

    job = ScrapeJob.objects.create(
        url="https://y.example/", status=ScrapeJob.STATUS_RUNNING,
        started_at=timezone.now() - timezone.timedelta(hours=1))
    _execution_step(job)
    slug = "y-example"
    draft_key = f"scrapers/{slug}/jobs/scraper-{job.id}.py"
    out_key = f"scrapers/{slug}/output_2026-09-20_040000_000001_2.json"
    source = "RESULT_LIMIT = 10\n"
    # [wave-49 F3] payload stamped in-window — this test pins the promotion
    # gate, not the window (docs/plans/wave49-honest-recording-plan.md).
    writes = _fm(monkeypatch, [draft_key, out_key], {
        draft_key: source,
        out_key: json.dumps({
            "site": {"scraped_at": timezone.now().isoformat()},
            "products": [
                {"title": "p", "price": "1", "url": "https://y/p/1"}]})})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    _freeze_state(monkeypatch, {
        "execution_status": "FAILED", "product_count": 0,
        "input_mode": "url_list", "error_message": "crashed"})
    tasks._finalize_job(job)
    job.refresh_from_db()
    assert job.status == ScrapeJob.STATUS_COMPLETED and job.product_count == 1
    assert writes[f"scrapers/{slug}/scraper.py"] == source.encode()
    assert (tmp_path / "scrapers" / slug / "scraper.py").read_text() == source


def test_kill_switch_disables_the_finalize_rescue(monkeypatch, tmp_path):
    """REAL_ITEMS_RESCUE_ENABLED=0 kills the whole chokepoint, not just the
    evidence helper — a switch-off job keeps its honest FAILED."""
    from django.conf import settings
    from django.utils import timezone

    monkeypatch.setenv("REAL_ITEMS_RESCUE_ENABLED", "0")
    job = ScrapeJob.objects.create(
        url="https://www.sephora.cz/", status=ScrapeJob.STATUS_RUNNING,
        started_at=timezone.now() - timezone.timedelta(hours=2))
    key = "scrapers/sephora-cz/output_2026-09-20_235455_000001_99.json"
    _fm(monkeypatch, [key], {key: json.dumps(
        {"products": [{"title": f"p{i}", "price": "9",
                       "url": f"https://x/p/{i}"} for i in range(19)]})})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    _freeze_state(monkeypatch, {
        "execution_status": "FAILED", "product_count": 0,
        "last_tested_draft_fp": "abc", "input_mode": "navigation",
        "error_message": "noop draft twice"})
    tasks._finalize_job(job)
    job.refresh_from_db()
    assert job.status == ScrapeJob.STATUS_FAILED
    assert job.product_count == 0
    assert job.output_file == ""


def test_rescue_never_clobbers_a_productive_run(monkeypatch, tmp_path):
    """State claims 7 items: the finalize seam must not re-point output_file
    or rewrite product_count even when evidence exists — the rescue exists
    only for the FAILED/zero verdict.

    [wave-55 C4] The count assertion moved: the recorded product_count is the
    row count of the file `output_file` names (5), not the state's 7 — the
    state claim is exactly the disagreeing-count vice this wave removes. The
    run itself is still not clobbered: status COMPLETED, output_file untouched.
    """
    from django.conf import settings
    from django.utils import timezone

    job = ScrapeJob.objects.create(
        url="https://z.example/", status=ScrapeJob.STATUS_RUNNING,
        started_at=timezone.now() - timezone.timedelta(hours=1))
    # [2026-11-05 F6] The guard requires an execution Step for any COMPLETED
    # verdict — this test pins "rescue never clobbers a PRODUCTIVE RUN", and a
    # productive run has a Step (wave-55 C4 doctrine). Without it the finalize
    # now honestly fails the job (the eurokos hollow class).
    _execution_step(job)
    out_key = "scrapers/z-example/output_2026-09-20_050000_000001_3.json"
    _fm(monkeypatch, [out_key], {out_key: json.dumps(
        {"products": [{"title": f"p{i}", "price": "1",
                       "url": f"https://z/p/{i}"} for i in range(5)]})})
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    _freeze_state(monkeypatch, {
        "execution_status": "SUCCESS", "product_count": 7,
        "output_file": "scrapers/z-example/output_2026-09-20_050000_000001_3.json",
        "last_tested_draft_fp": "fp", "input_mode": "url_list"})
    tasks._finalize_job(job)
    job.refresh_from_db()
    assert job.status == ScrapeJob.STATUS_COMPLETED
    assert job.product_count == 5          # the output file's own row count
    assert job.output_file == (
        "scrapers/z-example/output_2026-09-20_050000_000001_3.json")


def test_rescue_fires_is_the_one_predicate(tmp_path):
    """[T9 r1] The invariant is stated once: no count, no evidence file, a
    productive run, or a below-minimum count — none of them rescue.

    [wave-55 C4] The `absent == 0 items` arm flipped: a state with NO
    `execution_status` never rescues, because run_execution never produced a
    verdict (prod 1225: execution SKIPPED, test-phase rows shipped COMPLETED).
    """
    from scraper.tasks import _rescue_fires

    failed_zero = {"execution_status": "FAILED", "product_count": 0,
                   "input_mode": "navigation"}
    key = "scrapers/x-example/output_1.json"
    assert _rescue_fires(failed_zero, 19, key) is True
    assert _rescue_fires(failed_zero, 0, key) is False       # never a zero
    assert _rescue_fires(failed_zero, 19, "") is False       # no file, no credit
    assert _rescue_fires({}, 19, key) is False               # execution never ran
    assert _rescue_fires({"product_count": 7}, 19, key) is False   # productive run
    assert _rescue_fires({"product_count": 0, "input_mode": "navigation"},
                         2, key) is False                    # 2 < 3


def test_resolve_rescue_file_local_path_branch(tmp_path, monkeypatch):
    """[T9 r1 Minor 4] A LOCAL locator (absolute path — what `_real_items_evidence`
    returns when a workspace/dev-scrapers file wins) resolves to the File
    Master key the publish block created; when the FM does not hold it
    (bind-mount / failed publish) the local path stands. FM-key locators pass
    through untouched."""
    from django.conf import settings

    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    slug = "x-example"
    local = tmp_path / "scrapers" / slug / "output_2026-09-20_040000_000001_1.json"
    local.parent.mkdir(parents=True)
    local.write_text("{}", encoding="utf-8")
    fm_key = f"scrapers/{slug}/output_2026-09-20_040000_000001_1.json"
    _fm(monkeypatch, [fm_key], {fm_key: "{}"})
    assert tasks._resolve_rescue_file(str(local), slug) == fm_key
    _fm(monkeypatch, [], {})                       # FM no longer holds it
    assert tasks._resolve_rescue_file(str(local), slug) == str(local)
    assert tasks._resolve_rescue_file(fm_key, slug) == fm_key   # already canonical
    assert tasks._resolve_rescue_file("", slug) == ""
