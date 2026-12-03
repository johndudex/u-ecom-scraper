"""D1 — the served catalog is DERIVED from live sources, never hardcoded.

The expected tool set is computed at run time from the container's read-only
mounts (``/spec/sync_api.yaml`` + ``/urls.py``, verified present in compose):
every spec operation whose normalized (path, method) matches a live urlconf
route becomes one tool named ``snake_case(operationId)``, minus the shared
DISPOSITIONS set (binding decision 1). That derivation is asserted equal to

  (a) the tools registered on the real server instance, and
  (b) the live container's ``/internal/catalog`` output (secret-gated),

and to exactly 17 (the frozen count from contract §6). No hardcoded name
list appears in this file — only the 4 dispositioned operationIds, imported
from the service-side echo of the shared disposition data set.
"""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import yaml

from mcp_service.tests.helpers import LIVE_BASE_URL, seam_secret

SPEC_PATH = Path("/spec/sync_api.yaml")
URLS_PATH = Path("/urls.py")

API_PREFIX = "/api/v1"
_HTTP_METHODS = ("get", "post", "patch", "put", "delete")
_CONVERTER_RE = re.compile(r"<(?:int|str|slug|uuid|path|pk):([A-Za-z_][A-Za-z0-9_]*)>")
_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")
_PATH_RE = re.compile(r'\bpath\(\s*"([^"]+)"')


def _snake_case(operation_id: str) -> str:
    return _CAMEL_RE.sub("_", operation_id).lower()


def _normalize_route(pattern: str) -> str:
    """urlconf shape -> spec shape: ``jobs/<int:job_id>`` -> ``/jobs/{job_id}``."""
    return "/" + _CONVERTER_RE.sub(r"{\1}", pattern).lstrip("/")


def _normalize_spec_path(path: str) -> str:
    if path.startswith(API_PREFIX + "/"):
        path = path[len(API_PREFIX) :]
    return path or "/"


def _live_route_shapes() -> set[str]:
    source = URLS_PATH.read_text(encoding="utf-8")
    return {_normalize_route(p) for p in _PATH_RE.findall(source)}


def derive_expected_tool_names() -> set[str]:
    """spec + urlconf - DISPOSITIONS -> the tool-name set (the D1 rule)."""
    from mcp_service.tools import DISPOSITIONED_OPERATION_IDS

    document = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    route_shapes = _live_route_shapes()

    names: set[str] = set()
    unrouted: list[str] = []
    for path, path_item in (document.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict) or not operation.get("operationId"):
                continue
            operation_id = operation["operationId"]
            if operation_id in DISPOSITIONED_OPERATION_IDS:
                continue
            # [repair 2026-11-29, mcp-skills W2 — PRE-EXISTING break, not a
            # skills supersession] cd06801 added the 13 x-admin-plane
            # management operations to the spec and decoupled the django-side
            # derivation (webapp/scraper/mcp_catalog.py) but never this
            # service-side twin; no service suite ran between that wave and
            # this one, so the mount-derived derivation started failing the
            # moment any rebuild ran it. Same idiom as the django side:
            # admin-plane operations are management endpoints, NEVER tools.
            if operation.get("x-admin-plane"):
                continue
            if _normalize_spec_path(path) not in route_shapes:
                unrouted.append(operation_id)
                continue
            names.add(_snake_case(operation_id))

    assert not unrouted, (
        f"D1 drift: spec operations with no live route (would silently "
        f"shrink the catalog): {sorted(unrouted)}"
    )
    return names


def test_mounts_are_present_in_container() -> None:
    # The derivation is only honest if it reads the REAL live sources.
    assert SPEC_PATH.is_file(), "compose must mount docs/specs at /spec (ro)"
    assert URLS_PATH.is_file(), "compose must mount scraper/api/urls.py at /urls.py (ro)"


async def test_derived_catalog_equals_registered_tools() -> None:
    from mcp_service import app as app_module
    from mcp_service.tests.helpers import list_registered_tools
    from mcp_service.tools import CATALOG_META

    expected = derive_expected_tool_names()
    served = {t.name for t in await list_registered_tools(app_module.mcp)}
    assert served == expected, (
        f"served catalog drifted from spec+urlconf derivation: "
        f"missing={sorted(expected - served)} extra={sorted(served - expected)}"
    )
    assert len(served) == 18  # frozen count (contract §6; 17+restart_job wave-86 repair)
    assert set(CATALOG_META) == expected


async def test_derived_catalog_equals_internal_catalog_endpoint() -> None:
    from mcp_service.tools import CATALOG_META

    expected = derive_expected_tool_names()
    async with httpx.AsyncClient(base_url=LIVE_BASE_URL, timeout=15.0) as client:
        resp = await client.get(
            "/internal/catalog", headers={"X-MCP-Service-Secret": seam_secret()}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"tools"}
    entries = body["tools"]
    assert {t["name"] for t in entries} == expected
    assert len(entries) == 18  # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18: restart_job (W84 fix-flow) repaired service-side.
    for entry in entries:
        # Reconciliation shape (arch §3.4): exactly these keys, nothing richer.
        assert set(entry) == {"name", "mutating", "cost_hint"}
        assert isinstance(entry["mutating"], bool)
        assert isinstance(entry["cost_hint"], str) and entry["cost_hint"]
    by_name = {t["name"]: t for t in entries}
    for name, meta in CATALOG_META.items():
        assert by_name[name]["mutating"] is meta["mutating"]
