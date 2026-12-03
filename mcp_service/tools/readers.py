"""Read tools (10) — job reads + artifacts + the intake helpers (arch §3.3).

Every description below is hand-vetted client-safe text (D6): it names no
internal endpoint, host, path, header, or implementation detail, and no
4+ digit numbers (port-shaped).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .. import config
from ..upstream import DISCOVER_FIELDS_TIMEOUT_S, UpstreamClient
from . import call_upstream, download_upstream, tool_decorator


def register(
    server: FastMCP, upstream: UpstreamClient, meta: dict[str, dict[str, Any]]
) -> None:
    @tool_decorator(server, meta, name="check_site", mutating=False)
    async def check_site(url: str) -> dict:
        """Check whether a site is already known to the platform and, if so,
        return its platform, content type, site name, and the sorted list of
        field names previously seen on it. Read-only; unknown sites get only
        known_site=false with no host details."""
        return await call_upstream(
            upstream, "POST", "/api/v1/check-site", json_body={"url": url}
        )

    @tool_decorator(server, meta, name="validate_schema", mutating=False)
    async def validate_schema(
        schema: dict | None = None, schema_text: str | None = None
    ) -> dict:
        """Validate a JSON Schema document and derive its field names and
        detected content type. A pure check with no side effects; invalid
        schemas return the full issue list rather than an error. Pass either
        the parsed schema object or the schema serialized as a JSON string —
        exactly one of the two."""
        body: dict[str, Any] = {}
        if schema is not None:
            body["schema"] = schema
        if schema_text is not None:
            body["schema_text"] = schema_text
        return await call_upstream(
            upstream, "POST", "/api/v1/validate-schema", json_body=body
        )

    @tool_decorator(
        server, meta, name="discover_fields", mutating=False, cost_hint="high"
    )
    async def discover_fields(url: str) -> dict:
        """Discover which fields can be extracted from a sample item page:
        renders the page in a browser and returns candidate field names plus
        a flat schema. Expensive — one browser render and one AI pass per
        call, up to about 45 seconds, under a strict per-key budget. Nothing
        is persisted and no job is created; an empty field list is a valid
        success."""
        return await call_upstream(
            upstream,
            "POST",
            "/api/v1/discover-fields",
            json_body={"url": url},
            timeout_s=DISCOVER_FIELDS_TIMEOUT_S,
        )

    @tool_decorator(server, meta, name="list_jobs", mutating=False)
    async def list_jobs(
        page: int = 1,
        page_size: int = 20,
        created_since: str | None = None,
        all_users: bool = False,
    ) -> dict:
        """List the jobs owned by your key, newest first, with their current
        state and item counts. Paginated (up to 100 per page); optionally
        filtered by creation time. Set all_users to true to include jobs
        from every user — requires an admin-read key; other keys are
        refused."""
        params: dict[str, Any] = {
            "page": page,
            "page_size": min(int(page_size), config.settings.list_page_size_cap),
        }
        if created_since is not None:
            params["created_since"] = created_since
        if all_users:
            params["all_users"] = "true"
        return await call_upstream(upstream, "GET", "/api/v1/jobs", params=params)

    @tool_decorator(server, meta, name="get_job_status", mutating=False)
    async def get_job_status(job_id: int, all_users: bool = False) -> dict:
        """Get one job's current state (in progress / ready / failed), its
        phase-by-phase progress, and which artifacts (sample, output,
        scraper code) are currently available. This is the polling tool —
        the request/response alternative to any stream. Set all_users to
        true to read a job from every user — requires an admin-read key;
        other keys are refused."""
        params = {"all_users": "true"} if all_users else None
        return await call_upstream(
            upstream, "GET", f"/api/v1/jobs/{job_id}", params=params
        )

    @tool_decorator(server, meta, name="get_job_callback", mutating=False)
    async def get_job_callback(job_id: int, all_users: bool = False) -> dict:
        """Read this job's callback registration and delivery health (attempt
        counts and disabled state), or null when no callback is registered.
        Set all_users to true to read a job from every user — requires an
        admin-read key; other keys are refused."""
        params = {"all_users": "true"} if all_users else None
        return await call_upstream(
            upstream, "GET", f"/api/v1/jobs/{job_id}/callback", params=params
        )

    @tool_decorator(server, meta, name="get_job_sample", mutating=False)
    async def get_job_sample(job_id: int, all_users: bool = False) -> dict:
        """Fetch the job's sample extraction — up to 5 records produced while
        the extractor was being validated. Available mid-run before the full
        output exists, and often still retrievable for failed runs. Never
        paginated. Set all_users to true to read a job from every user —
        requires an admin-read key; other keys are refused."""
        params = {"all_users": "true"} if all_users else None
        return await call_upstream(
            upstream, "GET", f"/api/v1/jobs/{job_id}/sample", params=params
        )

    @tool_decorator(server, meta, name="get_job_output", mutating=False)
    async def get_job_output(
        job_id: int, page: int = 1, page_size: int = 100, all_users: bool = False
    ) -> dict:
        """Fetch one window of the job's full scraped output, paginated over
        the item array (up to 200 records per page). Use this for interactive
        reading of large datasets. Set all_users to true to read a job from
        every user — requires an admin-read key; other keys are refused."""
        params: dict[str, Any] = {
            "page": page,
            "page_size": min(int(page_size), config.settings.output_page_size_cap),
        }
        if all_users:
            params["all_users"] = "true"
        return await call_upstream(
            upstream, "GET", f"/api/v1/jobs/{job_id}/output", params=params
        )

    @tool_decorator(
        server, meta, name="download_job_output", mutating=False, cost_hint="high"
    )
    async def download_job_output(job_id: int, all_users: bool = False) -> dict:
        """Download the job's complete raw output file in one shot,
        byte-identical to what the scraper wrote. Capped at 5 MB by this
        service — larger downloads are aborted with an error pointing at the
        paginated output tool. Set all_users to true to read a job from
        every user — requires an admin-read key; other keys are refused."""
        return await download_upstream(
            upstream,
            f"/api/v1/jobs/{job_id}/output/download",
            params={"all_users": "true"} if all_users else None,
        )

    @tool_decorator(server, meta, name="get_job_scraper_code", mutating=False)
    async def get_job_scraper_code(
        job_id: int, format: str = "json", all_users: bool = False
    ) -> dict:
        """Fetch the Python scraper source this job produced, with its
        filename and size. Very large sources are truncated with a pointer
        to the paginated form. Set all_users to true to read a job from
        every user — requires an admin-read key; other keys are refused."""
        params: dict[str, Any] = {"format": format}
        if all_users:
            params["all_users"] = "true"
        body = await call_upstream(
            upstream,
            "GET",
            f"/api/v1/jobs/{job_id}/scraper-code",
            params=params,
        )
        return _truncate_code(body, config.settings.scraper_code_cap_bytes)


def _truncate_code(body: dict[str, Any], cap: int) -> dict[str, Any]:
    """Byte-cap the code string past ``cap`` with an explicit truncation
    marker; ``size_bytes`` keeps the TRUE length so clients know what was
    cut (arch §3.3 row 16)."""
    code = body.get("code")
    if not isinstance(code, str):
        return body
    encoded = code.encode("utf-8")
    if len(encoded) <= cap:
        return body
    return {
        **body,
        "code": encoded[:cap].decode("utf-8", errors="ignore"),
        "size_bytes": len(encoded),
        "truncated": True,
        "truncated_at_bytes": cap,
    }
