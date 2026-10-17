"""[wave-67 W3] Scaffold assembly-at-node.

The code_writer's draft starts life as the SELECTED TEMPLATE with its
transport / proxy-fingerprint ladder / CLI argparse / SCRAPER_* env-gate
contract pre-assembled verbatim, and the site placeholders filled
deterministically from state — the writer's authorship is the extraction
work only (1370: the template was IN context and still got re-typed by
hand; ~40% of a 33.6k-char completion was boilerplate, then an 18.9min
contract-violation remand rewired what the template already had).

Enforcement is by CONSTRUCTION, not gate-rejection: there is no checker
that rejects writer output for template fidelity. The scaffold simply makes
the transport correct before the first turn, and the brief tells the writer
what is already wired (cloak/tier selection stays deterministic — the
``{STEALTH}`` fill reuses the SAME ``_needs_cloak`` rule run_execution
stages at runtime, so a writer guess can never cause the 1367
cloak-escalation class).
"""
from __future__ import annotations

import logging
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

SCAFFOLD_BEGIN = (
    "# [WAVE67-SCAFFOLD] ===== EXTRACTION AUTHORSHIP — EDIT BELOW THIS LINE ====="
)
SCAFFOLD_END = (
    "# [WAVE67-SCAFFOLD] ===== EXTRACTION AUTHORSHIP — EDIT ABOVE THIS LINE ====="
)

# Per-template (extraction-start, extraction-end) banner anchors for the
# authorship markers. Templates without an entry — or whose banners drifted —
# get a constants-filled scaffold WITHOUT markers: assembly never blocks on
# prose drift. tests/test_wave67_w3_scaffold.py pins each entry against the
# live template so a template edit surfaces here, not in prod.
_SCAFFOLD_ANCHORS: dict[str, tuple[str, str]] = {
    "http_navigation_scraper.py": ("# ── Phase 2: Extraction", "# ── Output"),
}


def _site_origin(url: str) -> str:
    try:
        parts = urlparse(url)
        if parts.netloc:
            return f"{parts.scheme or 'https'}://{parts.netloc}"
    except Exception:
        pass
    return ""


def _stealth_literal(state: dict) -> str:
    """cloak/none from the SAME rule run_execution stages at runtime — the
    writer never guesses anti-bot posture (1367 cloak-escalation class)."""
    try:
        from .nodes.run_execution import _needs_cloak

        return "cloak" if _needs_cloak(state) else "none"
    except Exception:
        return "none"


def _proxy_tier_literal(state: dict) -> str:
    """The PDP's probe-measured tier — the SAME source run_execution stages
    as SCRAPER_PROXY_TIER (env still overrides at runtime). Unresolvable →
    leave the placeholder (inert quoted string; never a writer guess)."""
    try:
        from .nodes.run_execution import _scraper_proxy_tier

        tier = (_scraper_proxy_tier(state) or "").strip().lower()
    except Exception:
        return "{PROXY_TIER}"
    return tier if tier in ("none", "datacenter", "residential") else "{PROXY_TIER}"


def _fill_constants(template_code: str, state: dict) -> str:
    slug = str(state.get("site_slug") or "")
    ct_config = state.get("content_type_config") or {}
    # The BARE placeholders (unquoted set-literals like
    # ``DELAY_BETWEEN_REQUESTS = {DELAY_BETWEEN_REQUESTS}``) MUST be filled or
    # the scaffold is F821-dead on arrival — every writer edit would then be
    # rejected by the undefined-name gate until they were hand-fixed.
    fills = {
        "{SITE_NAME}": str(state.get("site_name") or slug),
        "{SITE_URL}": _site_origin(str(state.get("url") or "")),
        "{PLATFORM}": str(state.get("platform") or "custom"),
        "{SITE_SLUG}": slug,
        "{OUTPUT_KEY}": str(ct_config.get("output_key") or "products"),
        "{STEALTH}": _stealth_literal(state),
        "{SCRAPING_METHOD}": str(
            state.get("scraping_method")
            or (state.get("scraper_analysis") or {}).get("strategy")
            or ""
        ),
        "{PROXY_TIER}": _proxy_tier_literal(state),
        "{DELAY_BETWEEN_REQUESTS}": "1.0",
        "{PAGE_SIZE}": "24",
        "{CATEGORY_URLS}": "[]",
        "{ITEMS_PER_PAGE}": "24",
        "{MAX_PAGES}": "5",
    }
    out = template_code
    for placeholder, value in fills.items():
        out = out.replace(placeholder, value)
    return out


def _insert_markers(code: str, template_file: str) -> str:
    anchors = _SCAFFOLD_ANCHORS.get(template_file)
    if not anchors:
        return code
    lines = code.splitlines(keepends=True)
    i_start = i_end = None
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if i_start is None:
            if stripped.startswith(anchors[0]):
                i_start = i
        elif stripped.startswith(anchors[1]):
            i_end = i
            break
    if i_start is None or i_end is None or i_end <= i_start:
        logger.warning(
            "scaffold: anchors for %s not found — markers skipped "
            "(constants-only scaffold)", template_file,
        )
        return code
    lines.insert(i_start + 1, SCAFFOLD_BEGIN + "\n")
    # +1: BEGIN's insertion shifted the end banner down one line
    lines.insert(i_end + 2, SCAFFOLD_END + "\n")
    return "".join(lines)


def build_scaffold(template_code: str, template_file: str, state: dict) -> str:
    """Template → node-assembled draft base: deterministic site constants +
    authorship markers where anchors allow. Never raises for content
    reasons; callers wrap in their own try/except for file IO."""
    code = _fill_constants(template_code, state)
    return _insert_markers(code, template_file)


def is_scaffolded(code: str) -> bool:
    return SCAFFOLD_BEGIN in code
