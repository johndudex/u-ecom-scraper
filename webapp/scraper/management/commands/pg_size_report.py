"""[railway-db-offload P0] Read-only per-table size report.

The 40GB story needs numbers before anything destructive (the 2026-09-16
Railway-console incident was an unbounded DELETE — this command is
SELECT-only by construction). Prints, per table: total bytes (heap + TOAST
+ indexes), heap, TOAST share, live/dead tuples — ordered biggest first —
plus the database total. Also the operator's before/after snapshot for the
P1 VACUUM FULL reclaim window.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = "Read-only per-table size report (bytes + dead tuples), biggest first."

    def handle(self, *args, **options):
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT c.relname,
                       pg_total_relation_size(c.oid)::bigint AS total_bytes,
                       pg_relation_size(c.oid)::bigint      AS heap_bytes,
                       pg_indexes_size(c.oid)::bigint       AS index_bytes,
                       COALESCE(s.n_live_tup, 0)::bigint    AS live_tup,
                       COALESCE(s.n_dead_tup, 0)::bigint    AS dead_tup
                FROM pg_class c
                LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
                WHERE c.relkind = 'r'
                  AND c.relnamespace = 'public'::regnamespace
                ORDER BY total_bytes DESC
                """
            )
            rows = cur.fetchall()
            cur.execute("SELECT pg_database_size(current_database())::bigint")
            db_bytes = cur.fetchone()[0]

        total = sum(r[1] for r in rows)
        width = max((len(r[0]) for r in rows), default=10)
        self.stdout.write(
            f"{'table'.ljust(width)}  {'total':>12}  {'heap':>12}  "
            f"{'toast+rel':>12}  {'live':>10}  {'dead':>10}"
        )
        for name, total_b, heap_b, index_b, live, dead in rows:
            toast_rel = total_b - heap_b - index_b
            self.stdout.write(
                f"{name.ljust(width)}  {total_b:>12,}  {heap_b:>12,}  "
                f"{toast_rel:>12,}  {live:>10,}  {dead:>10,}"
            )
        self.stdout.write(f"\ndatabase: {db_bytes:,} bytes ({db_bytes / 2**30:.2f} GiB)")
        self.stdout.write(f"sum of tables: {total:,} bytes ({total / 2**30:.2f} GiB)")
