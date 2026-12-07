"""Site-history-aware strategy derivation support [wave-93 item 3].

A plain/HTTP probe win that SUSTAINED a small burst says nothing about a
sustained CRAWL: yeti.com's prod record is 5 failed attempts on plain
transports (probe said direct_http/fingerprint SUCCEEDED, extraction 0/156)
and ZERO successes ever — yet every derivation re-picked the transport the
ladder had just measured, because the measurement is crawl-blind.

This module reads the ScrapeJob history for the job's registrable domain and
returns a flip verdict when the domain shows repeated measured crawl blocks
with no completion. ``graph._derive_strategy`` consumes the verdict (plan
§3b): the flip lands on http_navigation + uc_residential/residential, the one
transport the wave-91 build measured SUSTAINING a real crawl on that domain.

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
# outages — a Class B row carrying any of these is an infrastructure
# failure, not a measured wall.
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
        THROUGH, the testing cascade never passed — 3/5 yeti rows);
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
        return True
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
            .values_list("url", "status", "error_message")[:_CANDIDATE_WINDOW]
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

        block_rows = [
            row
            for row in candidates
            if _netloc_matches(row[0], domain)
            and row_is_block(row[0], row[1], row[2])
        ]
        if len(block_rows) < MIN_BLOCK_JOBS:
            return None
        sample_errors: list[str] = []
        for _url, _status, _em in block_rows:
            msg = (_em or "").strip()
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
