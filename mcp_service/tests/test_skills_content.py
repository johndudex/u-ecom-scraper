"""W1 — skill CONTENT contract (plan §1/§1.5): the five served SKILL.md files.

The content IS the client-visible surface of the skills feature, so this suite
pins it the way the tool layer is pinned:

* shape + limits — frontmatter name == directory name, name regex and length,
  description length, one file per skill, sizes inside the client loader
  envelope (100 KB/file, 400 KB/skill; the 512-file/16 MiB spec limits are
  enforced by ``Skill.from_directory`` itself);
* trigger-shaped descriptions asserted VERBATIM — the description is the
  client model's only trigger surface until the skill loads, so wording drift
  is a behavior change (suite 7 cross-checks the same strings service-side
  against the mounted django manifest);
* D6 vocabulary — the ONE scanner (``MARKERS`` + ``_PORT_RE`` + ``scan``)
  imported from ``test_leakage_d6``, never re-declared (consistency F8c);
* tool-name existence — every underscore identifier in ANY skill byte must be
  one of the 17 ``CATALOG_META`` tools or a member of the explicit non-tool
  vocabulary below (kills typos and catalog drift);
* load-bearing figures pinned WITH sources (security F6.1 / consistency F5):
  the four service-cap figures render from ``mcp_service.config`` constants;
  the few spec-side figures are one-way literal pins named in the guardian
  ledger;
* NO enforcement tuning anywhere (security F6): no rps, no per-minute
  figures, no space-spelled "browser service" — content carries the vetted
  "strict per-key budget" idiom instead;
* no credential-shaped strings — skills hold usage knowledge only.

RED-FIRST: authored before any skills/ directory exists. The loader is
imported lazily inside the helper so every test reports its own red (module
absent), not one collection error.
"""

from __future__ import annotations

import re
from pathlib import Path

from mcp_service.tests.test_leakage_d6 import scan

SKILLS_ROOT = Path(__file__).resolve().parent.parent / "skills"

