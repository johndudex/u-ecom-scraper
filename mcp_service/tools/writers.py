"""Writer tools (3) — create + cancel + restart [wave-84 fix-flow,
repaired service-side in wave-86] (arch §3.3).

``create_job`` is the job-spawning surface: its description mandates
explicit user confirmation, ``force`` defaults to false, and there is NO
callback-secret parameter — credential mutation is never auto-filled or
proxied. ``cancel_job`` is the one destructive-hint tool.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..upstream import UpstreamClient
from . import call_upstream, tool_decorator


def register(
    server: FastMCP, upstream: UpstreamClient, meta: dict[str, dict[str, Any]]
) -> None:
    @tool_decorator(
        server, meta, name="create_job", mutating=True, cost_hint="high"
    )
    async def create_job(
        url: str,
        input_mode: str,
        content_type: str = "product",
        item_urls: list[str] | None = None,
        listing_urls: list[str] | None = None,
        search_keywords: str | None = None,
        search_url: str | None = None,
        target_fields: list[str] | None = None,
        schema_text: str | None = None,
        field_instructions: dict[str, str] | None = None,
        scope: str = "all",
        scope_value: str | None = None,
        notes: str | None = None,
        dagster_enabled: bool = False,
        force: bool = False,
        title: str | None = None,
        callback_url: str | None = None,
    ) -> dict:
        """Create a scrape job from a sample item URL and return its id
        immediately; the job runs asynchronously and typically takes 10-60
        minutes — poll job status until terminal. Duplicate running jobs are
        refused; already-completed sites require an explicit force flag.
        Mutating and cost-incurring: confirm with the user before creating a
        job, never auto-fill callback secrets, and default force to false."""
        body: dict[str, Any] = {
            "url": url,
            "input_mode": input_mode,
            "content_type": content_type,
            "scope": scope,
            "force": force,
        }
        for key, value in (
            ("item_urls", item_urls),
            ("listing_urls", listing_urls),
            ("search_keywords", search_keywords),
            ("search_url", search_url),
            ("target_fields", target_fields),
            ("schema_text", schema_text),
            ("field_instructions", field_instructions),
            ("scope_value", scope_value),
            ("notes", notes),
            ("dagster_enabled", dagster_enabled if dagster_enabled else None),
            ("title", title),
            ("callback_url", callback_url),
        ):
            if value is not None:
                body[key] = value
        return await call_upstream(
            upstream, "POST", "/api/v1/jobs", json_body=body
        )

    @tool_decorator(
        server, meta, name="cancel_job", mutating=True, destructive=True
    )
    async def cancel_job(job_id: int) -> dict:
        """Cancel a running job; in-flight work is stopped and the job
        reports failed with failure code 'cancelled'. Idempotent —
        already-terminal jobs are reported, not re-cancelled. Destructive:
        confirm with the user first."""
        return await call_upstream(
            upstream, "POST", f"/api/v1/jobs/{job_id}/cancel"
        )

    # [wave-86 repair — pre-existing W84 gap, recorded in the guardian
    # ledger W86-12/13: the partner restart endpoint + django catalog row
    # landed in wave-84 but this service-side tool never did, so the
    # service-side D1 derivation (spec+urlconf − dispositions) failed and
    # /mcp/docs/ advertised a tool the server did not serve.]
    @tool_decorator(
        server, meta, name="restart_job", mutating=True, cost_hint="high"
    )
    async def restart_job(
        job_id: int,
        notes: str | None = None,
        prompt: str | None = None,
        target_fields: list[str] | None = None,
        schema_text: str | None = None,
        field_notes: str | None = None,
        search_criteria: str | None = None,
        search_url: str | None = None,
        scope: str | None = None,
        scope_value: str | None = None,
        force_full: bool = False,
        dagster_enabled: bool | None = None,
    ) -> dict:
        """Re-run a terminal job (completed, failed, or cancelled) as a
        new child job, optionally with fix instructions: notes, edited
        target fields, or a schema. The child inherits the parent's
        configuration and the parent stays untouched; how the restart is
        served is decided by the triage lane — a fix may re-project in
        seconds or rebuild, and the response and the new job row carry
        the lane. Mutating and cost-incurring: confirm with the user
        before restarting."""
        body: dict[str, Any] = {}
        for key, value in (
            ("notes", notes),
            ("prompt", prompt),
            ("target_fields", target_fields),
            ("schema_text", schema_text),
            ("field_notes", field_notes),
            ("search_criteria", search_criteria),
            ("search_url", search_url),
            ("scope", scope),
            ("scope_value", scope_value),
            ("force_full", force_full or None),
            ("dagster_enabled", dagster_enabled),
        ):
            if value is not None:
                body[key] = value
        return await call_upstream(
            upstream, "POST", f"/api/v1/jobs/{job_id}/restart", json_body=body
        )
