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
