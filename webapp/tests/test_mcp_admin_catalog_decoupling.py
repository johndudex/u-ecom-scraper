"""W3 §4 — catalog decoupling: the MCP admin plane (x-admin-plane) never
becomes partner tooling.

The admin management surface (plan scratch/mcp_admin_api/plan.md §4) lives
in docs/specs/sync_api.yaml under /api/mcp/admin/* with the operation-level
marker ``x-admin-plane: true`` + tag ``mcp-admin``. These tests pin the
decoupling contract BOTH ways:

- T1 — marked operations never reach rows, dispositions, or drift lists;
      every marked op is visible in ``admin_plane_operations``.
- T2 — two-way path membership: the spec paths under /api/mcp/admin/ are
      EXACTLY the paths carrying marked operations (catches an admin
      endpoint added without the marker AND a partner op wrongly marked).
- T3 — urlconf↔spec equality (the D9 pin): the (method, normalized-path)
      set of scraper.api.mcp_admin.urlpatterns composed with the
      /api/mcp/admin/ mount prefix equals the marked spec ops' set —
      derived from code on both sides, no hand-maintained list.
- T4 — tag⇔marker equivalence: every marked op carries ``tags:
      [mcp-admin]``; no unmarked op does (one control, not two that can
      drift apart).
- T5 — snapshot integrity: the partner snapshot still equals the derived
      rows, still exactly 18 (wave-84 appended restart_job) — the admin
      section changed nothing.

T5 deliberately DOUBLE-PINS test_mcp_seed.py::TestDerivation (its
identity-triple + 18-row assertions). That coupling is intentional
(consistency F13): a future legitimate snapshot change must update BOTH
files — test_mcp_seed.py may not be edited per the wave's D4 rule, so this
file carries the second, independent pin.
"""
from django.test import TestCase
from django.urls import reverse
from scraper.mcp_catalog import (
    SNAPSHOT_PARTNER_TOOLS,
    _load_spec_document,
    _spec_operations,
    derive_partner_tools,
    normalize_route,
    normalize_spec_path,
)

ADMIN_PLANE_PREFIX = "/api/mcp/admin/"
# The no-slash action routes (guardian ledger Row 5 adjudication 1) —
# registered shapes are normative, T3 enforces them mechanically.
ADMIN_PLANE_OPERATION_COUNT = 13
ADMIN_PLANE_URLCONF_ROUTE_COUNT = 10


def _marked_operations():
    """(path, method, operationId) for every x-admin-plane-marked op."""
    return [
        (path, method, op_id)
        for path, method, op_id, _summary, marked in _spec_operations(
            _load_spec_document()
        )
        if marked
    ]


def _admin_mount_prefix() -> str:
    """Derive the mount prefix from the LIVE urlconf (scraper/urls.py
    mounts include("scraper.api.mcp_admin") under /api/mcp/admin/) — no
    hand-maintained string. Slash-free: it is composed with
    normalize_route() output, which carries the leading slash."""
    audit = reverse("api_mcp_admin_audit")
    return audit[: -len("audit/")].rstrip("/")


def _urlconf_admin_surface():
    """(method, normalized-path) set from scraper.api.mcp_admin.urlpatterns
    composed with the mount prefix — the registered route shapes."""
    from scraper.api import mcp_admin

    prefix = _admin_mount_prefix()
    surface = set()
    for pattern in mcp_admin.urlpatterns:
        methods = pattern.callback.require_methods  # stamped in mcp_admin
        for method in methods:
            surface.add((method.upper(), prefix + normalize_route(str(pattern.pattern))))
    return surface


class TestAdminPlaneDecoupling(TestCase):
    """T1-T5 per plan §4 — the x-admin-plane marker is the control."""

    def test_T1_marked_ops_never_become_tools_or_drift(self):
        result = derive_partner_tools()
        marked_ids = {op_id for _path, _method, op_id in _marked_operations()}
        self.assertEqual(len(marked_ids), ADMIN_PLANE_OPERATION_COUNT)

        # Visible in the report — the skip is never silent.
        self.assertEqual(set(result["admin_plane_operations"]), marked_ids)

        # …and NOWHERE else: no row, no disposition, no drift entry.
        row_op_ids = {row["operation_id"] for row in result["rows"]}
        self.assertEqual(row_op_ids & marked_ids, set())
        self.assertEqual(
            set(result["dispositioned_operations"]) & marked_ids, set()
        )
        self.assertEqual(
            set(result["drift"]["spec_operations_without_route"]) & marked_ids,
            set(),
        )

    def test_T2_two_way_path_membership(self):
        document = _load_spec_document()
        spec_admin_paths = {
            path
            for path in (document.get("paths") or {})
            if path.startswith(ADMIN_PLANE_PREFIX)
        }
        marked_paths = {path for path, _method, _op in _marked_operations()}
        # Every admin path is fully marked, and every marked op sits under
        # the admin prefix — no stragglers on either side.
        self.assertEqual(spec_admin_paths, marked_paths)
        self.assertEqual(len(spec_admin_paths), ADMIN_PLANE_URLCONF_ROUTE_COUNT)

    def test_T3_urlconf_spec_equality(self):
        urlconf_surface = _urlconf_admin_surface()
        spec_surface = {
            (method.upper(), normalize_spec_path(path))
            for path, method, _op in _marked_operations()
        }
        self.assertEqual(len(urlconf_surface), ADMIN_PLANE_OPERATION_COUNT)
        self.assertEqual(urlconf_surface, spec_surface)

    def test_T4_tag_marker_equivalence(self):
        document = _load_spec_document()
        checked = 0
        for path_item in (document.get("paths") or {}).values():
            if not isinstance(path_item, dict):
                continue
            for method in ("get", "post", "patch", "put", "delete"):
                operation = path_item.get(method)
                if not (isinstance(operation, dict) and operation.get("operationId")):
                    continue
                checked += 1
                if operation.get("x-admin-plane"):
                    self.assertEqual(
                        operation.get("tags"),
                        ["mcp-admin"],
                        f"{operation['operationId']} marked but not tagged",
                    )
                else:
                    self.assertNotIn(
                        "mcp-admin",
                        operation.get("tags") or [],
                        f"{operation['operationId']} tagged but not marked",
                    )
        self.assertGreater(checked, ADMIN_PLANE_OPERATION_COUNT)

    def test_T5_snapshot_unchanged_by_admin_plane(self):
        """DELIBERATE DOUBLE-PIN of test_mcp_seed.py's snapshot assertions
        (consistency F13): a legitimate change to SNAPSHOT_PARTNER_TOOLS
        touches BOTH this file and test_mcp_seed.py — this suite exists so
        the coupling is named, not discovered."""
        result = derive_partner_tools()
        derived = {
            (row["name"], row["operation_id"], row["route"])
            for row in result["rows"]
        }
        snapshot = {
            (row["name"], row["operation_id"], row["route"])
            for row in SNAPSHOT_PARTNER_TOOLS
        }
        self.assertEqual(derived, snapshot)
        self.assertEqual(len(snapshot), 18)
