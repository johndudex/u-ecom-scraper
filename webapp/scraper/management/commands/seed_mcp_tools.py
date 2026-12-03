"""Seed the MCP tool catalog from the frozen snapshot (idempotent, by route).

Mirrors migration 0056's RunPython seed (fresh environments get the catalog
without a command) and gives operators an explicit re-sync with a
reconciliation report. NEVER touches ``is_active`` — an operator's kill
switch survives re-seeds — and never overwrites admin-edited descriptions
unless ``--force``.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from scraper.mcp_catalog import (
    APP_EXTRA_TOOLS,
    DISPOSITIONS,
    SNAPSHOT_PARTNER_TOOLS,
    derive_partner_tools,
)
from scraper.models import McpTool

# Snapshot fields synced on existing rows. ``is_active`` is deliberately
# absent — the global kill switch must survive every re-seed — and
# ``description`` is only synced with --force (admin-edited text is sacred).
_SYNC_FIELDS = (
    "name",
    "operation_id",
    "is_mutating",
    "enabled_by_default",
    "source",
)


class Command(BaseCommand):
    help = (
        "Seed the MCP tool catalog (18 partner rows + optional app extras) "
        "from the frozen snapshot in scraper/mcp_catalog.py."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--extras",
            action="store_true",
            help="also create the 5 app-surface rows (all disabled by default)",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="also overwrite admin-edited descriptions with snapshot text",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="report what would change; write nothing",
        )

    def handle(self, *args, **options):
        extras = options["extras"]
        force = options["force"]
        dry_run = options["dry_run"]

        rows = list(SNAPSHOT_PARTNER_TOOLS)
        if extras:
            rows = rows + list(APP_EXTRA_TOOLS)

        created = updated = unchanged = desc_left = 0
        with transaction.atomic():
            for row in rows:
                defaults = {
                    # Partner snapshot rows carry no explicit "source" —
                    # they are the derivation, i.e. source="partner".
                    field: row.get(field, "partner" if field == "source" else None)
                    for field in _SYNC_FIELDS
                }
                defaults["description"] = row["description"]
                # Lookup key is (route, operation_id): dual-method routes
                # (jobs, extractors/<str:slug>) each carry a read AND a
                # write tool row, so route alone is not a unique anchor.
                existing = McpTool.objects.filter(
                    route=row["route"], operation_id=row["operation_id"]
                ).first()
                if existing is None:
                    created += 1
                    if not dry_run:
                        McpTool.objects.create(route=row["route"], **defaults)
                    continue
                changes = {
                    field: defaults[field]
                    for field in _SYNC_FIELDS
                    if getattr(existing, field) != defaults[field]
                }
                if force and existing.description != row["description"]:
                    changes["description"] = row["description"]
                elif existing.description != row["description"]:
                    desc_left += 1
                if changes:
                    updated += 1
                    if not dry_run:
                        for field, value in changes.items():
                            setattr(existing, field, value)
                        existing.save(update_fields=list(changes))
                else:
                    unchanged += 1

        prefix = "dry-run: " if dry_run else ""
        self.stdout.write(
            f"{prefix}created={created} updated={updated} unchanged={unchanged}"
        )
        if desc_left:
            self.stdout.write(
                f"{desc_left} admin-edited description(s) left untouched "
                "(pass --force to overwrite)"
            )
        self._report_dispositions()
        self._report_drift(extras=extras)

    def _report_dispositions(self):
        self.stdout.write("dispositions:")
        for d in DISPOSITIONS:
            target = d["route"] or f"spec operation {d['operation_id']}"
            self.stdout.write(
                f"  - {d['tool_name']} [{target}]: {d['reason']} "
                f"Alternative: {d['alternative']}."
            )

    def _report_drift(self, extras: bool):
        try:
            result = derive_partner_tools()
        except Exception as exc:  # unreadable spec/urlconf — report, don't crash
            self.stdout.write(
                self.style.WARNING(f"derivation unavailable ({exc}); drift not checked")
            )
            return

        warnings = []
        derived_routes = {r["route"] for r in result["rows"]}
        for tool in McpTool.objects.filter(source="partner"):
            if tool.route not in derived_routes:
                warnings.append(
                    f"DB partner row {tool.name} ({tool.route}) is absent from "
                    "the live derivation — route removed? Deactivate or delete "
                    "the row."
                )
        for operation_id in result["drift"]["spec_operations_without_route"]:
            warnings.append(
                f"spec operation {operation_id} matches no live route and has "
                "no disposition"
            )
        for route in result["drift"]["routes_without_rows"]:
            warnings.append(
                f"live route {route} yields no derived row and has no "
                "disposition — add a snapshot row or a disposition entry"
            )
        if not extras:
            # Only meaningful without --extras noise.
            for row in result["rows"]:
                if not McpTool.objects.filter(
                    route=row["route"], operation_id=row["operation_id"]
                ).exists():
                    warnings.append(
                        f"derived row {row['name']} ({row['route']}) is not "
                        "seeded — re-run without --dry-run"
                    )

        if warnings:
            for warning in warnings:
                self.stdout.write(self.style.WARNING(f"drift: {warning}"))
        else:
            self.stdout.write("drift: none")