# The pinned description of every served skill (plan §1.3 final wording).
# DRIFT HERE IS A BEHAVIOR CHANGE: these exact strings are also the
# SKILLS_MANIFEST pins on the django side (W2) and are cross-checked
# service-side by test_skills_drift.py (suite 7).
PINNED: dict[str, str] = {
    "scraper-new-site-playbook": (
        "Use when the user wants to scrape a site, a list of item URLs, "
        "listing pages, or search results and no job exists yet. The "
        "end-to-end path from pre-checks through input_mode choice, field "
        "specification, and create_job, including both 409 recovery "
        "branches. Start here before the first create_job on a host."
    ),
    "scraper-job-lifecycle-monitoring": (
        "Use after create_job returns, or whenever the user asks whether a "
        "job is done, stuck, or failed. Polling semantics over the "
        "three-state projection: why parked jobs are not failures, sane "
        "cadence and give-up heuristics, mid-run sample peeks, and when "
        "cancel_job is appropriate."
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

# Non-tool identifiers the content may reference: request fields, params,
# states, codes, output keys — all already client-visible vocabulary (tool
# descriptions, status payloads, the spec). Any OTHER underscore token in
# any skill byte must be one of the 17 tools in CATALOG_META.
ALLOWED_IDENTIFIERS = frozenset(
    {
        # request fields / params
        "input_mode", "target_fields", "item_urls", "listing_urls",
        "search_keywords", "search_url", "url_list", "list_page",
        "search_term", "schema_text", "field_instructions", "page_size",
        "job_id", "created_since", "content_type",
        # output / bookkeeping keys
        "src_url", "scraped_at", "status_code", "output_key",
        "total_items", "total_pages", "size_bytes",
        # states, flags, chains
        "internal_status", "scraper_ready", "sample_available",
        "output_available", "scraper_available", "item_count",
        "fields_unavailable", "rerun_of",
        # codes (error, gate, discovery families)
        "host_mismatch", "duplicate_running_job", "existing_job_id",
        "site_already_processed", "homepage_url", "schema_invalid",
        "validation_failed", "not_ready", "internal_error",
        "captcha_blocked", "akamai_blocked", "pipeline_failed",
        "output_not_found", "storage_unavailable", "blocked_host",
        "site_blocked", "discovery_unavailable", "discovery_timeout",
        # registry content-type keys
        "job_posting", "forum_thread", "page_content",
        # validate_schema result fields
        "derived_fields", "detected_content_type",
        # check_site result fields
        "known_site",
    }
)

# Enforcement tuning that must appear NOWHERE in skill content (security
# F6.1 — decided in-plan REV 2: the exact figures are not client-visible
# today; publishing them is a product decision this wave does not make).
BANNED_PHRASES: tuple[str, ...] = ("rps", "per-minute", "per minute", "/min",
                                   "browser service")

_UNDERSCORE_TOKEN_RE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
_CREDENTIAL_RE = re.compile(r"(?:mcp_|pk_|opk_)[A-Za-z0-9_-]{16,}")


def _skills() -> dict[str, object]:
    """Lazily import the loader so red-first shows per-test failures."""
    from mcp_service.skills_provider import load_skill_values

    return {s.name: s for s in load_skill_values()}


def _raw(name: str) -> str:
    return (SKILLS_ROOT / name / "SKILL.md").read_text(encoding="utf-8")


def _catalog() -> set[str]:
    from mcp_service.tools import CATALOG_META

    return set(CATALOG_META)


def test_loader_serves_exactly_the_pinned_five() -> None:
    skills = _skills()
    assert set(skills) == set(PINNED), sorted(skills)
    from mcp_service.skills_provider import SERVED_SKILLS

    assert SERVED_SKILLS == set(PINNED)
    # Directory on disk == skill name == frontmatter name (the loader
    # enforces name==dirname via Skill.from_directory; pin it here too).
    assert {p.name for p in SKILLS_ROOT.iterdir() if p.is_dir()} == set(PINNED)
    for name, skill in skills.items():
        assert skill.name == name
        # SkillFrontmatter is a RootModel — the mapping lives at .root.
        fm = getattr(skill.frontmatter, "root", skill.frontmatter)
        assert set(fm) >= {"name", "description"}
        assert fm["name"] == name


def test_descriptions_pinned_verbatim_and_bounded() -> None:
    for name, skill in _skills().items():
        description = skill.description
        assert description == PINNED[name], name
        # Trigger-shaped: names the task plus trigger conditions (§1.3).
        assert description.startswith("Use ")
        assert " when " in description or "Use on " in description
        assert 1 <= len(description) <= 1024


def test_single_file_inside_client_loader_envelope() -> None:
    for name, skill in _skills().items():
        # v1 ships SKILL.md only (plan §1.1).
        assert set(skill.files) == {"SKILL.md"}, name
        size = len(skill.files["SKILL.md"])
        assert size <= 100 * 1024, (name, size)  # Anthropic loader per-file
        assert size <= 400 * 1024, (name, size)  # per-skill envelope
        assert len(skill.files) <= 512  # spec limit (from_directory raises)


def test_d6_vocabulary_over_all_content_bytes() -> None:
    failures: list[str] = []
    for name in PINNED:
        scan(_raw(name), f"SKILL.md {name}", failures)
    assert not failures, "\n".join(failures)


def test_no_enforcement_tuning_anywhere() -> None:
    for name in PINNED:
        lowered = _raw(name).lower()
        for banned in BANNED_PHRASES:
            assert banned not in lowered, (name, banned)
    # The vetted idiom IS present where it belongs (readers.py wording).
    assert "a strict per-key budget" in _raw("scraper-troubleshooting-and-errors")
    for name in ("scraper-new-site-playbook", "scraper-troubleshooting-and-errors"):
        assert "never parallel-fire" in _raw(name), name


def test_every_underscore_identifier_is_real_vocabulary() -> None:
    catalog = _catalog()
    unknown: set[str] = set()
    for name in PINNED:
        text = _raw(name)
        for token in _UNDERSCORE_TOKEN_RE.findall(text):
            if token not in catalog and token not in ALLOWED_IDENTIFIERS:
                unknown.add(token)
    assert not unknown, sorted(unknown)


def test_load_bearing_figures_pinned_with_sources() -> None:
    from mcp_service.config import (
        DOWNLOAD_CAP_BYTES,
        LIST_PAGE_SIZE_CAP,
        OUTPUT_PAGE_SIZE_CAP,
        SCRAPER_CODE_CAP_BYTES,
    )

    mb = DOWNLOAD_CAP_BYTES // (1024 * 1024)
    kb = SCRAPER_CODE_CAP_BYTES // 1024
    expected: dict[str, list[str]] = {
        # config.py-backed figures render FROM the constants.
        "scraper-output-retrieval": [
            f"hard-capped at {mb} MB",
            f"up to {OUTPUT_PAGE_SIZE_CAP} records per page",
            f"truncated at {kb} KB",
        ],
        "scraper-job-lifecycle-monitoring": [
            f"up to {LIST_PAGE_SIZE_CAP} per page",
        ],
        # one-way literal pins (sources live outside this container):
        # spec/sync_api.yaml + django request validation.
        "scraper-new-site-playbook": [
            "up to 10,000,",  # item_urls cap (comma-form: D6 port-safe)
            "up to 50,",  # listing_urls cap
            "about 45 seconds",  # lifted from the vetted discover_fields text
        ],
        "scraper-schema-and-fields": [
            "up to 100 entries of up to 300 characters",  # field_instructions
            "job_posting",
            "page_content",
        ],
        "scraper-troubleshooting-and-errors": [
            "page-render backend",  # F6.2 redaction shape
            "cache blip",  # de-Redis'd vetted idiom
        ],
    }
    for name, phrases in expected.items():
        raw = _raw(name)
        for phrase in phrases:
            assert phrase in raw, (name, phrase)


def test_no_credential_shaped_strings() -> None:
    for name in PINNED:
        assert not _CREDENTIAL_RE.findall(_raw(name)), name
