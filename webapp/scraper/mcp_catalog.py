"""MCP tool catalog — frozen snapshot + live derivation (W1).

Two data sets and one function:

- ``SNAPSHOT_PARTNER_TOOLS`` — the frozen 18-row literal (wave-84 grew it by
  normative table in scratch/mcp/plan_architecture.md §3.3 /
  plan_contract.md §6). Migration 0056 and ``seed_mcp_tools`` seed from THIS
  literal, never from urls.py/views — the urlconf import chain
  (views → tasks → celery) is too heavy/fragile at migrate time.
- ``DISPOSITIONS`` — the 4 written dispositions (binding decision 1): ONE
  shared data set echoed identically in plan_architecture.md §3.3's
  disposition table and the guardian ledger. Surfaces deliberately exposed
  WITHOUT a tool, each with its reason and MCP-native alternative.
- ``derive_partner_tools()`` — derives the same set mechanically from the
  LIVE ``scraper/api/urls.py`` route patterns + ``docs/specs/sync_api.yaml``
  operationIds (guardian D1: no hardcoded tool list can drift unnoticed).
  Imports the urlconf + yaml LAZILY, inside the function — this module must
  stay import-light so migrations can import the snapshot safely.

Descriptions below are hand-vetted and CLIENT-SAFE: derived from the spec's
own summary/description text, they name no internal endpoints, hosts, file
paths, or implementation details (D6 leak scan).
"""
import re

__all__ = [
    "APP_EXTRA_TOOLS",
    "DISPOSITIONS",
    "SNAPSHOT_PARTNER_TOOLS",
    "derive_partner_tools",
    "normalize_route",
    "normalize_spec_path",
]

SPEC_FILENAME = "sync_api.yaml"
API_PREFIX = "/api/v1"

# The MCP-layer cap recorded on the download tool's snapshot row (binding
# decision 2): safe-by-cap, not safe-by-off. The drift test fails if this
# marker is silently dropped.
DOWNLOAD_CAP_MARKER = (
    "5 MB hard byte cap at the MCP layer (streaming-abort); over-cap returns "
    "an error pointing at get_job_output paging"
)

