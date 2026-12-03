"""The 17 hand-wrapped partner tools (arch §3.3 — the NORMATIVE catalog).

``CATALOG_META`` is the service-side registry of what is served: name ->
``{"mutating": bool, "cost_hint": str}``. It feeds ``/internal/catalog``
(arch §3.4 reconciliation), the visibility layers (D3), and the D1
derivation test's served-side anchor.

``DISPOSITIONED_OPERATION_IDS`` is the service-side echo of the ONE shared
disposition data set (binding decision 1 — identical to
``webapp/scraper/mcp_catalog.DISPOSITIONS`` and arch §3.3's table): the
spec operationIds that deliberately get NO tool. The D1 test derives the
expected catalog from spec+urlconf MINUS this set.

Descriptions are hand-vetted and CLIENT-SAFE (D6): derived from the spec's
own summary language, they name no internal endpoints, hosts, paths,
headers, or implementation details.

LOG DISCIPLINE: no logger calls anywhere in this package — tools handle the
upstream key on every call (fastmcp.server.dependencies.get_access_token).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..upstream import UpstreamClient
from ..visibility import enabled_tools_check

__all__ = ["CATALOG_META", "DISPOSITIONED_OPERATION_IDS", "register_tools"]

# The 4 written dispositions (contract §6, binding decision 1):
#   deleteExtractor   — spec-documented, deliberately unrouted (archive is
#                       the removal path)
#   updateJobCallback — callback PATCH folded into get_job_callback
#                       (credential mutation + exfil-adjacent SSRF)
#   createWsToken     — single-use stream credential no tool can consume
#   jobEvents         — streaming does not map to MCP request/response
DISPOSITIONED_OPERATION_IDS = frozenset(
    {
        "deleteExtractor",
        "updateJobCallback",
        "createWsToken",
        "jobEvents",
    }
)

# The served catalog, STATIC by design (arch §3.4: "compiled into the
# service (hand-wrapped tools)"). Declared here — NOT filled as a
# registration side effect — so every consumer (introspection fixtures,
# /internal/catalog, the visibility layers, the D1 test) sees the full set
# at import time regardless of assembly order. ``register_tools``
# cross-checks every decorator call against this table and fails loud on
# drift; the D1 derivation test pins it against spec+urlconf.
CATALOG_META: dict[str, dict[str, Any]] = {
    "archive_extractor": {"mutating": True, "cost_hint": "low"},
    "cancel_job": {"mutating": True, "cost_hint": "low"},
    "check_site": {"mutating": False, "cost_hint": "low"},
    "create_job": {"mutating": True, "cost_hint": "high"},
    "discover_fields": {"mutating": False, "cost_hint": "high"},
    "download_job_output": {"mutating": False, "cost_hint": "high"},
    "get_extractor": {"mutating": False, "cost_hint": "low"},
    "get_job_callback": {"mutating": False, "cost_hint": "low"},
    "get_job_output": {"mutating": False, "cost_hint": "low"},
    "get_job_sample": {"mutating": False, "cost_hint": "low"},
    "get_job_scraper_code": {"mutating": False, "cost_hint": "low"},
    "get_job_status": {"mutating": False, "cost_hint": "low"},
    "list_extractors": {"mutating": False, "cost_hint": "low"},
    "list_jobs": {"mutating": False, "cost_hint": "low"},
    "patch_extractor": {"mutating": True, "cost_hint": "low"},
    "restart_job": {"mutating": True, "cost_hint": "high"},
    "unarchive_extractor": {"mutating": True, "cost_hint": "low"},
    "validate_schema": {"mutating": False, "cost_hint": "low"},
}


def register_tools(
    server: FastMCP, *, upstream: UpstreamClient | None = None
) -> UpstreamClient:
    """Register all 18 tools on ``server``; returns the upstream client in
    use (constructed from config when not injected — tests inject a
    transport-backed one). Every registration is validated against the
    static CATALOG_META table — a decorator/meta mismatch is an assembly
    error, never a silent catalog drift."""
    if upstream is None:
        upstream = UpstreamClient(base_url=_config().django_base_url)

    from . import extractors, readers, writers

    readers.register(server, upstream, CATALOG_META)
    extractors.register(server, upstream, CATALOG_META)
    writers.register(server, upstream, CATALOG_META)

    missing = set(CATALOG_META) - _registered_names
    if missing:
        raise RuntimeError(
            f"catalog drift at registration: declared but never registered: "
            f"{sorted(missing)}"
        )
    return upstream


def _config():
    from .. import config

    return config.settings


async def call_upstream(
    upstream: UpstreamClient,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Shared tool body: resolve the per-request upstream key from the
    introspected token (contract §4 — forwarded as X-API-Key, never logged,
    never in a result) and run one partner call."""
    from fastmcp.exceptions import ToolError
    from fastmcp.server.dependencies import get_access_token

    token = get_access_token()
    claims = (getattr(token, "claims", None) or {}) if token is not None else {}
    api_key = claims.get("upstream_api_key")
    if not isinstance(api_key, str) or not api_key:
        # Unreachable post-auth in the HTTP deployment; refuse closed anyway.
        raise ToolError("upstream credentials unavailable for this request")
    return await upstream.request(
        method, path, api_key=api_key, params=params, json_body=json_body, timeout_s=timeout_s
    )


async def download_upstream(
    upstream: UpstreamClient,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Same as call_upstream but through the byte-capped streaming path."""
    from fastmcp.exceptions import ToolError
    from fastmcp.server.dependencies import get_access_token

    token = get_access_token()
    claims = (getattr(token, "claims", None) or {}) if token is not None else {}
    api_key = claims.get("upstream_api_key")
    if not isinstance(api_key, str) or not api_key:
        raise ToolError("upstream credentials unavailable for this request")
    return await upstream.download_json(
        path, api_key=api_key, params=params, timeout_s=timeout_s
    )


def _annotations(*, mutating: bool, destructive: bool) -> dict[str, bool]:
    return {"readOnlyHint": not mutating, "destructiveHint": destructive}


# Names actually handed to the server (assembly-completeness check).
_registered_names: set[str] = set()


def tool_decorator(
    server: FastMCP,
    meta: dict[str, dict[str, Any]],
    *,
    name: str,
    mutating: bool,
    cost_hint: str = "low",
    destructive: bool = False,
):
    """Register one tool: component auth= (visibility) + explicit hints,
    validated against the static CATALOG_META row. Every tool gets BOTH
    hints explicitly — the MCP default for an omitted destructiveHint is
    true, which would mislabel the reversible mutators."""

    declared = meta.get(name)
    row = {"mutating": mutating, "cost_hint": cost_hint}
    if declared != row:
        raise RuntimeError(
            f"catalog drift at registration: {name!r} declares {declared!r} "
            f"but the tool is registered as {row!r}"
        )

    def deco(fn):
        server.tool(
            name=name,
            annotations=_annotations(
                mutating=mutating, destructive=destructive
            ),
            auth=enabled_tools_check,
        )(fn)
        _registered_names.add(name)
        return fn

    return deco
