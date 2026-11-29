"""MCP skills — frozen manifest (mcp-skills W2, plan §2 b1 / W0 decision 1).

The served truth for skills is the ``mcp_service`` FILESYSTEM (the five
``SKILL.md`` folders baked into the service image) — this module is the
django-side FROZEN SNAPSHOT of exactly that catalog, mirroring the
``mcp_catalog.SNAPSHOT_PARTNER_TOOLS`` precedent: a literal the admin plane
validates against (mint + PATCH 422-with-offenders) and the seam intersects
with, with NO seed command and NO resync machinery.

TWO-WAY DRIFT GATE (consistency F2): the descriptions below are pinned
VERBATIM from the served frontmatter (``mcp_service/tests/
test_skills_content.py::PINNED``) and cross-checked for real by
``mcp_service/tests/test_skills_drift.py`` (suite 7) via the compose mount
``./webapp/scraper/mcp_skills.py:/mcp_skills_django.py:ro`` — the mount is
the cross-container channel, so (name, description) PAIRS drift fails a
SERVICE-side test, not two blind local pins. Names-only gating would leave
description drift invisible; keys are kept SORTED (the frozen-snapshot idiom).
"""

from __future__ import annotations

__all__ = ["SKILLS_MANIFEST", "full_skill_set"]

SKILLS_MANIFEST: dict[str, str] = {
    "scraper-job-lifecycle-monitoring": (
        "Use after create_job returns, or whenever the user asks whether a "
        "job is done, stuck, or failed. Polling semantics over the "
        "three-state projection: why parked jobs are not failures, sane "
        "cadence and give-up heuristics, mid-run sample peeks, and when "
        "cancel_job is appropriate."
    ),
    "scraper-new-site-playbook": (
        "Use when the user wants to scrape a site, a list of item URLs, "
        "listing pages, or search results and no job exists yet. The "
        "end-to-end path from pre-checks through input_mode choice, field "
        "specification, and create_job, including both 409 recovery "
        "branches. Start here before the first create_job on a host."
    ),
    "scraper-output-retrieval": (
        "Use when a job is complete (or failed with salvageable data) and "
        "the user wants rows, a sample, the whole file, or the scraper "
        "code. The decision tree over the four artifact tools, their caps, "
        "and the output document shape."
    ),
    "scraper-schema-and-fields": (
        "Use when specifying fields (target_fields, schema_text, or "
        "field_instructions), when asking what a site can provide, or when "
        "output came back missing fields. Input-layer precedence, "
        "validate-first discipline, the discovery ladder, and "
        "declared-unavailable vs missing."
    ),
    "scraper-troubleshooting-and-errors": (
        "Use on any tool error, 401, rate limit, unknown-tool denial, "
        "stalled job, or auth confusion. Action-per-error recovery, not a "
        "bare code table."
    ),
}


def full_skill_set() -> list[str]:
    """The default-ON mint posture (W0 decision 1): every manifest name,
    sorted. Callable so Django can use it as a JSONField default — the
    migration-0058 AddField applies it to ALL existing rows deliberately
    (revoked rows carry it INERT; an expired-then-extended token reactivates
    FULL — plan §2, security F3)."""
    return sorted(SKILLS_MANIFEST)
