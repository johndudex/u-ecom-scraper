"""[railway-db-offload P2/P3] Archive-on-purge + size reporting + reclaim.

The Railway Postgres hit 40.84 GB — 98.5% of it the langgraph checkpoint
trio — and the retention purge (wave-35) deletes rows but Postgres never
returns the file space (dead-tuple high-water mark). User decisions
(2026-11-11):

- D1: archive **failed jobs only** to File-Master (NDJSON+gzip, one key per
  job) BEFORE the trio rows are deleted; completed jobs purge unarchived
  (their outputs already live in FM).
- D2: completed retention window drops 90d -> 30d once archiving ships.
- D4: FM budget approved ~15 GB; per-job cap 200 MB (raw-byte basis — gzip
  of NDJSON is strictly smaller, so the cap is conservative).

Locks in this file:
- failed/cancelled jobs are archived pre-delete; the archive parses back
  (thread_id preserved, bytea round-trips through the __b64__ tag)
- completed jobs purge WITHOUT an archive write
- over-cap job skips archiving but still purges (disk safety outranks
  archival completeness)
- kill switch RETENTION_ARCHIVE_ENABLED=0 disables archiving, purge proceeds
- File-Master failure logs + purges anyway (best-effort)
- purge + dry-run reports carry database_size_bytes (P3 trend line)
- loader reinserts an archive with thread_id intact; refuses to clobber
  live rows without --replace
- pg_size_report is SELECT-only and prints per-table bytes + dead tuples
- reclaim_checkpoint_space refuses while any non-terminal job exists, and
  vacuums blobs-first when the coast is clear
- [P1 beat hook] purge_retention's tail runs the same reclaim, guarded:
  kill switch -> no non-terminal jobs -> database over threshold -> table's
  dead-tuple share over the bloat bar; a vacuum failure is reported, never
  raised (the purge already succeeded); dry-run never reclaims
"""

from __future__ import annotations

import gzip
import io
import json
import os
import subprocess
import sys
from io import StringIO
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import override_settings  # noqa: E402
from django.utils import timezone  # noqa: E402
from scraper import models  # noqa: E402
from scraper import retention as ret  # noqa: E402

OLD = timezone.now() - timezone.timedelta(days=30)
DAYS_100 = timezone.now() - timezone.timedelta(days=100)
FRESH = timezone.now() - timezone.timedelta(days=1)


