"""[railway-db-offload P2] Reinsert an archived job's checkpoint trio.

Reads the NDJSON+gzip archive the purge wrote to File-Master
(``checkpoints/{job_id}-job-{job_id}.ndjson.gz``) and reinserts every row
with its original ``thread_id`` — resume/forensic replay of any archived
job. Refuses to touch a thread that still has rows unless ``--replace``
(deletes those first).
"""
from __future__ import annotations

import gzip
import io
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from scraper import retention as _ret
from scraper.retention import (
    _ARCHIVE_KEY_FMT,
    _CHECKPOINT_TABLES,
    _thread_id,
)


def _decode_value(v):
    if isinstance(v, dict) and set(v) == {"__b64__"}:
        return bytes.fromhex(v["__b64__"])
    return v


class Command(BaseCommand):
    help = (
        "Reinsert a purged job's checkpoint archive from File-Master "
        "(thread_id preserved). Use --replace to clear existing rows first."
    )

    def add_arguments(self, parser):
        parser.add_argument("job_id", type=int)
        parser.add_argument(
            "--replace",
            action="store_true",
            help="Delete existing checkpoint rows for this thread first.",
        )

    def handle(self, *args, **options):
        job_id = options["job_id"]
        key = _ARCHIVE_KEY_FMT.format(job_id=job_id)
        try:
            raw = _ret._fm_read(key)
        except FileNotFoundError as exc:
            raise CommandError(f"no archive at {key}") from exc

        by_table: dict[str, list[dict]] = {t: [] for t in _CHECKPOINT_TABLES}
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            for line in io.TextIOWrapper(gz, encoding="utf-8"):
                entry = json.loads(line)
                if entry.get("table") in by_table:
                    by_table[entry["table"]].append(
                        {k: _decode_value(v) for k, v in entry["row"].items()}
                    )

        thread = _thread_id(job_id)
        with connection.cursor() as cur:
            existing = 0
            for table in _CHECKPOINT_TABLES:
                cur.execute(
                    f"SELECT count(*) FROM {table} WHERE thread_id = %s",  # noqa: S608
                    [thread],
                )
                existing += cur.fetchone()[0]
            if existing and not options["replace"]:
                self.stdout.write(
                    self.style.WARNING(
                        f"thread {thread} already has {existing} row(s); "
                        "pass --replace to clear them first."
                    )
                )
                raise SystemExit(2)

            with transaction.atomic():
                if existing:
                    for table in _CHECKPOINT_TABLES:
                        cur.execute(
                            f"DELETE FROM {table} WHERE thread_id = %s",  # noqa: S608
                            [thread],
                        )
                for table in _CHECKPOINT_TABLES:
                    for row in by_table[table]:
                        cols = list(row)
                        cur.execute(
                            f"INSERT INTO {table} ({', '.join(cols)}) "  # noqa: S608
                            f"VALUES ({', '.join(['%s'] * len(cols))})",
                            [row[c] for c in cols],
                        )

        restored = sum(len(v) for v in by_table.values())
        self.stdout.write(
            self.style.SUCCESS(f"restored {restored} row(s) for {thread} from {key}")
        )
