"""MCP tool catalog — derivation + seed (plan_django.md §5, tests 1-7b).

D1: the catalog is DERIVED from live sources (``scraper/api/urls.py`` route
patterns + ``docs/specs/sync_api.yaml`` operationIds) and pinned against the
frozen SNAPSHOT in ``scraper/mcp_catalog.py`` plus the NORMATIVE 18-tool table
in ``scratch/mcp/plan_architecture.md`` §3.3 / ``plan_contract.md`` §6
(binding decision 1). Any drift between the live partner surface, the
snapshot, and the plan turns this module red — that is the point: a new
partner route without a re-seed cannot slip through silently.
"""
import importlib
from io import StringIO

from django.apps import apps as global_apps
from django.core.management import call_command
from django.test import TestCase
from scraper.mcp_catalog import (
    APP_EXTRA_TOOLS,
    DISPOSITIONS,
    SNAPSHOT_PARTNER_TOOLS,
    derive_partner_tools,
)
from scraper.models import McpTokenTool, McpTool

# The normative 18-tool set (wave-84 appended restart_job — the partner
# fix-flow surface). A literal ON PURPOSE: this is the plan↔code drift pin,
# not a derivation. 21 spec operationIds − 3 operation dispositions
# (deleteExtractor, updateJobCallback, createWsToken) = 18.
NORMATIVE_TOOLS = frozenset({
    "check_site", "discover_fields", "validate_schema", "list_extractors",
    "get_extractor", "patch_extractor", "archive_extractor",
    "unarchive_extractor", "create_job", "list_jobs", "get_job_status",
    "get_job_sample", "get_job_output", "download_job_output",
    "get_job_scraper_code", "get_job_callback", "cancel_job",
    "restart_job",
})

# scraper/api/urls.py urlpatterns — 18 route patterns (contract §6's
# reconciliation row + wave-84's restart route).
PARTNER_ROUTE_COUNT = 18

# The optional app-surface extras (inventory §5a/§5b session-auth tools);
# get_health/get_version are deliberately NOT among them (D6: /api/version/
# emits git_sha/branch/wave — marker material). The restart_job extra was
# RETIRED in wave-84: the partner catalog grew its own restart_job and
# McpTool.name is unique — see scraper/mcp_catalog.py APP_EXTRA_TOOLS.
APP_EXTRA_NAMES = frozenset({
    "get_job_logs", "get_job_tool_calls", "list_recent_jobs",
    "update_job", "resolve_approval",
})


def _seed(**flags):
    out = StringIO()
    call_command("seed_mcp_tools", stdout=out, **flags)
    return out.getvalue()


class TestDerivation(TestCase):
    """D1 — derive() from live sources == SNAPSHOT == the normative table."""

    def test_derive_matches_live_routes_and_spec(self):
        from scraper.api import urls as partner_urls

        result = derive_partner_tools()
        rows = result["rows"]

        # Identity triples: SNAPSHOT == derive(), exactly 18 rows.
        derived = {(r["name"], r["operation_id"], r["route"]) for r in rows}
        snapshot = {
            (r["name"], r["operation_id"], r["route"])
            for r in SNAPSHOT_PARTNER_TOOLS
        }
        # 18 rows over 16 routes — the dual-method routes each yield a
        # read + a write tool (plan §2; wave-84 added the restart route).
        self.assertEqual(len(rows), len(NORMATIVE_TOOLS))
        self.assertEqual(derived, snapshot)

        # …and SNAPSHOT's names are exactly the normative 18 (plan §3.3 +
        # wave-84).
        self.assertEqual(
            {r["name"] for r in SNAPSHOT_PARTNER_TOOLS}, NORMATIVE_TOOLS
        )

        # Every live urlconf pattern is covered by a derived row OR named in
        # DISPOSITIONS (no route silently missing a tool).
        live = {str(p.pattern) for p in partner_urls.urlpatterns}
        self.assertEqual(len(live), PARTNER_ROUTE_COUNT)
        covered = {r["route"] for r in rows}
        dispositioned = {d["route"] for d in DISPOSITIONS if d["route"]}
        self.assertTrue(live <= covered | dispositioned, live - covered)

        # derive() maps every routed spec operationId: no drift in either
        # direction, and the disposition accounting closes (21 spec ops =
        # 18 rows + 3 dispositioned operations; 2 routes dispositioned).
        self.assertEqual(result["drift"]["spec_operations_without_route"], [])
        self.assertEqual(result["drift"]["routes_without_rows"], [])
        self.assertEqual(len(result["dispositioned_operations"]), 3)
        self.assertEqual(len(result["dispositioned_routes"]), 2)


