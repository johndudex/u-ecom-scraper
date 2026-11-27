"""Writer tools (2) — job creation and cancellation (arch §3.3).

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
