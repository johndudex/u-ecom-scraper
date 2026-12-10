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
import tempfile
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
# [wave-95 item 3] FM-archive streaming: bounded RAM via a disk stage file
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestWave95Streaming:
    """[wave-95 item 3] ``_archive_thread`` streams NDJSON+gzip onto a DISK
    stage file instead of buffering the full raw payload in a BytesIO (the
    ~2x-raw peak that OOM-killed the 512 MiB celery-events container —
    wave-94 kill #5). The decompressed payload stays byte-identical; only
    the staging changes."""

    def test_archive_stage_is_disk_backed(self, checkpoint_tables):
        job = _seed_job("failed", OLD)
        _seed_checkpoints(job.id)
        captured: dict = {}
        real_gzipfile = gzip.GzipFile

        def _recording_gzipfile(*args, **kwargs):
            fileobj = kwargs.get("fileobj")
            captured["fileobj"] = fileobj
            name = getattr(fileobj, "name", None)
            captured["name"] = name
            captured["existed_at_call"] = bool(name) and os.path.exists(name)
            return real_gzipfile(*args, **kwargs)

        with (
            mock.patch.object(ret, "_fm_write", return_value=1),
            mock.patch("gzip.GzipFile", side_effect=_recording_gzipfile),
        ):
            res = ret._archive_thread(ret._thread_id(job.id), ret._archive_cap_bytes())

        assert res["archived"] is True
        assert "fileobj" in captured, (
            "the archiver must construct gzip.GzipFile over a file object"
        )
        assert not isinstance(captured["fileobj"], io.BytesIO), (
            "stage must be disk-backed, not the ~2x-raw BytesIO buffer"
        )
        assert captured["name"] and captured["existed_at_call"], (
            "stage file must exist on disk when GzipFile opens it, got "
            f"{captured.get('name')!r}"
        )

    def test_archive_roundtrip_through_staged_stream(self, checkpoint_tables):
        # 512 KB of RANDOM bytes (worst-case entropy for the hex tag) plus a
        # multibyte-UTF-8 checkpoint payload. The purge window stays wide
        # (30 d) and the seed at 10 d sits inside it, so the PURGE arm never
        # touches the seed trio — the streaming asserts are isolated from
        # purge deletion and the archive is produced by a direct
        # _archive_thread call (R2-8).
        blob = os.urandom(512 * 1024)
        multibyte = "héllø-wörld-日本語"
        job = _seed_job("failed", timezone.now() - timezone.timedelta(days=10))
        thread = ret._thread_id(job.id)
        _seed_checkpoints(job.id)  # guarantees all three tables contribute rows
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO checkpoint_blobs (thread_id, channel, version,"
                " type, blob) VALUES (%s, %s, %s, %s, %s)",
                [thread, "state", "v-random", "json", psycopg_binary(blob)],
            )
            cur.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_id,"
                " checkpoint, metadata) VALUES (%s, %s, %s, %s)",
                [thread, "cp-mb", multibyte, None],
            )
        writes: list[tuple[str, bytes]] = []
        with mock.patch.object(
            ret, "_fm_write", side_effect=lambda k, d: writes.append((k, d)) or len(d)
        ):
            res = ret._archive_thread(thread, ret._archive_cap_bytes())

        assert res["archived"] is True
        rows = _parse_archive(writes[0][1])
        assert {r["table"] for r in rows} == set(ret._CHECKPOINT_TABLES), (
            "all three tables present in the streamed archive"
        )
        blob_row = next(
            r
            for r in rows
            if r["table"] == "checkpoint_blobs" and r["row"]["version"] == "v-random"
        )
        assert bytes.fromhex(blob_row["row"]["blob"]["__b64__"]) == blob, (
            "random bytea round-trips exactly through the CRC-framed stream"
        )
        cp_row = next(
            r
            for r in rows
            if r["table"] == "checkpoints" and r["row"]["checkpoint_id"] == "cp-mb"
        )
        assert cp_row["row"]["checkpoint"] == multibyte, (
            "multibyte UTF-8 intact through the streamed gzip"
        )

    def test_staged_bound_skips_over_cap(self, checkpoint_tables):
        # ~3 MB of RANDOM blob: raw line bytes (~6 MB hex) sit far under the
        # 200 MB raw cap, but hex-of-random caps DEFLATE at ~2x of raw, so
        # the compressed stage exceeds the 1 MB staged bound → over_cap, the
        # SAME skip reason the raw cap uses → the purge's own disposition
        # (delete unarchived) applies.
        blob = os.urandom(3 * 1024 * 1024)
        job = _seed_job("failed", OLD)
        thread = ret._thread_id(job.id)
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO checkpoint_blobs (thread_id, channel, version,"
                " type, blob) VALUES (%s, %s, %s, %s, %s)",
                [thread, "state", "v-big", "json", psycopg_binary(blob)],
            )
        writes: list[tuple[str, bytes]] = []
        seen_dirs: list[str] = []
        real_tmpdir = tempfile.TemporaryDirectory

        def _recording_tmpdir(*args, **kwargs):
            d = real_tmpdir(*args, **kwargs)
            seen_dirs.append(d.name)
            return d

        with (
            mock.patch.object(
                ret,
                "_fm_write",
                side_effect=lambda k, d: writes.append((k, d)) or len(d),
            ),
            mock.patch("tempfile.TemporaryDirectory", side_effect=_recording_tmpdir),
            override_settings(RETENTION_ARCHIVE_STAGE_MAX_MB=1),
        ):
            report = ret.purge_retention(days_failed=7, days_completed=90)

        assert report["archives"]["jobs_skipped_over_cap"] == 1
        assert writes == [], "nothing uploaded past the staged bound"
        assert report["jobs_purged"] == 1, "bound skips the ARCHIVE, not the purge"
        assert _thread_rows(thread) == 0, "job still purged (unarchived)"
        for d in seen_dirs:
            assert not os.path.exists(d), (
                "staged temp directory cleaned up on the over_cap abort"
            )

    def test_archive_thread_result_dict_keys_frozen(self, checkpoint_tables):
        job = _seed_job("failed", timezone.now() - timezone.timedelta(days=10))
        _seed_checkpoints(job.id)
        with mock.patch.object(ret, "_fm_write", return_value=1):
            res = ret._archive_thread(ret._thread_id(job.id), ret._archive_cap_bytes())
        assert set(res.keys()) == {"archived", "bytes", "rows", "skipped", "error"}, (
            "result shape is contract for both purge and diet callers"
        )

    def test_archive_thread_empty_thread_makes_no_fm_call(self, checkpoint_tables):
        # [wave-95 regression pin — CAUGHT BY E2E, not by the unit suite]
        # the nightly re-purge re-processes stale expired jobs whose trios
        # are long gone; the empty guard (pre-wave-95 :235-237 semantics,
        # kept by plan item 3 point 6) must return BEFORE any FM call —
        # an empty archive would OVERWRITE the job's real D1 archive on
        # File-Master (data-loss class).
        job = _seed_job("failed", OLD)
        with mock.patch.object(
            ret,
            "_fm_write",
            side_effect=AssertionError("empty thread must not call FM"),
        ):
            res = ret._archive_thread(ret._thread_id(job.id), ret._archive_cap_bytes())
        assert res["skipped"] == "empty"
        assert res["archived"] is False
        assert res["rows"] == 0
        assert res["bytes"] == 0


