"""Writer tools (3) — create + cancel + restart [wave-84 fix-flow,
repaired service-side in wave-86] (arch §3.3).

``create_job`` is the job-spawning surface: its description mandates
explicit user confirmation, ``force`` defaults to false, and there is NO
callback-secret parameter — credential mutation is never auto-filled or
proxied. ``cancel_job`` is the one destructive-hint tool.
"""

from __future__ import annotations

from typing import Any

from fastmcp import Context, FastMCP
from mcp.types import (
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
)

from ..upstream import UpstreamClient, UpstreamHttpError
from . import call_upstream, tool_decorator

# [wave-94 consent guard; w94b] BASE-SPEC elicitation schema. The original
# build used the SEP-1330 titled-options shape (oneOf of const+title, the
# same shape FastMCP's dict shorthand generates) — prod live-validation
# 2026-12-14 caught Claude Code's client rejecting it: its elicitation
# validator only accepts BASE-spec primitive properties (type+enum), so
# the oneOf union failed schema validation BEFORE any user prompt. The
# option explanations therefore live in the elicitation MESSAGE, and the
# property is a plain string enum every conforming client accepts.
_REUSE_SCHEMA = {
    "type": "object",
    "properties": {
        "reuse_scraper": {
            "type": "string",
            "enum": ["reuse", "fresh"],
            "description": (
                "reuse = reuse the existing scraper (baseline-tested; a "
                "failed baseline falls back to a full build in the same "
                "job). fresh = build fresh (full pipeline)."
            ),
        }
    },
    "required": ["reuse_scraper"],
}

_REUSE_MESSAGE_SUFFIX = (
    " Choose reuse = reuse the existing scraper (baseline-tested; a failed "
    "baseline falls back to a full build in the same job) or fresh = build "
    "fresh (full pipeline)."
)

_NOT_CREATED = {
    "status": "not_created",
    "reason": "user declined the reuse prompt",
}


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
        re_use_scraper_if_exists: bool | None = None,
        title: str | None = None,
        callback_url: str | None = None,
        # FastMCP injects the request Context and EXCLUDES it from the tool
        # input schema (recon-C5 live-verified); the None default only
        # satisfies Python's default-after-default signature rule — the
        # framework always supplies the real Context at call time.
        ctx: Context = None,
    ) -> dict:
        """Create a scrape job from a sample item URL and return its id
        immediately; the job runs asynchronously and typically takes 10-60
        minutes — poll job status until terminal. Duplicate running jobs are
        refused; already-completed sites require an explicit force flag.
        If the upstream says the site already has a passing scraper, the
        tool ASKS the user via elicitation (guard) and translates the answer
        into re_use_scraper_if_exists; callers that cannot elicit pass
        re_use_scraper_if_exists directly, which skips the guard entirely.
        Never guess. Mutating and cost-incurring: confirm with the user
        before creating a job, never auto-fill callback secrets, and default
        force to false."""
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
            ("re_use_scraper_if_exists", re_use_scraper_if_exists),
            ("title", title),
            ("callback_url", callback_url),
        ):
            if value is not None:
                body[key] = value
        if re_use_scraper_if_exists is not None:
            # [v4 E1.1] flag present → guard skipped entirely: one round, v3
            # API semantics (true → reuse, false → full, non-eligible → moot).
            return await call_upstream(
                upstream, "POST", "/api/v1/jobs", json_body=body
            )
        if ctx.input_responses is None:
            # [v4 E1.2] round 1: upstream-first — the 422 IS the eligibility
            # authority (django owns the consent gate; no MCP-side
            # re-implementation, no new endpoint). The upstream create is
            # refused BEFORE row creation — the same no-orphan invariant as
            # the UI 409 / API 422.
            try:
                return await call_upstream(
                    upstream, "POST", "/api/v1/jobs", json_body=body
                )
            except UpstreamHttpError as exc:
                envelope = getattr(exc, "body", None) or {}
                if envelope.get("code") != "reuse_consent_required":
                    raise  # every other code re-raises unchanged (v3 behavior)
                return InputRequiredResult(
                    result_type="input_required",
                    input_requests={
                        "reuse_scraper": ElicitRequest(
                            method="elicitation/create",
                            params=ElicitRequestFormParams(
                                message=(
                                    str(envelope.get("message") or "")
                                    + _REUSE_MESSAGE_SUFFIX
                                ),
                                requested_schema=_REUSE_SCHEMA,
                            ),
                        )
                    },
                )
        # [v4 E1.3] re-round: the answer is already attached — go straight
        # to it. The refused flag-less create is NOT re-fired, so a declined
        # answer makes NO second upstream call (nothing to decline against:
        # the create was already refused) and an accepted one makes exactly
        # ONE flag-bearing call; the binding round counts live in
        # tests/test_wave94_reuse_guard.py (27a/27a-decline).
        answer = ctx.input_responses.get("reuse_scraper")
        # [R17 minor 1] a mapping LACKING the key (pathological client) is
        # treated as a decline — honest not_created, never a KeyError →
        # tool error.
        # [v4 E1.3] always check action before content (decline/cancel
        # carry no content).
        if answer is None or getattr(answer, "action", "") != "accept":
            return dict(_NOT_CREATED)  # NO upstream call
        choice = (getattr(answer, "content", None) or {}).get("reuse_scraper")
        body["re_use_scraper_if_exists"] = (choice == "reuse")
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