class TestSeedCommand(TestCase):
    """D1 — seed_mcp_tools: idempotent, dispositioned, never touches state."""

    def test_seed_creates_partner_rows_idempotently(self):
        # A fresh DB (this test DB just ran migrations) already carries the
        # catalog — migration 0056's RunPython seed exists so fresh deploys
        # never depend on someone remembering the command.
        self.assertEqual(
            McpTool.objects.filter(source="partner").count(),
            PARTNER_ROUTE_COUNT,
        )

        # The command is idempotent on ANY state: empty DB → create 18 →
        # second run creates nothing.
        McpTool.objects.all().delete()
        first = _seed()
        self.assertIn("created=18", first)
        second = _seed()
        self.assertIn("created=0", second)

        # Row set == derive() — the DB is never a second catalog.
        derived = {(r["name"], r["operation_id"], r["route"])
                   for r in derive_partner_tools()["rows"]}
        db_rows = set(
            McpTool.objects.filter(source="partner")
            .values_list("name", "operation_id", "route")
        )
        self.assertEqual(db_rows, derived)

        # Migration seed absent-duplicate safe: re-running the 0056 seed
        # operation on an already-seeded DB adds nothing (get_or_create by
        # route). Module names may start with a digit — importlib handles it.
        migration = importlib.import_module(
            "scraper.migrations.0056_mcp_tokens_and_tools"
        )
        migration.seed_mcp_tools(global_apps, None)
        self.assertEqual(
            McpTool.objects.filter(source="partner").count(),
            PARTNER_ROUTE_COUNT,
        )

    def test_delete_extractor_not_seeded_and_dispositioned(self):
        _seed()
        self.assertFalse(McpTool.objects.filter(name="delete_extractor").exists())
        entry = next(
            (d for d in DISPOSITIONS if d["tool_name"] == "delete_extractor"),
            None,
        )
        # D1's named disposition — present AND carrying a reason.
        self.assertIsNotNone(entry)
        self.assertTrue(entry["reason"].strip())

    def test_update_job_callback_dispositioned_not_seeded(self):
        _seed()
        self.assertFalse(
            McpTool.objects.filter(name="update_job_callback").exists()
        )
        # The callback ROUTE is covered — by its GET half ONLY.
        callback_rows = McpTool.objects.filter(route="jobs/<int:job_id>/callback")
        self.assertEqual(
            [t.name for t in callback_rows], ["get_job_callback"]
        )
        self.assertIn(
            "update_job_callback", {d["tool_name"] for d in DISPOSITIONS}
        )

    def test_extras_flag_creates_five_app_rows_disabled(self):
        # Default run: zero app-surface rows.
        _seed()
        self.assertEqual(McpTool.objects.filter(source="app").count(), 0)

        # --extras: exactly the 5 session-auth tools, all disabled by default.
        _seed(extras=True)
        app_rows = McpTool.objects.filter(source="app")
        self.assertEqual(
            {t.name for t in app_rows}, set(APP_EXTRA_NAMES)
        )
        self.assertEqual(len(APP_EXTRA_TOOLS), len(APP_EXTRA_NAMES))
        self.assertTrue(all(t.enabled_by_default is False for t in app_rows))
        self.assertTrue(all(not r["enabled_by_default"] for r in APP_EXTRA_TOOLS))

    def test_download_enabled_with_cap_pin(self):
        # Binding decision 2: enabled-by-default WITH the MCP-layer hard cap —
        # safe-by-cap, not safe-by-off. Fails if someone re-disables the tool
        # OR silently drops the cap marker from the snapshot.
        row = next(
            r for r in SNAPSHOT_PARTNER_TOOLS if r["name"] == "download_job_output"
        )
        self.assertTrue(row["enabled_by_default"])
        caps = str(row.get("caps", ""))
        self.assertIn("5", caps)
        self.assertIn("MB", caps)

        # …and the seeded DB row carries the same posture.
        _seed()
        self.assertTrue(
            McpTool.objects.get(name="download_job_output").enabled_by_default
        )

    def test_seed_never_touches_is_active(self):
        # An operator's global kill switch survives even a --force re-seed.
        _seed()
        tool = McpTool.objects.get(name="check_site")
        tool.is_active = False
        tool.save(update_fields=["is_active"])
        _seed(force=True)
        tool.refresh_from_db()
        self.assertFalse(tool.is_active)

    def test_ws_token_and_events_dispositioned_not_seeded(self):
        # Binding decision 1: NO rows for the streaming surfaces, under any
        # spelling — they can therefore NEVER appear in an enabled-tools
        # vocabulary (the M2M targets McpTool rows).
        _seed(extras=True)  # even with extras on, these stay out
        for banned in ("create_ws_token", "ws_token", "job_events", "events"):
            self.assertFalse(McpTool.objects.filter(name=banned).exists())

        names = {d["tool_name"] for d in DISPOSITIONS}
        self.assertIn("create_ws_token", names)
        self.assertIn("job_events", names)
        for d in DISPOSITIONS:
            if d["tool_name"] in ("create_ws_token", "job_events"):
                self.assertTrue(d["reason"].strip())

        self.assertFalse(
            McpTokenTool.objects.filter(
                tool__name__in=["create_ws_token", "job_events"]
            ).exists()
        )