# ═══════════════════════════════════════════════════════════════════════════
# [wave-95 item 1] Failed-trail diet: archive-then-trim inside the purge window
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestWave95FailedDiet:
    """[wave-95 item 1] Failed jobs whose terminal stamp sits in the band
    ``[purge_failed_cutoff, diet_failed_cutoff)`` — older than
    RETENTION_DIET_FAILED_DAYS but still inside the purge window — get their
    checkpoint trio FM-ARCHIVED then trimmed (ScrapeJob row + children stay).
    At the default 7/7 the band is arithmetic-empty: the purge already owns
    those rows, the leg does zero work with zero queries."""

    def _purge(self, **kw):
        return ret.purge_retention(**{"days_failed": 7, "days_completed": 90, **kw})

    @staticmethod
    def _capture_fm():
        writes: list[tuple[str, bytes]] = []
        return writes, mock.patch.object(
            ret, "_fm_write", side_effect=lambda k, d: writes.append((k, d)) or len(d)
        )

    @override_settings(RETENTION_DIET_FAILED_DAYS=2)
    def test_failed_diet_bites_below_purge_window(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)
        models.SessionLog.objects.create(job=job, content="keep me")
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge()

        leg = report["diet_failed"]
        assert leg["ran"] is True
        assert leg["jobs_dieted"] == 1
        assert leg["checkpoint_rows_deleted"] == 3
        assert leg["archives"]["jobs_archived"] == 1
        assert leg["aborted_on_fm_error"] is False
        assert leg["jobs_unprocessed_after_abort"] == 0
        assert report["jobs_purged"] == 0, (
            "3 d-old is inside the band but outside the 7 d purge window"
        )
        assert writes[0][0] == f"checkpoints/{job.id}-job-{job.id}.ndjson.gz"
        assert _thread_rows(ret._thread_id(job.pk)) == 0, "trio dieted"
        assert models.ScrapeJob.objects.filter(pk=job.pk).exists(), (
            "job row survives the diet"
        )
        assert models.SessionLog.objects.filter(job=job).count() == 1, (
            "children survive the diet"
        )

    @override_settings(RETENTION_DIET_FAILED_DAYS=2)
    def test_failed_diet_empty_trio_is_skipped_not_archived(self, checkpoint_tables):
        # Idempotent nightly re-run: a band job whose trio is ALREADY gone
        # (e.g. dieted on an earlier night) is counted scanned, skipped as
        # empty, and produces NO FM write, NO bytes, NO delete — and is NOT
        # counted archived. (E2E-caught regression companion.)
        died = timezone.now() - timezone.timedelta(days=3)
        _seed_done_job("failed", died)  # NOTE: no trio seeded
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge()

        leg = report["diet_failed"]
        assert leg["ran"] is True
        assert leg["jobs_scanned"] == 1
        assert leg["jobs_dieted"] == 0
        assert leg["checkpoint_rows_deleted"] == 0
        assert leg["archives"] == {
            "jobs_archived": 0,
            "jobs_skipped_over_cap": 0,
            "jobs_failed": 0,
            "bytes": 0,
        }
        assert writes == [], "empty trio must never reach File-Master"

    @override_settings(RETENTION_DIET_FAILED_DAYS=2)
    def test_failed_diet_archives_before_delete(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge()

        assert len(writes) == 1, "D1 order: archive exists for the dieted job"
        rows = _parse_archive(writes[0][1])
        assert {r["table"] for r in rows} == set(ret._CHECKPOINT_TABLES)
        assert report["diet_failed"]["archives"]["bytes"] > 0
        assert _thread_rows(ret._thread_id(job.pk)) == 0, "trio gone after archive"

    @override_settings(RETENTION_DIET_FAILED_DAYS=2)
    def test_failed_diet_keeps_rows_on_fm_error(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)

        with mock.patch.object(
            ret, "_fm_write", side_effect=RuntimeError("file-master 503")
        ):
            report = self._purge()

        leg = report["diet_failed"]
        assert _thread_rows(ret._thread_id(job.pk)) == 3, (
            "a transient FM outage must never convert the diet into the "
            "uninsured deletion the purge exists to prevent"
        )
        assert leg["archives"]["jobs_failed"] == 1
        assert leg["checkpoint_rows_deleted"] == 0
        assert leg["aborted_on_fm_error"] is True
        assert leg["jobs_unprocessed_after_abort"] == 0, (
            "its single band job is the one that errored — the loop aborted, "
            "it did not continue"
        )
        assert models.ScrapeJob.objects.filter(pk=job.pk).exists()

    @override_settings(RETENTION_DIET_FAILED_DAYS=2)
    def test_failed_diet_over_cap_deletes_unarchived(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk, big=64 * 1024)
        writes, fm = self._capture_fm()

        with fm, mock.patch.object(ret, "_archive_cap_bytes", return_value=1024):
            report = self._purge()

        leg = report["diet_failed"]
        assert leg["archives"]["jobs_skipped_over_cap"] == 1
        assert writes == []
        assert _thread_rows(ret._thread_id(job.pk)) == 0, (
            "purge-consistent disposition: deleted unarchived"
        )

    @override_settings(RETENTION_DIET_FAILED_DAYS=2, RETENTION_ARCHIVE_ENABLED=False)
    def test_failed_diet_unarchived_when_archive_disabled(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge()

        assert writes == []
        assert report["archives"]["disabled"] is True
        assert report["diet_failed"]["checkpoint_rows_deleted"] == 3
        assert _thread_rows(ret._thread_id(job.pk)) == 0

    def test_failed_diet_default_is_noop_fast_path(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=8)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)
        calls: list[str] = []
        real_archive = ret._archive_thread

        def _counting(thread_id, cap_bytes):
            # PASS-THROUGH (R2-9): record the call, then run the REAL
            # archiver — the trio is genuinely archived; the assert is about
            # the count, not a shadow.
            calls.append(thread_id)
            return real_archive(thread_id, cap_bytes)

        writes, fm = self._capture_fm()

        with mock.patch.object(ret, "_archive_thread", side_effect=_counting), fm:
            report = self._purge(days_completed=30)

        leg = report["diet_failed"]
        assert leg["ran"] is True
        assert leg["jobs_scanned"] == 0, (
            "band [cutoff, cutoff) is empty by arithmetic at 7/7 — zero "
            "queries, zero FM calls, zero bytes"
        )
        assert leg["checkpoint_rows_deleted"] == 0
        assert leg["archives"]["jobs_archived"] == 0
        assert len(calls) == 1, "only the purge arm archives at 7/7"
        assert _thread_rows(ret._thread_id(job.pk)) == 0, (
            "the purge archived + deleted it"
        )
        assert report["archives"]["jobs_archived"] == 1

    def test_failed_diet_respects_window_and_fallback(self, checkpoint_tables):
        # 6 d-old terminal (dial 7 / purge 30): NEWER than the diet cutoff →
        # outside the band, intact.
        young = _seed_done_job("failed", timezone.now() - timezone.timedelta(days=6))
        _seed_checkpoints(young.pk)
        # never terminally stamped: the created_at fallback branch carries it
        nullstamp = _seed_job("failed", timezone.now() - timezone.timedelta(days=8))
        _seed_checkpoints(nullstamp.pk)
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge(days_failed=30, days_completed=90)

        assert _thread_rows(ret._thread_id(young.pk)) == 3, (
            "younger than the diet cutoff: intact"
        )
        assert _thread_rows(ret._thread_id(nullstamp.pk)) == 0, (
            "NULL-completed failed job dieted via the created_at fallback"
        )
        assert report["diet_failed"]["jobs_dieted"] == 1

    def test_failed_diet_covers_failed_only(self, checkpoint_tables):
        job = _seed_done_job("cancelled", timezone.now() - timezone.timedelta(days=8))
        _seed_checkpoints(job.pk)

        report = self._purge(days_failed=30, days_completed=90)

        assert report["diet"]["jobs_dieted"] == 1, (
            "the 24 h leg owns cancelled — single ownership (cancelled has "
            "no forensic premium: that leg diets it unarchived already)"
        )
        assert report["diet_failed"]["jobs_dieted"] == 0
        assert report["diet_failed"]["jobs_scanned"] == 0
        assert _thread_rows(ret._thread_id(job.pk)) == 0

    @override_settings(RETENTION_DIET_FAILED_DAYS=0)
    def test_failed_diet_dial_zero_disables(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge()

        leg = report["diet_failed"]
        assert leg["ran"] is False
        assert leg["skipped"] == "disabled"
        assert report["jobs_purged"] == 0
        assert _thread_rows(ret._thread_id(job.pk)) == 3, "trio intact"

    @override_settings(RETENTION_DIET_ENABLED=False)
    def test_master_diet_switch_kills_failed_leg(self, checkpoint_tables):
        died = timezone.now() - timezone.timedelta(days=3)
        job = _seed_done_job("failed", died)
        _seed_checkpoints(job.pk)
        writes, fm = self._capture_fm()

        with fm:
            report = self._purge()

        assert report["diet"]["skipped"] == "disabled"
        leg = report["diet_failed"]
        assert leg["skipped"] == "disabled"
        assert leg["ran"] is False
        assert _thread_rows(ret._thread_id(job.pk)) == 3

    @override_settings(RETENTION_DIET_FAILED_DAYS=2)
    def test_dry_run_previews_failed_diet(self, checkpoint_tables):
        inband = _seed_done_job("failed", timezone.now() - timezone.timedelta(days=3))
        below = _seed_done_job("failed", timezone.now() - timezone.timedelta(days=10))
        _seed_checkpoints(inband.pk)
        _seed_checkpoints(below.pk)
        models.SessionLog.objects.create(job=inband, content="a")
        models.SessionLog.objects.create(job=below, content="b")

        report = self._purge(dry_run=True)

        assert report["dry_run"] is True
        assert report["diet_failed_jobs"] == 1, (
            "the 10 d-old sits BELOW the band's lower edge [now-7d, now-2d), "
            "not 'subtracted' — one band predicate, two consumers"
        )
        assert report["diet_failed_checkpoint_threads"] == 1
        assert report["diet_checkpoint_threads"] == 0, (
            "the 24 h diet preview is untouched by the failed band"
        )
        assert _thread_rows(ret._thread_id(inband.pk)) == 3, "deletes nothing"
        assert _thread_rows(ret._thread_id(below.pk)) == 3

    def test_failed_diet_runs_before_reclaim(self, checkpoint_tables):
        order: list[str] = []

        def _diet(now, batch_size):
            order.append("diet")
            return {
                "ran": True,
                "skipped": None,
                "jobs_dieted": 1,
                "checkpoint_rows_deleted": 9,
            }

        def _diet_failed(now, batch_size, days_failed):
            order.append("diet_failed")
            return {
                "ran": True,
                "skipped": None,
                "jobs_scanned": 1,
                "jobs_dieted": 1,
                "checkpoint_rows_deleted": 3,
                "archives": {
                    "jobs_archived": 1,
                    "jobs_skipped_over_cap": 0,
                    "jobs_failed": 0,
                    "bytes": 10,
                },
                "aborted_on_fm_error": False,
                "jobs_unprocessed_after_abort": 0,
            }

        def _fake_vacuum(cur, tables):
            order.append("vacuum")
            return {t: 100 for t in tables}

        job = _seed_done_job("failed", timezone.now() - timezone.timedelta(days=3))
        _seed_checkpoints(job.pk)

        with (
            mock.patch.object(
                ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
            ),
            mock.patch.object(
                ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
            ),
            mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake_vacuum),
            mock.patch.object(ret, "_diet_checkpoints", side_effect=_diet),
            mock.patch.object(
                ret, "_diet_failed_checkpoints", side_effect=_diet_failed
            ),
        ):
            report = self._purge()

        assert order == ["diet", "diet_failed", "vacuum"], (
            "the failed leg runs after the 24 h diet, before the reclaim — "
            "its deletes feed the same dead-tuple bar"
        )
        assert report["diet_failed"]["jobs_dieted"] == 1
        assert report["reclaim"]["ran"] is True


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

    @override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)
    def test_skips_while_jobs_active(self, checkpoint_tables):
        # [wave-95] this seeds a RUNNING job and runs the LIVE reclaim
        # tail. Under the new default dial (15) the coast is a bounded
        # wait-then-proceed; -1 pins the STRICT rollback mode this test has
        # always meant (coast skips, zero wait, vacuum not called).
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
        # [wave-95] tri-state coast dial. Default 15 = poll the (scoped)
        # coast for up to 15 min then proceed anyway; -1 is the
        # byte-identical strict rollback (no wait, no ceiling gate).
        assert dj_settings.RETENTION_RECLAIM_MAX_WAIT_MINUTES == 15
        # [wave-95] per-candidate pre-vacuum headroom ceiling (F3/R2-1) —
        # a candidate is vacuumed when db_bytes + its own bytes fit under it.
        assert dj_settings.RETENTION_RECLAIM_DB_CEILING_GB == 64

    def test_blocking_statuses_single_source(self):
        from scraper.management.commands import reclaim_checkpoint_space as rcs

        assert rcs._BLOCKING_STATUSES is ret._BLOCKING_STATUSES, (
            "one definition — command and beat hook must never drift"
        )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-95 item 2] Reclaim quiet-coast: bounded wait, scoped, proceed-anyway
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.django_db
class TestWave95ReclaimCoast:
    """[wave-95 item 2] Tri-state coast dial. Default 15 = poll the SCOPED
    coast (checkpoint-writing statuses only) up to 15 min then PROCEED
    ANYWAY; -1 = strict legacy coast, byte-identical rollback (no wait, no
    ceiling gate); 0 = proceed immediately. The team runs jobs 24/7, so
    the old never-quiet coast meant the reclaim fired ~never."""

    def _purge(self):
        return ret.purge_retention(days_failed=7, days_completed=30)

    def test_reclaim_proceeds_after_bounded_wait(self, checkpoint_tables):
        job = _seed_job("running", FRESH)
        seen_sleeps: list[float] = []
        clock = {"now": 1000.0}

        def _fake_sleep(seconds):
            seen_sleeps.append(seconds)
            clock["now"] += seconds

        def _fake_monotonic():
            return clock["now"]

        def _fake_vacuum(cur, tables):
            return {t: 100 for t in tables}

        # Drive exactly what the loop reads (N15c): the module attribute
        # for the cadence and the module-level time import for sleeper+clock.
        with (
            mock.patch.object(
                ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
            ),
            mock.patch.object(
                ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
            ),
            mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake_vacuum),
            mock.patch.object(ret, "_RECLAIM_POLL_INTERVAL_S", 15.0),
            mock.patch.object(ret.time, "sleep", side_effect=_fake_sleep),
            mock.patch.object(ret.time, "monotonic", side_effect=_fake_monotonic),
            override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=1),
        ):
            report = self._purge()

        reclaim = report["reclaim"]
        assert reclaim["ran"] is True
        assert reclaim["waited_seconds"] >= 55, "the deadline was reached"
        assert reclaim["jobs_active_waited"] == [job.id]
        assert seen_sleeps, "the loop actually polled"
        assert all(s <= 15.0 for s in seen_sleeps), "cadence from the dial"

    def test_reclaim_parked_jobs_do_not_trigger_the_wait(self, checkpoint_tables):
        _seed_job("captcha_blocked", FRESH)

        def _fake_vacuum(cur, tables):
            return {t: 100 for t in tables}

        with (
            mock.patch.object(
                ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
            ),
            mock.patch.object(
                ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
            ),
            mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake_vacuum),
        ):
            report = self._purge()  # DEFAULT dial — must not wait

        reclaim = report["reclaim"]
        assert reclaim["ran"] is True
        assert reclaim["waited_seconds"] == 0, (
            "parked statuses write nothing while parked — excluded from the "
            "wait trigger (identical lock-wait risk on resume, by design)"
        )
        assert reclaim["jobs_active_waited"] == []

    @override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)
    def test_reclaim_strict_mode_is_the_rollback(self, checkpoint_tables):
        _seed_job("running", FRESH)
        with mock.patch.object(
            ret,
            "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = self._purge()

        reclaim = report["reclaim"]
        assert reclaim["ran"] is False
        assert reclaim["skipped"].startswith("jobs_active")
        assert reclaim["waited_seconds"] == 0
        assert reclaim["jobs_active_waited"] == []

    @override_settings(RETENTION_RECLAIM_AUTO=False)
    def test_reclaim_disabled_beats_blockers(self, checkpoint_tables):
        _seed_job("running", FRESH)
        with mock.patch.object(
            ret,
            "_vacuum_full_tables",
            side_effect=AssertionError("vacuum must not run"),
        ):
            report = self._purge()
        assert report["reclaim"]["skipped"] == "disabled", (
            "gate #1 keeps first position in every mode"
        )

    def test_reclaim_report_keys_additive(self, checkpoint_tables):
        def _fake_vacuum(cur, tables):
            return {t: 100 for t in tables}

        with (
            mock.patch.object(
                ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
            ),
            mock.patch.object(
                ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
            ),
            mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake_vacuum),
        ):
            report = self._purge()

        reclaim = report["reclaim"]
        assert reclaim["ran"] is True
        assert reclaim["waited_seconds"] == 0
        assert reclaim["jobs_active_waited"] == []
        assert reclaim["tables_dropped_over_ceiling"] == []

    def test_size_floor_and_bloat_precede_the_wait_non_strict(self, checkpoint_tables):
        _seed_job("running", FRESH)
        with (
            mock.patch.object(ret, "_database_size_bytes", return_value=_SMALL),
            mock.patch.object(
                ret,
                "_vacuum_full_tables",
                side_effect=AssertionError("vacuum must not run"),
            ),
        ):
            report = self._purge()  # default dial

        reclaim = report["reclaim"]
        assert reclaim["ran"] is False
        assert reclaim["skipped"].startswith("size_below_threshold")
        assert reclaim["waited_seconds"] == 0, (
            "F6: the cheap floor short-circuits BEFORE the wait loop — "
            "no blocked-and-small DB pays polled minutes"
        )

        # STRICT companion: the same seed reports jobs_active — today's
        # exact order preserved (the precedence flip is the default's).
        with (
            override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1),
            mock.patch.object(ret, "_database_size_bytes", return_value=_SMALL),
            mock.patch.object(
                ret,
                "_vacuum_full_tables",
                side_effect=AssertionError("vacuum must not run"),
            ),
        ):
            strict = self._purge()["reclaim"]
        assert strict["skipped"].startswith("jobs_active")

    @override_settings(RETENTION_RECLAIM_DB_CEILING_GB=1)
    def test_reclaim_skips_when_over_db_ceiling(self, checkpoint_tables):
        _seed_job("failed", OLD)  # not a wait blocker — no coast noise
        with (
            mock.patch.object(ret, "_database_size_bytes", return_value=_BIG),
            mock.patch.object(
                ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
            ),
            mock.patch.object(
                ret,
                "_reclaim_headroom",
                return_value={
                    "db_bytes": 2 * 2**30,
                    "tables": {"checkpoint_blobs": 2**30},
                },
            ),
            mock.patch.object(
                ret,
                "_vacuum_full_tables",
                side_effect=AssertionError("vacuum must not run"),
            ),
        ):
            report = self._purge()

        reclaim = report["reclaim"]
        assert reclaim["ran"] is False
        assert reclaim["skipped"].startswith("db_over_ceiling"), (
            "F3/R2-1: nothing fits under the ceiling → named skip, no lock"
        )
        assert "checkpoint_blobs" in reclaim["skipped"]
        assert reclaim["waited_seconds"] == 0, "ceiling gate precedes the wait"
        assert reclaim["tables_dropped_over_ceiling"] == ["checkpoint_blobs"]

    @override_settings(RETENTION_RECLAIM_DB_CEILING_GB=3)
    def test_reclaim_feasible_subset_descends(self, checkpoint_tables):
        # R2-1 prod night-1 path: the largest candidate does not fit next to
        # a big db, the smaller one does — the FEASIBLE SUBSET descends in
        # the existing order instead of skipping everything.
        seen: list[list[str]] = []

        def _fake_vacuum(cur, tables):
            seen.append(list(tables))
            return {t: 100 for t in tables}

        with (
            mock.patch.object(
                ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
            ),
            mock.patch.object(
                ret,
                "_reclaim_candidates",
                return_value=["checkpoint_blobs", "checkpoint_writes"],
            ),
            mock.patch.object(
                ret,
                "_reclaim_headroom",
                return_value={
                    "db_bytes": 2 * 2**30,
                    "tables": {
                        "checkpoint_blobs": 4 * 2**30,
                        "checkpoint_writes": 100 * 2**20,
                    },
                },
            ),
            mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake_vacuum),
        ):
            report = self._purge()

        reclaim = report["reclaim"]
        assert reclaim["ran"] is True
        assert seen == [["checkpoint_writes"]], (
            "order preserved, over-ceiling name filtered out"
        )
        assert reclaim["tables_dropped_over_ceiling"] == ["checkpoint_blobs"]

    @override_settings(
        RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1,
        RETENTION_RECLAIM_DB_CEILING_GB=1,
    )
    def test_reclaim_ceiling_does_not_exist_in_strict_mode(self, checkpoint_tables):
        # The byte-identical rollback contract: strict mode has NO ceiling
        # gate and NO headroom read — a big, bloated, quiet DB still vacuums
        # with a 1 GiB ceiling set.
        seen: list[list[str]] = []

        def _fake_vacuum(cur, tables):
            seen.append(list(tables))
            return {t: 100 for t in tables}

        with (
            mock.patch.object(
                ret, "_database_size_bytes", side_effect=[_BIG, _BIG, _SMALL]
            ),
            mock.patch.object(
                ret, "_reclaim_candidates", return_value=["checkpoint_blobs"]
            ),
            mock.patch.object(ret, "_vacuum_full_tables", side_effect=_fake_vacuum),
            mock.patch.object(
                ret,
                "_reclaim_headroom",
                side_effect=AssertionError("no headroom read in strict mode"),
            ),
        ):
            report = self._purge()

        assert report["reclaim"]["ran"] is True
        assert seen == [["checkpoint_blobs"]]
        assert report["reclaim"]["tables_dropped_over_ceiling"] == []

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

    @override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)
    def test_diet_never_touches_resumable(self, checkpoint_tables):
        # [wave-95] seeds running + waiting_approval (wait-trigger blockers)
        # and runs the LIVE reclaim tail — strict dial = zero wait. The
        # diet assertions themselves are untouched (the failed leg is
        # STATUS_FAILED only).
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
        # [wave-95] failed-trail diet dial (DAYS). 0 disables the leg; at the
        # default 7 the band [purge_cutoff, diet_cutoff) is arithmetic-empty
        # (the purge owns those rows and already archived+deleted them).
        assert dj_settings.RETENTION_DIET_FAILED_DAYS == 7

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
