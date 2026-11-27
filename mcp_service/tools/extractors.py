"""Extractor tools (5) — the extractor resource surface (arch §3.3).

``patch_extractor`` is the strict-allowlist mutator (destructiveHint stays
false — reversible); archive/unarchive are the reversible removal path.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..upstream import UpstreamClient
from . import call_upstream, tool_decorator


def register(
    server: FastMCP, upstream: UpstreamClient, meta: dict[str, dict[str, Any]]
) -> None:
    from .. import config

    @tool_decorator(server, meta, name="list_extractors", mutating=False)
    async def list_extractors(page: int = 1, page_size: int = 20) -> dict:
        """List the extractor configurations visible to your key (one per
        site you have run jobs against), most recently updated first.
        Paginated; up to 100 per page."""
        return await call_upstream(
            upstream,
            "GET",
            "/api/v1/extractors",
            params={
                "page": page,
                "page_size": min(int(page_size), config.settings.list_page_size_cap),
            },
        )

    @tool_decorator(server, meta, name="get_extractor", mutating=False)
    async def get_extractor(slug: str) -> dict:
        """Fetch one extractor's full configuration by its slug: schema
        fields, sample URL, content type, currency, and archive state."""
        return await call_upstream(upstream, "GET", f"/api/v1/extractors/{slug}")

    @tool_decorator(server, meta, name="patch_extractor", mutating=True)
    async def patch_extractor(
        slug: str,
        name: str | None = None,
        site_type: str | None = None,
        sample_url: str | None = None,
        currency: str | None = None,
        input_urls: list[str] | None = None,
        field_notes: dict[str, str] | None = None,
    ) -> dict:
        """Update the editable subset of an extractor's configuration: name,
        site type, sample URL, currency, input URLs, and field notes.
        Strict allowlist — any other field is rejected and nothing is
        applied. Mutating."""
        body: dict[str, Any] = {}
        for key, value in (
            ("name", name),
            ("site_type", site_type),
            ("sample_url", sample_url),
            ("currency", currency),
            ("input_urls", input_urls),
            ("field_notes", field_notes),
        ):
            if value is not None:
                body[key] = value
        return await call_upstream(
            upstream, "PATCH", f"/api/v1/extractors/{slug}", json_body=body
        )

    @tool_decorator(server, meta, name="archive_extractor", mutating=True)
    async def archive_extractor(slug: str) -> dict:
        """Soft-remove an extractor (idempotent). Archived extractors keep
        their configuration and history and can be restored with the
        unarchive tool. Mutating but reversible."""
        return await call_upstream(
            upstream, "POST", f"/api/v1/extractors/{slug}/archive"
        )

    @tool_decorator(server, meta, name="unarchive_extractor", mutating=True)
    async def unarchive_extractor(slug: str) -> dict:
        """Restore a previously archived extractor (idempotent). Mutating but
        reversible."""
        return await call_upstream(
            upstream, "POST", f"/api/v1/extractors/{slug}/unarchive"
        )
