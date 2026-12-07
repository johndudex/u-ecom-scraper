"""Site-history-aware strategy derivation support [wave-93 item 3].

A plain/HTTP probe win that SUSTAINED a small burst says nothing about a
sustained CRAWL: yeti.com's prod record is 5 failed attempts on plain
transports (probe said direct_http/fingerprint SUCCEEDED, extraction 0/156)
and ZERO successes ever — yet every derivation re-picked the transport the
ladder had just measured, because the measurement is crawl-blind.

This module reads the ScrapeJob history for the job's registrable domain and
returns a flip verdict when the domain shows repeated measured crawl blocks
with no completion, or [N6] a POSITIVE verdict when a prior COMPLETED job on
the domain RAN the uc transport (the transport that COMPLETED derives next).
``graph._derive_strategy`` consumes both (plan §3b): the flip lands on
http_navigation + uc_residential/residential, the one transport the wave-91
build measured SUSTAINING a real crawl on that domain.

Import-light by design (os/urllib only; the ORM import is lazy inside the
query) so both graph.py and unit tests can import it without Django.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

# Kill switch (plan §3g): default ON; 0/false/no disables the signal at call
# time WITHOUT touching the ORM — rollback needs no redeploy.
FLIP_ENV = "SCRAPER_SITE_HISTORY_FLIP"
_KILL_VALUES = frozenset({"0", "false", "no"})

# Distinct measured-block rows required before history outranks a measured
# probe rung (one unlucky row is noise; two is a record).
MIN_BLOCK_JOBS: int = 2

# Candidate window (id DESC) + the SECOND bounded completed-check window
# [N11] so a high-traffic domain whose recent-80 window is all failures
# cannot silently weaken the COMPLETED guard.
_CANDIDATE_WINDOW = 80
_COMPLETED_WINDOW = 20

# [B6] Penultimate labels that are really part of a public suffix: when the
# penultimate label is one of these AND there are >= 3 labels, the
# registrable domain is THREE labels (www.briscoes.co.nz -> briscoes.co.nz,
# not co.nz — the naive last-two rule pooled evidence across unrelated
# .co.nz/.com.au tenants; round-2 DB-proven on 22 real replica rows).
_SUFFIX_LABELS = frozenset({"co", "com", "org", "net", "gov", "edu", "ac"})

# Deterministic gate-set statuses that ARE measured block evidence (parked =
# the Q4 admission gate measured a unanimous wall).
_EVIDENCE_STATUSES = frozenset(
    {"captcha_blocked", "akamai_blocked", "parked"}
)
# Statuses that are NOT evidence even with scary strings attached.
_NON_EVIDENCE_STATUSES = frozenset(
    {"cancelled", "browser_unavailable", "provider_dead", "completed"}
)

# Outage-shaped error tokens: the [PROBE-FAILED ...] literal is HARDCODED
# (job-1643 prod RCA) and the same string is written for browser-service
# outages — a row carrying any of these is an infrastructure failure, not a
# measured wall. [N5-2] applies to Class A (cascade) rows TOO now, not just
# Class B.
_OUTAGE_TOKENS = (
    "browser service unavailable",
    "workerlost",
    "sigkill",
    "connection refused",
    "timed out",
    "probe timed out",
)

_CASCADE_EXHAUSTED_TOKEN = "testing cascade exhausted"
_PROBE_FAILED_TOKEN = "[probe-failed"
_PROBE_ALL_FAILED_TOKEN = "all probe methods failed"

# [N5-1] cause discriminator for Class A: the cascade verdict writer
# (tasks.py:3280) appends `` First high-severity issue: <text>`` when the
# last tester report named one. When that issue text is NON-WALL language —
# an extraction/code defect ("0 of 156 products extracted — selector
# .product-card returned nothing") — the row is a CODE BUG class, not a
# measured crawl block, and must not feed the self-reinforcing flip. Rows
# WITHOUT the suffix (yeti's verbatim 128-char cascade text) keep Class A.
_DISCRIMINATOR_TOKEN = "first high-severity issue:"
_NON_WALL_ISSUE_TOKENS = (
    "0 items extracted",
    "0 of",
    "selector",
    "not found",
    "no products",
    "no records",
    "empty",
)

# [N5-3] evidence age bound: block rows older than this many days stop
# counting as EVIDENCE (they still count for the COMPLETED guard, which is
# age-blind on purpose — an old success still forbids the flip). ``0`` via
# env disables the bound. Read per call so a staged change needs no redeploy.
SITE_HISTORY_MAX_AGE_ENV = "SCRAPER_SITE_HISTORY_MAX_AGE_DAYS"
DEFAULT_SITE_HISTORY_MAX_AGE_DAYS = 60


def site_history_max_age_days(
    default: int = DEFAULT_SITE_HISTORY_MAX_AGE_DAYS,
) -> int:
    """Tolerant read of ``SCRAPER_SITE_HISTORY_MAX_AGE_DAYS``: default 60,
    ``0`` = no bound, malformed -> default, negative -> 0 (same off-shape)."""
    raw = (os.environ.get(SITE_HISTORY_MAX_AGE_ENV) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < 0:
        return 0
    return value


def _row_within_age(created_at, days: int) -> bool:
    """[N5-3] True when a row's created_at is inside the evidence age bound.
    A row with NO timestamp (legacy/external feeds) cannot be age-filtered —
    it counts (an absent timestamp must never silently silence evidence).
    Stdlib-only so the module stays import-light."""
    if created_at is None:
        return True
    try:
        import datetime as _dt

        ts = created_at
        now = (
            _dt.datetime.now(_dt.timezone.utc)
            if ts.tzinfo is not None
            else _dt.datetime.now()
        )
        return (now - ts).days < days
    except Exception:
        return True


# [N6] uc-flavored scraping_method values (writers: the graph stamps
# scraper_analysis.strategy — "http_navigation" even on uc-recipe jobs, D6 —
# and the resume path stamps the OUTPUT artifact's SCRAPING_METHOD, which is
# "seleniumbase_uc" on the UC draft). Match tight: exact uc/seleniumbase/
# undetected families, never "http_navigation"/"http_requests"/"internal_api"/
# "playwright"/empty.
_UC_METHOD_TOKENS = (
    "uc",
    "uc_residential",
    "uc_chrome",
    "seleniumbase_uc",
    "undetected_chromedriver",
    "undetected_chromedriver_scraper",
)


def _is_uc_method(method: str) -> bool:
    m = str(method or "").strip().lower()
    if not m:
        return False
    if m in _UC_METHOD_TOKENS:
        return True
    return m.startswith("uc_") or "seleniumbase" in m or "undetected" in m


def registrable_domain(host: str) -> str:
    """Registrable domain of a lowercased netloc: last two labels, or THREE
    when the penultimate label is a public-suffix-ish label [B6].

    ``www.briscoes.co.nz`` -> ``briscoes.co.nz``; ``au.yeti.com`` /
    ``www.yeti.com`` -> ``yeti.com``; ``yeti.company.com`` ->
    ``company.com`` (the candidate netloc filter then rejects foreign rows).
    """
    h = (host or "").strip().lower()
    if "@" in h:  # strip credentials from a netloc, if any
        h = h.rsplit("@", 1)[-1]
    if ":" in h:  # strip port
        h = h.split(":", 1)[0]
    labels = [part for part in h.split(".") if part]
    if not labels:
        return ""
    if len(labels) >= 3 and labels[-2] in _SUFFIX_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def row_is_block(url: str, status: str, error_message: str) -> bool:
    """Is this ScrapeJob row measured crawl-block evidence?

    Vocabulary (plan §3a, evidence-backed on the 5 real yeti prod rows):
      * gate-set statuses (captcha_blocked / akamai_blocked / parked) count
        directly;
      * ``failed`` + "testing cascade exhausted" = Class A (the probe got
        THROUGH, the testing cascade never passed — 3/5 yeti rows) — [N5-1]
        DEMOTED when the verdict carries a "First high-severity issue:"
        suffix naming non-wall language (a code/extraction bug), and [N5-2]
        DEMOTED when the message is outage-shaped (same exclusion as B);
      * ``failed`` + "[PROBE-FAILED" + "all probe methods failed" = Class B
        (unanimous ladder) MINUS outage-shaped messages (browser-service
        down / worker lost / timeouts — the job-1643 shapes);
      * bare "captcha"/"blocked"/"px" substrings are NEVER evidence (the
        literal is hardcoded and _gate_notes text carries them freely [C8]);
      * cancelled / browser_unavailable / provider_dead / completed and
        unrecognized statuses are not.
    """
    st = (status or "").strip().lower()
    if st in _EVIDENCE_STATUSES:
        return True
    if st in _NON_EVIDENCE_STATUSES:
        return False
    if st != "failed":
        return False
    em = (error_message or "").lower()
    if _CASCADE_EXHAUSTED_TOKEN in em:
        # [N5-1] cause discriminator: parse the issue suffix the cascade
        # writer appends; non-wall language there means code bug, not wall.
        idx = em.find(_DISCRIMINATOR_TOKEN)
        if idx != -1:
            issue_text = em[idx + len(_DISCRIMINATOR_TOKEN):]
            if any(token in issue_text for token in _NON_WALL_ISSUE_TOKENS):
                return False
        # [N5-2] outage-shaped Class A rows are infrastructure failures.
        return not any(token in em for token in _OUTAGE_TOKENS)
    if _PROBE_FAILED_TOKEN in em and _PROBE_ALL_FAILED_TOKEN in em:
        return not any(token in em for token in _OUTAGE_TOKENS)
    return False


def _netloc_matches(url: str, domain: str) -> bool:
    """Suffix match on the stored URL's netloc: exact or a subdomain of the
    registrable domain. Rejects ``yeti.company.com`` / ``notyeti.com`` /
    yeti.com-in-the-path rows that ``icontains`` lets through."""
    netloc = urlparse(str(url or "")).netloc.lower()
    return bool(netloc) and (
        netloc == domain or netloc.endswith("." + domain)
    )


def site_history_flip_signal(state: dict | None) -> dict[str, Any] | None:
    """Flip verdict for the job's registrable domain, or None.

    Returns ``{"block_jobs": n, "sample_errors": [...max 3...],
    "source": "site_history"}`` when the domain has >= MIN_BLOCK_JOBS
    distinct measured-block rows and ZERO completed jobs (both guards read
    bounded windows). Everything hostile — the kill switch, a missing host,
    no models module, a blocked test DB (pytest-django's RuntimeError), any
    query error — returns None so callers stay byte-identical [N3].
    """
    if str(os.environ.get(FLIP_ENV, "")).strip().lower() in _KILL_VALUES:
        return None
    try:
        from scraper.models import ScrapeJob

        url = str((state or {}).get("url") or "")
        host = urlparse(url).netloc.lower()
        if not host:
            return None
        domain = registrable_domain(host)
        if not domain:
            return None

        candidates = list(
            ScrapeJob.objects.filter(url__icontains=domain)
            .order_by("-id")
            .values_list("url", "status", "error_message", "created_at")[
                :_CANDIDATE_WINDOW
            ]
        )
        # [N11] SECOND bounded completed-check query: the candidate window
        # may have rolled past the domain's last success.
        completed_urls = [
            u
            for u in ScrapeJob.objects.filter(
                url__icontains=domain, status="completed"
            )
            .order_by("-id")
            .values_list("url", flat=True)[:_COMPLETED_WINDOW]
            if _netloc_matches(u, domain)
        ]
        if completed_urls:
            return None

        # [N5-3] evidence age bound: stale block rows stop counting as
        # evidence (the COMPLETED guard above stays age-blind on purpose).
        _age_days = site_history_max_age_days()
        block_rows = []
        for row in candidates:
            if not _netloc_matches(row[0], domain):
                continue
            if not row_is_block(row[0], row[1], row[2]):
                continue
            if _age_days and not _row_within_age(row[3], _age_days):
                continue
            block_rows.append(row)
        if len(block_rows) < MIN_BLOCK_JOBS:
            return None
        sample_errors: list[str] = []
        for row in block_rows:
            msg = (row[2] or "").strip()
            if msg and msg not in sample_errors:
                sample_errors.append(msg)
            if len(sample_errors) >= 3:
                break
        return {
            "block_jobs": len(block_rows),
            "sample_errors": sample_errors,
            "source": "site_history",
        }
    except Exception:
        return None


def site_history_positive_signal(state: dict | None) -> dict[str, Any] | None:
    """[N6] POSITIVE site-history signal: a prior COMPLETED job on this
    domain that RAN the uc transport is proof of a sustained crawl no plain
    probe burst can offer — the transport that COMPLETED derives next.

    Returns ``{"source": "site_history_positive", "positive_method": "uc",
    "completed_jobs": n}`` when a bounded completed-window row for the
    domain carries a uc-flavored ``scraping_method``; None otherwise (kill
    switch, missing host, no completions, non-uc methods, any query error —
    callers stay byte-identical). The ELIGIBILITY gate (plain/HTTP-or-empty
    measured method, never internal_api, never a measured uc rung) is owned
    by ``_derive_strategy``, exactly like the negative signal. The values
    read is bounded to the completed-check query only (cheap)."""
    if str(os.environ.get(FLIP_ENV, "")).strip().lower() in _KILL_VALUES:
        return None
    try:
        from scraper.models import ScrapeJob

        url = str((state or {}).get("url") or "")
        host = urlparse(url).netloc.lower()
        if not host:
            return None
        domain = registrable_domain(host)
        if not domain:
            return None
        completed = [
            (u, m)
            for u, m in ScrapeJob.objects.filter(
                url__icontains=domain, status="completed"
            )
            .order_by("-id")
            .values_list("url", "scraping_method")[:_COMPLETED_WINDOW]
            if _netloc_matches(u, domain)
        ]
        uc_rows = [m for _u, m in completed if _is_uc_method(m)]
        if not uc_rows:
            return None
        return {
            "source": "site_history_positive",
            "positive_method": "uc",
            "completed_jobs": len(uc_rows),
        }
    except Exception:
        return None
