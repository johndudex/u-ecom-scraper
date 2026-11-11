"""[railway-db-offload P1] One-time disk reclaim via VACUUM FULL.

Retention deletes rows; Postgres never returns the relation files — three
months of checkpoint writes left the Railway volume at ~40 GB even though
every purge since has succeeded (dead-tuple high-water mark). This command
rewrites the checkpoint trio (blobs first — the bulk carriers) with
``VACUUM FULL``, which shrinks the files to live content.

GUARD: refuses to start while any non-terminal job exists (pending /
running / waiting_approval / parked statuses can re-drive and would block
on the exclusive lock). VACUUM FULL cannot run inside a transaction, so
this runs on a plain cursor outside ``atomic`` — do not wrap the call.

Run on Railway via console (DB is internal-only): the reviewed command
replaces ad-hoc console SQL, which is exactly how the unbounded-DELETE
incident of 2026-09-16 happened.

[beat hook] The same reclaim now runs automatically at the tail of a
successful purge (``scraper.retention._maybe_reclaim``, gated on quiet
coast + size floor + dead-tuple bar). This command stays as the manual
path — operator-directed timing, richer output.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import connection

from scraper.models import ScrapeJob
from scraper.retention import (  # noqa: I001 -- single source of truth
    _BLOCKING_STATUSES,
    _CHECKPOINT_TABLES,
    _database_size_bytes,
    _vacuum_full_tables,
)


class Command(BaseCommand):
    help = (
        "VACUUM FULL the checkpoint trio (blobs first) to reclaim dead-tuple "
        "disk. Refuses while any non-terminal job exists."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--tables",
            nargs="*",
            default=list(_CHECKPOINT_TABLES),
            help="Subset of tables (default: the full trio, blobs first).",
        )

    def handle(self, *args, **options):
        tables = list(options["tables"])
        # blobs first — the bulk carriers; then writes, then the tiny parents
        order = [t for t in ("checkpoint_blobs", "checkpoint_writes", "checkpoints")
                 if t in tables]

        blocking = list(
            ScrapeJob.objects.filter(status__in=_BLOCKING_STATUSES)
            .order_by("id")
            .values_list("id", "status")
        )
        if blocking:
            sample = ", ".join(f"#{jid} {st}" for jid, st in blocking[:5])
            self.stdout.write(
                self.style.WARNING(
                    f"refusing: {len(blocking)} non-terminal job(s) exist "
                    f"({sample}{' ...' if len(blocking) > 5 else ''}). VACUUM "
                    "FULL takes an exclusive lock — re-run in a quiet window."
                )
            )
            return

        before = _database_size_bytes()
        self.stdout.write(f"database before: {before:,} bytes")
        with connection.cursor() as cur:
            # `or {}`: test stubs may return None — don't crash the report.
            sizes = _vacuum_full_tables(cur, order) or {}
        after = _database_size_bytes()
        for table in order:
            self.stdout.write(f"  {table}: {sizes.get(table, 0):,} bytes after")
        self.stdout.write(
            self.style.SUCCESS(
                f"database after: {after:,} bytes "
                f"(reclaimed {before - after:,} bytes / {(before - after) / 2**30:.2f} GiB)"
            )
        )
        self.stdout.write(
            "next: shrink the Railway volume (usage is now well below its "
            "size) and run one test job to verify."
        )