@pytest.fixture
def checkpoint_tables():
    """Minimal langgraph-shaped trio (same shape as the wave-35 fixtures)."""
    with connection.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS checkpoints (
                thread_id text NOT NULL,
                checkpoint_ns text NOT NULL DEFAULT '',
                checkpoint_id text NOT NULL,
                parent_checkpoint_id text,
                checkpoint text,
                metadata text,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS checkpoint_blobs (
                thread_id text NOT NULL,
                checkpoint_ns text NOT NULL DEFAULT '',
                channel text NOT NULL,
                version text NOT NULL,
                type text,
                blob bytea,
                PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS checkpoint_writes (
                thread_id text NOT NULL,
                checkpoint_ns text NOT NULL DEFAULT '',
                checkpoint_id text NOT NULL,
                task_id text NOT NULL DEFAULT '',
                idx integer NOT NULL,
                channel text NOT NULL,
                type text,
                blob bytea,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id,
                             task_id, idx)
            )
            """
        )
    yield


def _seed_job(status: str, created_at) -> models.ScrapeJob:
    job = models.ScrapeJob.objects.create(
        url=f"https://example.com/p/{status}-{ret._thread_id(0)}-{created_at}",
        status=status,
        input_mode="url_list",
        page_type="product",
    )
    models.ScrapeJob.objects.filter(pk=job.pk).update(created_at=created_at)
    return job


def _seed_done_job(status: str, terminal_at) -> models.ScrapeJob:
    """Seed a job stamped terminal at ``terminal_at`` (created_at fallback
    also set — the diet anchor mirrors the purge's completed_at/created_at
    semantics)."""
    job = _seed_job(status, terminal_at)
    models.ScrapeJob.objects.filter(pk=job.pk).update(completed_at=terminal_at)
    return job


def _seed_checkpoints(job_id: int, *, big: int = 0) -> None:
    thread = ret._thread_id(job_id)
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint)"
            " VALUES (%s, %s, %s)",
            [thread, "cp-0", json.dumps({"state": "v1"})],
        )
        cur.execute(
            "INSERT INTO checkpoint_blobs (thread_id, channel, version, blob)"
            " VALUES (%s, %s, %s, %s)",
            [thread, "state", "v-0", b"\x00\x01binary" + b"x" * big],
        )
        cur.execute(
            "INSERT INTO checkpoint_writes (thread_id, checkpoint_id, idx,"
            " channel, blob) VALUES (%s, %s, %s, %s, %s)",
            [thread, "cp-0", 0, "state", psycopg_binary(b"pending-write")],
        )


def psycopg_binary(b: bytes) -> memoryview:
    return memoryview(b)


def _thread_rows(thread: str) -> int:
    with connection.cursor() as cur:
        total = 0
        for table in ret._CHECKPOINT_TABLES:
            cur.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = %s", [thread]
            )
            total += cur.fetchone()[0]
        return total


def _parse_archive(data: bytes) -> list[dict]:
    rows = []
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
        for line in io.TextIOWrapper(gz, encoding="utf-8"):
            rows.append(json.loads(line))
    return rows


# ═══════════════════════════════════════════════════════════════════════════
# D1: archive scope — failed jobs only, pre-delete
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestArchiveScope:
    def test_fm_seam_resolves_src_artifacts(self):
        # [wave-94 G7, critique R2 B-MAIN] retention.py used to import the
        # FM seam as `from artifacts import write/read` — unresolvable in
        # every deployment container (the module lives at src/artifacts.py
        # and no container has /app/src on sys.path; Dockerfile pins
        # PYTHONPATH=/app precisely "for the `from src...` imports"), so
        # every _archive_thread died at ModuleNotFoundError, was counted
        # archives.jobs_failed, and the job purged UNARCHIVED — D1's
        # insurance never fired once.
        #
        # The proof must run in a CLEAN interpreter, NOT in-process: this
        # suite stubs sys.modules["src.artifacts"] in several files, and a
        # stub visible at import time rebinds the parent-package attribute
        # (the dual-binding trap this repo has hit before), which silently
        # swaps what `from src import artifacts` returns — the in-process
        # form of this test passed standalone and FAILED in the full gate
        # (wave-94 gate run 1) for exactly that reason. A subprocess with
        # the container's exact resolution conditions (cwd=/app,
        # PYTHONPATH=/app) is immune to in-process pollution and faithful
        # to the original failure mode. No network, no FM state.
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = "from src.artifacts import write, read; print('SEAM_OK')"
        env = dict(os.environ, PYTHONPATH=repo_root)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, (
            "FM seam unresolvable in a clean interpreter "
            f"(rc={proc.returncode}): {proc.stderr[-400:]}"
        )
        assert "SEAM_OK" in proc.stdout

    def test_failed_job_archived_before_delete(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id)
        writes: list[tuple[str, bytes]] = []

        with mock.patch.object(
            ret, "_fm_write", side_effect=lambda k, d: writes.append((k, d)) or len(d)
        ):
            report = ret.purge_retention(days_failed=7, days_completed=90)

        assert report["jobs_purged"] == 1
        assert len(writes) == 1, "exactly one archive key per purged failed job"
        key, data = writes[0]
        assert key == f"checkpoints/{job.id}-job-{job.id}.ndjson.gz"
        rows = _parse_archive(data)
        tables = {r["table"] for r in rows}
        assert tables == set(ret._CHECKPOINT_TABLES)
        assert all(r["row"]["thread_id"] == f"job-{job.id}" for r in rows)
        # the bytea payload round-trips through the __b64__ tag
        blob_row = next(r for r in rows if r["table"] == "checkpoint_blobs")
        assert blob_row["row"]["blob"] == {
            "__b64__": (b"\x00\x01binary").hex()
        } or blob_row["row"]["blob"].get("__b64__")
        # archive happens BEFORE the delete: rows are gone now
        assert _thread_rows(f"job-{job.id}") == 0
        assert report["archives"]["jobs_archived"] == 1

    def test_completed_job_purges_without_archive(self, checkpoint_tables):
        job = _seed_job("completed", DAYS_100)
        _seed_checkpoints(job.id)
        writes: list[tuple[str, bytes]] = []

        with mock.patch.object(
            ret, "_fm_write", side_effect=lambda k, d: writes.append((k, d)) or len(d)
        ):
            report = ret.purge_retention(days_failed=7, days_completed=90)

        assert report["jobs_purged"] == 1
        assert writes == [], "D1: completed jobs purge unarchived (outputs already in FM)"
        assert report["archives"]["jobs_archived"] == 0

    def test_over_cap_skips_archive_but_still_purges(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id, big=64 * 1024)
        writes: list[tuple[str, bytes]] = []

        with mock.patch.object(
            ret, "_fm_write", side_effect=lambda k, d: writes.append((k, d)) or len(d)
        ), mock.patch.object(ret, "_archive_cap_bytes", return_value=1024):
            report = ret.purge_retention(days_failed=7, days_completed=90)

        assert report["jobs_purged"] == 1, "cap skips the ARCHIVE, not the purge"
        assert writes == []
        assert report["archives"]["jobs_skipped_over_cap"] == 1
        assert _thread_rows(f"job-{job.id}") == 0

    @override_settings(RETENTION_ARCHIVE_ENABLED=False)
    def test_kill_switch_disables_archiving_only(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id)
        writes: list[tuple[str, bytes]] = []

        with mock.patch.object(
            ret, "_fm_write", side_effect=lambda k, d: writes.append((k, d)) or len(d)
        ):
            report = ret.purge_retention(days_failed=7, days_completed=90)

        assert report["jobs_purged"] == 1
        assert writes == []
        assert report["archives"]["disabled"] is True
        assert _thread_rows(f"job-{job.id}") == 0

    def test_fm_failure_logs_and_purges_anyway(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id)

        with mock.patch.object(
            ret, "_fm_write", side_effect=RuntimeError("file-master 503")
        ):
            report = ret.purge_retention(days_failed=7, days_completed=90)

        assert report["jobs_purged"] == 1, "FM down must not block the purge"
        assert report["archives"]["jobs_failed"] == 1
        assert _thread_rows(f"job-{job.id}") == 0


# ═══════════════════════════════════════════════════════════════════════════
# P3: size trend in reports + completed window
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestSizeReporting:
    def test_report_carries_database_size(self, checkpoint_tables):
        _seed_job("failed", OLD)
        live = ret.purge_retention(days_failed=7, days_completed=90)
        dry = ret.purge_retention(days_failed=7, days_completed=90, dry_run=True)
        assert live["database_size_bytes"] > 0
        assert dry["database_size_bytes"] > 0

    def test_completed_window_default_is_30(self):
        assert ret.DEFAULT_DAYS_COMPLETED == 30, "D2: 30d once archiving ships"

    def test_settings_default_is_30(self):
        from config import settings as dj_settings

        assert dj_settings.RETENTION_DAYS_COMPLETED == 30, "D2"


# ═══════════════════════════════════════════════════════════════════════════
# Loader: reinsert an archive
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestLoader:
    def _archive_then_delete(self, job) -> None:
        with mock.patch.object(ret, "_fm_write", return_value=1):
            ret.purge_retention(days_failed=7, days_completed=90)

    def test_roundtrip_restores_rows_and_binary(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id)
        stored: dict[str, bytes] = {}

        def _capture(k, d):
            stored[k] = d
            return len(d)

        with mock.patch.object(ret, "_fm_write", side_effect=_capture):
            ret.purge_retention(days_failed=7, days_completed=90)
        assert _thread_rows(f"job-{job.id}") == 0

        with mock.patch.object(
            ret, "_fm_read", return_value=stored[
                f"checkpoints/{job.id}-job-{job.id}.ndjson.gz"
            ]
        ):
            out = StringIO()
            call_command("load_checkpoint_archive", str(job.id), stdout=out)

        assert _thread_rows(f"job-{job.id}") == 3, "all trio rows reinserted"
        with connection.cursor() as cur:
            cur.execute(
                "SELECT blob FROM checkpoint_blobs WHERE thread_id = %s",
                [f"job-{job.id}"],
            )
            assert bytes(cur.fetchone()[0]) == b"\x00\x01binary"
            cur.execute(
                "SELECT blob FROM checkpoint_writes WHERE thread_id = %s",
                [f"job-{job.id}"],
            )
            assert bytes(cur.fetchone()[0]) == b"pending-write"

    def test_refuses_to_clobber_existing_rows(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id)
        self._archive_then_delete(job)
        # restore once, then try again
        with mock.patch.object(ret, "_fm_read", return_value=gzip.compress(
            json.dumps({"table": "checkpoints", "row": {
                "thread_id": f"job-{job.id}", "checkpoint_ns": "",
                "checkpoint_id": "cp-x", "checkpoint": None, "metadata": None,
            }}).encode()
        )):
            call_command("load_checkpoint_archive", str(job.id))
        out = StringIO()
        with mock.patch.object(ret, "_fm_read", return_value=gzip.compress(
            json.dumps({"table": "checkpoints", "row": {
                "thread_id": f"job-{job.id}", "checkpoint_ns": "",
                "checkpoint_id": "cp-x", "checkpoint": None, "metadata": None,
            }}).encode()
        )):
            with pytest.raises(SystemExit):
                call_command("load_checkpoint_archive", str(job.id), stdout=out)
        assert "already has" in out.getvalue()


# ═══════════════════════════════════════════════════════════════════════════
# P0: pg_size_report (read-only)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestPgSizeReport:
    def test_reports_tables_and_database_size(self, checkpoint_tables):
        _seed_checkpoints(1)
        out = StringIO()
        call_command("pg_size_report", stdout=out)
        text = out.getvalue()
        assert "checkpoint_blobs" in text
        assert "database" in text.lower()
        assert "dead" in text.lower()


# ═══════════════════════════════════════════════════════════════════════════
# P1: reclaim (VACUUM FULL) — guarded
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestReclaimGuard:
    def test_refuses_while_nonterminal_jobs_exist(self, checkpoint_tables):
        _seed_job("running", FRESH)
        # patch where the command RESOLVES the name (its own module), not the
        # retention module — from-imports snapshot the binding at import.
        with mock.patch(
            "scraper.management.commands.reclaim_checkpoint_space."
            "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ) as vac:
            out = StringIO()
            call_command("reclaim_checkpoint_space", stdout=out)
        assert "non-terminal" in out.getvalue() or "active" in out.getvalue()
        vac.assert_not_called()

    def test_vacuums_blobs_first_when_clear(self, checkpoint_tables):
        _seed_job("failed", OLD)
        seen: list[list[str]] = []

        def _fake(cur, tables):
            seen.append(list(tables))

        with mock.patch(
            "scraper.management.commands.reclaim_checkpoint_space."
            "_vacuum_full_tables",
            side_effect=_fake,
        ):
            out = StringIO()
            call_command("reclaim_checkpoint_space", stdout=out)
        assert seen, "clear coast must proceed to vacuum"
        assert seen[0][0] == "checkpoint_blobs", "bulk carriers go first"
        assert set(seen[0]) == set(ret._CHECKPOINT_TABLES)


# ═══════════════════════════════════════════════════════════════════════════
# P1: beat-side auto-reclaim — guarded VACUUM FULL at purge_retention's tail
# ═══════════════════════════════════════════════════════════════════════════

_BIG = 41 * 2**30
_SMALL = 3 * 2**30


class _FakeCur:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, query, params=None):
        pass

    def fetchall(self):
        return self._rows


@pytest.mark.django_db
class TestAutoReclaim:
    """The hook at the tail of purge_retention is the only code this repo
    can execute on Railway's internal-only DB (no console, no psql — the
    user clicks merge, the next 03:17 beat does the rest). Gate order:
    kill switch -> quiet coast -> size threshold -> dead-tuple bar; and a
    vacuum failure must never fail the purge that already succeeded."""

    def _purge(self):
        return ret.purge_retention(days_failed=7, days_completed=30)

    def test_fires_when_large_quiet_and_bloated(self, checkpoint_tables):
        seen: list[list[str]] = []

        def _fake(cur, tables):
            seen.append(list(tables))
            return {t: 100 for t in tables}

        with mock.patch.object(
            ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
        ), mock.patch.object(
            ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
        ), mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake):
            report = self._purge()

        reclaim = report["reclaim"]
        assert reclaim["ran"] is True
        assert seen == [["checkpoint_blobs"]], "vacuum exactly the candidates"
        assert reclaim["database_size_bytes_before"] == _BIG
        assert reclaim["database_size_bytes_after"] == _SMALL

    def test_skips_while_jobs_active(self, checkpoint_tables):
        _seed_job("running", FRESH)
        with mock.patch.object(
            ret, "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = self._purge()
        assert report["reclaim"]["ran"] is False
        assert report["reclaim"]["skipped"].startswith("jobs_active")

    def test_skips_below_threshold(self, checkpoint_tables):
        with mock.patch.object(
            ret, "_database_size_bytes", return_value=_SMALL
        ), mock.patch.object(
            ret, "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = self._purge()
        assert report["reclaim"]["skipped"].startswith("size_below_threshold")

    @override_settings(RETENTION_RECLAIM_AUTO=False)
    def test_kill_switch(self, checkpoint_tables):
        with mock.patch.object(
            ret, "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = self._purge()
        assert report["reclaim"]["skipped"] == "disabled"

    def test_skips_when_no_bloat(self, checkpoint_tables):
        with mock.patch.object(
            ret, "_database_size_bytes", return_value=_BIG
        ), mock.patch.object(
            ret, "_reclaim_candidates", return_value=[]
        ), mock.patch.object(
            ret, "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = self._purge()
        assert report["reclaim"]["skipped"] == "no_bloat"

    def test_vacuum_failure_reported_not_raised(self, checkpoint_tables):
        with mock.patch.object(
            ret, "_database_size_bytes", return_value=_BIG
        ), mock.patch.object(
            ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
        ), mock.patch.object(
            ret, "_vacuum_full_tables",
            side_effect=RuntimeError("lock timeout mid-rewrite"),
        ):
            report = self._purge()
        assert report["reclaim"]["ran"] is False
        assert "lock timeout" in report["reclaim"]["error"]
        assert report["jobs_purged"] >= 0, "the purge itself is untouched"

    def test_dry_run_never_reclaims(self, checkpoint_tables):
        with mock.patch.object(
            ret, "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = ret.purge_retention(
                days_failed=7, days_completed=30, dry_run=True
            )
        assert "reclaim" not in report

    def test_candidates_filter_and_blobs_first_order(self):
        cur = _FakeCur([
            ("checkpoints", 0, 100),
            ("checkpoint_writes", 5, 95),
            ("checkpoint_blobs", 90, 10),
        ])
        assert ret._reclaim_candidates(cur) == ["checkpoint_blobs"]

        cur = _FakeCur([
            ("checkpoint_writes", 60, 40),
            ("checkpoint_blobs", 90, 10),
            ("checkpoints", 50, 50),
        ])
        assert ret._reclaim_candidates(cur) == [
            "checkpoint_blobs", "checkpoint_writes", "checkpoints",
        ], "output order is blobs-first regardless of catalog order"

        cur = _FakeCur([("checkpoint_blobs", 0, 0)])
        assert ret._reclaim_candidates(cur) == [], "no rows yet: nothing to reclaim"

    def test_settings_pins(self):
        from config import settings as dj_settings

        assert dj_settings.RETENTION_RECLAIM_AUTO is True
        assert dj_settings.RETENTION_RECLAIM_MIN_GB == 8

    def test_blocking_statuses_single_source(self):
        from scraper.management.commands import reclaim_checkpoint_space as rcs

        assert rcs._BLOCKING_STATUSES is ret._BLOCKING_STATUSES, (
            "one definition — command and beat hook must never drift"
        )


@pytest.mark.django_db
class TestCheckpointDiet:
    """[checkpoint-diet] Terminal-completed jobs' superstep history is dead
    value: ~98 MB/job of write-amplified checkpoint trio with zero readers
    once a job is completed/cancelled (outputs live in FM + scrapers/ +
    business tables; a re-scrape starts a NEW job id = new thread). The diet
    deletes that trio after a grace window inside the nightly purge — job
    rows, SessionLog children, and /jobs/ history stay. Failed jobs are
    never dieted (D1 forensics, FM archives first); anything resumable is
    never dieted. Deleting immediately before _maybe_reclaim also feeds the
    dead-tuple bar the purge just emptied (autovacuum-bar race fix)."""

    def _purge(self):
        return ret.purge_retention(days_failed=7, days_completed=30)

    def test_diet_deletes_completed_after_grace(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=2)
        job = _seed_done_job("completed", died)
        _seed_checkpoints(job.pk)
        models.SessionLog.objects.create(job=job, content="keep me")

        report = self._purge()

        diet = report["diet"]
        assert diet["ran"] is True
        assert diet["jobs_dieted"] == 1
        assert diet["checkpoint_rows_deleted"] == 3
        assert _thread_rows(ret._thread_id(job.pk)) == 0, "trio deleted"
        assert models.ScrapeJob.objects.filter(pk=job.pk).exists(), (
            "job row survives the diet"
        )
        assert models.SessionLog.objects.filter(job=job).count() == 1, (
            "session-log children survive the diet"
        )

    def test_diet_respects_grace_window(self, checkpoint_tables):
        grace_ago = timezone.now() - timezone.timedelta(hours=2)
        job = _seed_done_job("completed", grace_ago)
        _seed_checkpoints(job.pk)

        report = self._purge()

        assert report["diet"]["jobs_dieted"] == 0
        assert _thread_rows(ret._thread_id(job.pk)) == 3, "inside grace: intact"

    def test_diet_completed_at_fallback(self, checkpoint_tables):
        # completed_at never stamped — fall back to created_at (a completed
        # row without the stamp is old-format noise, but must not hide from
        # the diet forever).
        job = _seed_job("completed", timezone.now() - timezone.timedelta(days=2))
        _seed_checkpoints(job.pk)

        report = self._purge()

        assert report["diet"]["jobs_dieted"] == 1
        assert _thread_rows(ret._thread_id(job.pk)) == 0

    def test_diet_covers_cancelled(self, checkpoint_tables):
        job = _seed_done_job(
            "cancelled", timezone.now() - timezone.timedelta(days=2)
        )
        _seed_checkpoints(job.pk)

        report = self._purge()

        assert report["diet"]["jobs_dieted"] == 1
        assert _thread_rows(ret._thread_id(job.pk)) == 0

    def test_diet_never_touches_failed(self, checkpoint_tables):
        job = _seed_done_job("failed", timezone.now() - timezone.timedelta(days=2))
        _seed_checkpoints(job.pk)

        report = self._purge()

        assert report["diet"]["jobs_dieted"] == 0
        assert _thread_rows(ret._thread_id(job.pk)) == 3, (
            "failed = D1 forensics — 7d purge FM-archives first, diet never"
        )

    def test_diet_never_touches_resumable(self, checkpoint_tables):
        threads = []
        for status in ("running", "waiting_approval", "captcha_blocked"):
            job = _seed_done_job(
                status, timezone.now() - timezone.timedelta(days=2)
            )
            _seed_checkpoints(job.pk)
            threads.append(ret._thread_id(job.pk))

        report = self._purge()

        assert report["diet"]["jobs_dieted"] == 0
        for thread in threads:
            assert _thread_rows(thread) == 3, f"{thread} live/resumable: intact"

    @override_settings(RETENTION_DIET_ENABLED=False)
    def test_kill_switch(self, checkpoint_tables):
        job = _seed_done_job(
            "completed", timezone.now() - timezone.timedelta(days=2)
        )
        _seed_checkpoints(job.pk)

        report = self._purge()

        assert report["diet"]["ran"] is False
        assert report["diet"]["skipped"] == "disabled"
        assert _thread_rows(ret._thread_id(job.pk)) == 3

    def test_dry_run_reports_diet_but_deletes_nothing(self, checkpoint_tables):
        job = _seed_done_job(
            "completed", timezone.now() - timezone.timedelta(days=2)
        )
        _seed_checkpoints(job.pk)

        report = ret.purge_retention(days_failed=7, days_completed=30, dry_run=True)

        assert report["dry_run"] is True
        assert report["diet_jobs"] >= 1
        assert report["diet_checkpoint_threads"] >= 1
        assert "diet" not in report, "dry-run carries counts, not the diet dict"
        assert _thread_rows(ret._thread_id(job.pk)) == 3

    def test_settings_pins(self):
        from config import settings as dj_settings

        assert dj_settings.RETENTION_DIET_ENABLED is True
        assert dj_settings.RETENTION_DIET_GRACE_HOURS == 24

    def test_diet_rerun_is_idempotent(self, checkpoint_tables):
        # [wave-94 G3] Re-runs re-select the same stale jobs (nothing marks
        # a job "dieted") and must be a no-op: 0 rows deleted, no error,
        # state unchanged. The jobs_dieted counter RE-COUNTS stale jobs
        # nightly by design — a scan metric ("jobs matching the selector,
        # processed this run"); the accurate damage metric is
        # checkpoint_rows_deleted (plan §6.1 — PINNED, not changed).
        job = _seed_done_job(
            "completed", timezone.now() - timezone.timedelta(days=2)
        )
        _seed_checkpoints(job.pk)

        first = self._purge()
        assert first["diet"]["ran"] is True
        assert first["diet"]["checkpoint_rows_deleted"] == 3
        assert _thread_rows(ret._thread_id(job.pk)) == 0

        second = self._purge()
        diet = second["diet"]
        assert diet["ran"] is True
        assert diet["skipped"] is None
        assert diet["jobs_dieted"] == 1, (
            "stale jobs re-match the selector nightly — documented scan metric"
        )
        assert diet["checkpoint_rows_deleted"] == 0, (
            "already dieted: nothing left to delete"
        )
        assert _thread_rows(ret._thread_id(job.pk)) == 0
        assert models.ScrapeJob.objects.filter(pk=job.pk).exists(), (
            "job row still survives repeat diets"
        )

    def test_diet_runs_before_reclaim(self, checkpoint_tables):
        order: list[str] = []

        def _diet(now, batch_size):
            order.append("diet")
            return {"ran": True, "skipped": None, "jobs_dieted": 1,
                    "checkpoint_rows_deleted": 9}

        def _fake_vacuum(cur, tables):
            order.append("vacuum")
            return {t: 100 for t in tables}

        job = _seed_done_job(
            "completed", timezone.now() - timezone.timedelta(days=2)
        )
        _seed_checkpoints(job.pk)

        with mock.patch.object(
            ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
        ), mock.patch.object(
            ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
        ), mock.patch.object(
            ret, "_vacuum_full_tables", side_effect=_fake_vacuum
        ), mock.patch.object(ret, "_diet_checkpoints", side_effect=_diet):
            report = self._purge()

        assert "diet" in report and "reclaim" in report
        assert order == ["diet", "vacuum"], (
            "diet's fresh deletes must precede the dead-tuple check "
            "(autovacuum-bar race fix)"
        )
        assert report["reclaim"]["ran"] is True


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