# Frozen 18-row partner catalog (wave-84: + restart_job, the fix-flow
# surface). Route values are the Django urlconf patterns
# VERBATIM (the row↔urls.py anchor). All 18 seed enabled_by_default=True.
SNAPSHOT_PARTNER_TOOLS = (
    {
        "name": "check_site",
        "operation_id": "checkSite",
        "route": "check-site",
        "description": (
            "Check whether a site is already known to the platform and, if "
            "so, return its platform, content type, site name, and the "
            "sorted list of field names previously seen on it. Read-only; "
            "unknown sites get only known_site=false with no host details."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "discover_fields",
        "operation_id": "discoverFields",
        "route": "discover-fields",
        "description": (
            "Discover which fields can be extracted from a sample item page: "
            "renders the page in a browser and returns candidate field names "
            "plus a flat schema. Expensive — one browser render and one AI "
            "pass per call, up to about 45 seconds, under a strict per-key "
            "budget. Nothing is persisted and no job is created; an empty "
            "field list is a valid success."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "validate_schema",
        "operation_id": "validateSchema",
        "route": "validate-schema",
        "description": (
            "Validate a JSON Schema document and derive its field names and "
            "detected content type. A pure check with no side effects; "
            "invalid schemas return the full issue list rather than an error."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "list_extractors",
        "operation_id": "listExtractors",
        "route": "extractors",
        "description": (
            "List the extractor configurations visible to your key (one per "
            "site you have run jobs against), most recently updated first. "
            "Paginated; up to 100 per page."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "get_extractor",
        "operation_id": "getExtractor",
        "route": "extractors/<str:slug>",
        "description": (
            "Fetch one extractor's full configuration by its slug: schema "
            "fields, sample URL, content type, currency, and archive state."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "patch_extractor",
        "operation_id": "patchExtractor",
        "route": "extractors/<str:slug>",
        "description": (
            "Update the editable subset of an extractor's configuration: "
            "name, site type, sample URL, currency, input URLs, and field "
            "notes. Strict allowlist — any other field is rejected and "
            "nothing is applied. Mutating."
        ),
        "is_mutating": True,
        "enabled_by_default": True,
    },
    {
        "name": "archive_extractor",
        "operation_id": "archiveExtractor",
        "route": "extractors/<str:slug>/archive",
        "description": (
            "Soft-remove an extractor (idempotent). Archived extractors keep "
            "their configuration and history and can be restored with the "
            "unarchive tool. Mutating but reversible."
        ),
        "is_mutating": True,
        "enabled_by_default": True,
    },
    {
        "name": "unarchive_extractor",
        "operation_id": "unarchiveExtractor",
        "route": "extractors/<str:slug>/unarchive",
        "description": (
            "Restore a previously archived extractor (idempotent). Mutating "
            "but reversible."
        ),
        "is_mutating": True,
        "enabled_by_default": True,
    },
    {
        "name": "create_job",
        "operation_id": "createJob",
        "route": "jobs",
        "description": (
            "Create a scrape job from a sample item URL and return its id "
            "immediately; the job runs asynchronously and typically takes "
            "10-60 minutes — poll job status until terminal. Duplicate "
            "running jobs are refused; already-completed sites require an "
            "explicit force flag. If the site is reuse-ELIGIBLE (a prior "
            "passing scraper generation, or an identical config to the "
            "newest prior completed run) the create refuses with 422 "
            "reuse_consent_required until you choose: pass "
            "re_use_scraper_if_exists=true to reuse the existing "
            "baseline-tested scraper (a failed baseline falls back to a "
            "full build within the same job) or false to build fresh; "
            "non-eligible sites ignore the flag. Mutating and "
            "cost-incurring: confirm with the user before creating a job, "
            "never auto-fill callback secrets, and default force to false."
        ),
        "is_mutating": True,
        "enabled_by_default": True,
    },
    {
        "name": "list_jobs",
        "operation_id": "listJobs",
        "route": "jobs",
        "description": (
            "List the jobs owned by your key, newest first, with their "
            "current state and item counts. Paginated (up to 100 per page); "
            "optionally filtered by creation time."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "get_job_status",
        "operation_id": "getJobStatus",
        "route": "jobs/<int:job_id>",
        "description": (
            "Get one job's current state (in progress / ready / failed), its "
            "phase-by-phase progress, and which artifacts (sample, output, "
            "scraper code) are currently available. This is the polling "
            "endpoint — the request/response alternative to any stream."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "cancel_job",
        "operation_id": "cancelJob",
        "route": "jobs/<int:job_id>/cancel",
        "description": (
            "Cancel a running job; in-flight work is stopped and the job "
            "reports failed with failure code 'cancelled'. Idempotent — "
            "already-terminal jobs are reported, not re-cancelled. "
            "Destructive: confirm with the user first."
        ),
        "is_mutating": True,
        "enabled_by_default": True,
    },
    {
        "name": "get_job_callback",
        "operation_id": "getJobCallback",
        "route": "jobs/<int:job_id>/callback",
        "description": (
            "Read this job's callback registration and delivery health "
            "(attempt counts and disabled state), or null when no callback "
            "is registered."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "get_job_sample",
        "operation_id": "getJobSample",
        "route": "jobs/<int:job_id>/sample",
        "description": (
            "Fetch the job's sample extraction — up to 5 records produced "
            "while the extractor was being validated. Available mid-run "
            "before the full output exists, and often still retrievable for "
            "failed runs. Never paginated."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "get_job_output",
        "operation_id": "getJobOutput",
        "route": "jobs/<int:job_id>/output",
        "description": (
            "Fetch one window of the job's full scraped output, paginated "
            "over the item array (up to 200 records per page). Use this for "
            "interactive reading of large datasets."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "download_job_output",
        "operation_id": "downloadJobOutput",
        "route": "jobs/<int:job_id>/output/download",
        "description": (
            "Download the job's complete raw output file in one shot, "
            "byte-identical to what the scraper wrote. Capped at 5 MB by "
            "this service — larger downloads are aborted with an error "
            "pointing at the paginated output tool."
        ),
        "is_mutating": False,
        "enabled_by_default": True,  # binding decision 2: safe-by-cap
        "caps": DOWNLOAD_CAP_MARKER,
    },
    {
        "name": "get_job_scraper_code",
        "operation_id": "getJobScraperCode",
        "route": "jobs/<int:job_id>/scraper-code",
        "description": (
            "Fetch the Python scraper source this job produced, with its "
            "filename and size. Very large sources are truncated with a "
            "pointer to the paginated form."
        ),
        "is_mutating": False,
        "enabled_by_default": True,
    },
    {
        "name": "restart_job",
        "operation_id": "restartJob",
        "route": "jobs/<int:job_id>/restart",
        "description": (
            "Re-run a terminal job (completed, failed, or cancelled) as a "
            "new child job, optionally with fix instructions: notes, edited "
            "target fields, or a schema. The child inherits the parent's "
            "configuration and the parent stays untouched; how the restart "
            "is served is decided by the triage lane — a fix may re-project "
            "in seconds or rebuild, and the response and the new job row "
            "carry the lane. Mutating and cost-incurring: confirm with the "
            "user before restarting."
        ),
        "is_mutating": True,
        "enabled_by_default": True,
    },
)

# The optional app-surface extras (inventory §5a/§5b session-auth tools).
# Created ONLY with `seed_mcp_tools --extras`, always enabled_by_default=False.
# Five tools since wave-84: the restart_job extra was retired when the
# partner catalog grew its own restart_job (unique(name) collision).
# get_health / get_version are deliberately NOT among them: the version
# endpoint emits deploy markers and raw health adds nothing a client needs.
APP_EXTRA_TOOLS = (
    {
        "name": "get_job_logs",
        "operation_id": "",
        "route": "jobs/<int:job_id>/logs/",
        "description": (
            "Fetch a job's agent and session logs incrementally since a "
            "sequence number. Session-auth app surface; disabled by default."
        ),
        "is_mutating": False,
        "enabled_by_default": False,
        "source": "app",
    },
    {
        "name": "get_job_tool_calls",
        "operation_id": "",
        "route": "jobs/<int:job_id>/tool-calls/",
        "description": (
            "Agent tool-call trace for a job, optionally filtered per agent. "
            "Can be large — paginate client-side. Session-auth app surface; "
            "disabled by default."
        ),
        "is_mutating": False,
        "enabled_by_default": False,
        "source": "app",
    },
    {
        "name": "list_recent_jobs",
        "operation_id": "",
        "route": "intake/jobs/",
        "description": (
            "Team-wide recent-jobs library with owner roster and maintenance "
            "state. Session-auth app surface; disabled by default."
        ),
        "is_mutating": False,
        "enabled_by_default": False,
        "source": "app",
    },
    {
        "name": "update_job",
        "operation_id": "",
        "route": "jobs/<int:job_id>/update/",
        "description": (
            "Edit a job's mutable configuration — title, target fields, "
            "scope, notes. Mutating but reversible. Session-auth app "
            "surface; disabled by default."
        ),
        "is_mutating": True,
        "enabled_by_default": False,
        "source": "app",
    },
    # [wave-84] The app-surface restart_job extra is RETIRED: the partner
    # catalog now carries restart_job (derived from the restartJob
    # operationId) and McpTool.name is unique — a partner row of the
    # derived name cannot coexist with an app extra of the same name. The
    # partner tool is the superset (same core semantics, X-API-Key
    # surface); the web-UI restart route is untouched.
    {
        "name": "resolve_approval",
        "operation_id": "",
        "route": "jobs/<int:job_id>/resume/",
        "description": (
            "Answer a pending human-in-the-loop approval (decision plus "
            "feedback) to resume the pipeline. Requires surfacing the "
            "approval question first. Session-auth app surface; disabled by "
            "default."
        ),
        "is_mutating": True,
        "enabled_by_default": False,
        "source": "app",
    },
)

# The 4 written dispositions (binding decision 1 — contract §6). ONE shared
# data set: echoed identically in plan_architecture.md §3.3's disposition
# table and the guardian ledger. Every entry names its reason and the
# MCP-native alternative.
DISPOSITIONS = (
    {
        "tool_name": "delete_extractor",
        "operation_id": "deleteExtractor",
        "route": "",
        "reason": (
            "Spec-documented but deliberately unrouted: extractors have no "
            "partner DELETE — archive is the removal path and hard delete "
            "stays an admin action."
        ),
        "alternative": "archive_extractor",
    },
    {
        "tool_name": "update_job_callback",
        "operation_id": "updateJobCallback",
        "route": "jobs/<int:job_id>/callback",
        "reason": (
            "Routed but folded: callback PATCH is credential rotation plus "
            "an exfiltration-adjacent SSRF surface; the read half of the "
            "route is served by get_job_callback."
        ),
        "alternative": "get_job_callback",
    },
    {
        "tool_name": "create_ws_token",
        "operation_id": "createWsToken",
        "route": "ws-token",
        "reason": (
            "Streaming disposition: a single-use 300-second stream "
            "credential no tool can consume (the stream itself is "
            "dispositioned) and an unthrottled-mint abuse surface."
        ),
        "alternative": "get_job_status",
    },
    {
        "tool_name": "job_events",
        "operation_id": "jobEvents",
        "route": "jobs/<int:job_id>/events",
        "reason": (
            "Streaming disposition: event streaming does not map to MCP "
            "request/response, and the route sits behind a global "
            "concurrent-stream budget of one."
        ),
        "alternative": "get_job_status",
    },
)

# ── Derivation (guardian D1 — mechanical, no hardcoded tool list) ────────────

_CONVERTER_RE = re.compile(r"<(?:int|str|slug|uuid|path|pk):([A-Za-z_][A-Za-z0-9_]*)>")
_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")
_HTTP_METHODS = ("get", "post", "patch", "put", "delete")


def normalize_route(pattern: str) -> str:
    """urlconf shape → spec shape: strip converters, force a leading slash.

    ``jobs/<int:job_id>/cancel`` → ``/jobs/{job_id}/cancel``.
    """
    return "/" + _CONVERTER_RE.sub(r"{\1}", pattern).lstrip("/")


def normalize_spec_path(path: str) -> str:
    """Spec path → route-comparable shape: drop the /api/v1 mount prefix.

    ``/api/v1/jobs/{job_id}/cancel`` → ``/jobs/{job_id}/cancel``.
    """
    if path.startswith(API_PREFIX + "/"):
        path = path[len(API_PREFIX):]
    return path or "/"


def _snake_case(operation_id: str) -> str:
    """camelCase operationId → MCP tool name: getJobStatus → get_job_status."""
    return _CAMEL_RE.sub("_", operation_id).lower()


def _load_spec_document():
    # Lazy on purpose (views.py:_yaml_safe_load precedent): yaml + settings
    # only load when a derivation actually runs, never at module import.
    import yaml
    from django.conf import settings

    spec_path = settings.PROJECT_ROOT / "docs" / "specs" / SPEC_FILENAME
    with open(spec_path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _spec_operations(document):
    """Yield (path, method, operationId, summary, admin_plane) per operation.

    ``admin_plane`` is the operation-level ``x-admin-plane`` flag (the MCP
    admin management surface, /api/mcp/admin/* — plan §4 W3): marked
    operations are management endpoints, NEVER MCP tools.
    """
    for path, path_item in (document.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            operation = path_item.get(method)
            if isinstance(operation, dict) and operation.get("operationId"):
                yield (
                    path,
                    method,
                    operation["operationId"],
                    operation.get("summary") or "",
                    bool(operation.get("x-admin-plane")),
                )


def derive_partner_tools() -> dict:
    """Derive the partner catalog from LIVE sources and report dispositions.

    Rule (plan_django.md §2): every spec operation whose (normalized path,
    method) matches a live urlconf route becomes one catalog row with
    ``name = snake_case(operationId)`` and ``route`` = the Django pattern
    verbatim; DISPOSITIONS are applied as data. Dual-method routes (``jobs``,
    ``extractors/{slug}``) legitimately yield read+write rows; the callback
    route yields its GET half only (the PATCH half is a disposition).

    Returns a report dict::

        {"rows": [{name, operation_id, route, method, spec_summary}],
         "dispositioned_operations": [operationId, ...],
         "dispositioned_routes": [route, ...],
         "admin_plane_operations": [operationId, ...],
         "drift": {"spec_operations_without_route": [...],
                   "routes_without_rows": [...]}}

    Identity fields only — the vetted presentation fields (description,
    is_mutating, enabled_by_default, caps) live on the SNAPSHOT, which the
    CI test pins against this derivation.

    Operations marked ``x-admin-plane`` in the spec (the /api/mcp/admin/*
    management surface) are skipped BEFORE disposition and route matching
    and collected into ``admin_plane_operations`` — visible, never silent.
    They are excluded from both drift lists by construction: they are not
    partner API and can never seed an MCP tool.
    """
    # Lazy imports: the urlconf pulls views → tasks → celery; tests and the
    # seed command pay it, migrations never do.
    from scraper.api import urls as partner_urls

    live_routes = [str(p.pattern) for p in partner_urls.urlpatterns]
    routes_by_shape = {normalize_route(r): r for r in live_routes}

    dispositioned_operations = {d["operation_id"] for d in DISPOSITIONS}
    dispositioned_route_names = {d["route"] for d in DISPOSITIONS if d["route"]}

    rows = []
    skipped_operations = []
    unrouted_operations = []
    admin_plane_operations = []
    covered_routes = set()
    for path, method, operation_id, summary, admin_plane in _spec_operations(
        _load_spec_document()
    ):
        if admin_plane:
            admin_plane_operations.append(operation_id)
            continue
        if operation_id in dispositioned_operations:
            skipped_operations.append(operation_id)
            continue
        route = routes_by_shape.get(normalize_spec_path(path))
        if route is None:
            unrouted_operations.append(operation_id)
            continue
        rows.append(
            {
                "name": _snake_case(operation_id),
                "operation_id": operation_id,
                "route": route,
                "method": method.upper(),
                "spec_summary": summary,
            }
        )
        covered_routes.add(route)

    routes_without_rows = [
        route
        for route in live_routes
        if route not in covered_routes and route not in dispositioned_route_names
    ]
    # Routes named by an operation-level disposition (e.g. the callback PATCH
    # fold) are still covered by their read half — only genuinely
    # tool-less routes count as "dispositioned routes".
    effective_dispositioned_routes = sorted(
        dispositioned_route_names - covered_routes
    )

    return {
        "rows": sorted(rows, key=lambda r: r["name"]),
        "dispositioned_operations": sorted(skipped_operations),
        "dispositioned_routes": effective_dispositioned_routes,
        "admin_plane_operations": sorted(admin_plane_operations),
        "drift": {
            "spec_operations_without_route": sorted(set(unrouted_operations)),
            "routes_without_rows": sorted(routes_without_rows),
        },
    }
