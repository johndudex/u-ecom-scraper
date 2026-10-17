"""[wave-67 Q4] Admission probe — park-not-kill conviction for walled sites.

The doomed census (7/160 prod jobs, avg 191min queue, 1,340 user-min) was
walled SITES sitting out the queue and then burning it. The admission gate
judges a first-generation submission BEFORE the claim: a full out-of-band
ladder probe, and a park verdict only when the evidence is unanimous.

Conviction rule (plan verbatim): challenge signature on EVERY rung — not
akamai-only. Anything ambiguous degrades to not-convicted: a wrong park
costs 24h of user time, a missed wall costs one doomed job exactly as
today. [wave-55 H1] taught that "captcha" verdicts were 61/62 FALSE — this
classifier trusts only per-rung signatures, never the aggregate label.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# Edge-of-network denials — the status codes a challenge wall returns when it
# doesn't serve a captcha page. (404 is deliberately absent: terminal
# not-found is reported honestly by the graph today; parking it 24h lies.)
_EDGE_BLOCK_RE = re.compile(r"http=(401|403|429|503)\b")
_CHALLENGE_MARKERS = ("captcha", "akamai")

# [Q4 part 2] A park younger than this means the wall is MINUTES old — both
# submission lanes refuse a second job behind it (422 + force escape).
ADMISSION_DEDUPE_WINDOW_S = 30 * 60

# [Q4 part 1] A park older than this is failed by the resumer (the wall had
# its day). Lives HERE (not tasks.py) so the scheduler's candidate skip and
# the resumer's TTL share one number — review m3.
ADMISSION_PARK_TTL_S = 24 * 3600


def _rung_is_challenge(rung: str) -> bool:
    low = str(rung).lower()
    if any(marker in low for marker in _CHALLENGE_MARKERS):
        return True
    return bool(_EDGE_BLOCK_RE.search(low))


def admission_conviction(probe: dict | None) -> tuple[bool, str]:
    """``(convicted, reason)`` — STRICT unanimous rule.

    ``rung_outcomes`` is the wave-55 H1 census (list of strings like
    ``"direct_http http=403 akamai"``, ``"playwright_none captcha"``,
    ``"fingerprint_chrome_none error"``). One clean/successful/ambiguous rung
    anywhere → not convicted.
    """
    if not probe or probe.get("success"):
        return False, ""
    rungs = probe.get("rung_outcomes") or []
    if not rungs:
        return False, "no rung census — degrading"
    for rung in rungs:
        low = str(rung).lower()
        if "error" in low or "throttl" in low:
            # transport/throttle says nothing about the site — a dead
            # browser-service must never read as a wall
            return False, f"ambiguous rung: {rung}"
        if not _rung_is_challenge(rung):
            return False, f"clean rung: {rung}"
    return True, f"all {len(rungs)} rungs challenged"


def admission_parked_dedupe(
    url: str,
    page_type: str = "product",
    input_mode: str = "url_list",
    scope: str = "all",
) -> dict | None:
    """Active admission park on the same registrable host (<30min), else None.

    Both submission lanes call this before creating a job: a fresh park means
    the wall was confirmed minutes ago, so a second submission would queue
    another doomed job behind it (the doomed census burned avg 191min of
    queue per walled job). Host comparator is the pipeline's own
    ``registrable_of`` rule (wave-32 B3): subdomains + www are the SAME
    domain. Scope-shape mismatch (page_type/input_mode) degrades to allowed —
    a walled product site says nothing about the same host's articles lane.

    Returns ``{"parked_job_id", "parked_at", "error_message"}``.
    """
    import time

    from src.content_types import resolve_page_type
    from src.registrable import registrable_of

    from .models import ScrapeJob

    def _ct(page_type: str) -> str:
        # [wave-67 review m5] The two submission lanes use different
        # vocabularies (intake stores "product_navigation", the API stores
        # bare "product") — compare the resolved CONTENT type so the lanes
        # see each other's parks. Unknown page types pass through unchanged.
        try:
            return resolve_page_type(page_type or "")[0]
        except Exception:
            return page_type or ""

    reg = registrable_of(url)
    if not reg:
        return None
    cutoff = time.time() - ADMISSION_DEDUPE_WINDOW_S
    want_ct = _ct(page_type)
    # Parks are rare (bounded by the wall rate) — a recent-window scan over
    # them is cheap; Python-side registrable matching keeps the schema free
    # of a denormalized host column.
    candidates = (
        ScrapeJob.objects.filter(
            status=ScrapeJob.STATUS_PARKED, last_parked_at__gte=cutoff
        )
        .order_by("-last_parked_at")[:50]
    )
    for row in candidates:
        if (
            registrable_of(row.url) == reg
            and _ct(row.page_type) == want_ct
            and row.input_mode == input_mode
        ):
            return {
                "parked_job_id": row.id,
                "parked_at": row.last_parked_at,
                "error_message": row.error_message or "",
            }
    return None


def admission_site_parked(url: str) -> bool:
    """Any LIVE admission park on the same registrable host, scope-agnostic.

    [wave-67 review m3] The FM auto-scheduler uses this to skip a walled
    site at candidate-pick time INSTEAD of holding the scheduler globally:
    a park means one site is walled, not that the system is sick. Scope
    (page_type/input_mode) is deliberately ignored here — the scheduler
    doesn't know the next job's shape, and a walled product site says
    nothing about which lane will be walled next. Expired parks (past
    ADMISSION_PARK_TTL_S) read as not-parked: the resumer has already
    failed that job and the site re-enters the pool.
    """
    import time

    from src.registrable import registrable_of

    from .models import ScrapeJob

    reg = registrable_of(url)
    if not reg:
        return False
    cutoff = time.time() - ADMISSION_PARK_TTL_S
    candidates = (
        ScrapeJob.objects.filter(
            status=ScrapeJob.STATUS_PARKED, last_parked_at__gte=cutoff
        )
        .order_by("-last_parked_at")[:50]
    )
    return any(registrable_of(row.url) == reg for row in candidates)
