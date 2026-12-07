"""Fail-fast ban circuit breaker for generated scrapers [wave-93 item 2].

A plain transport that clears a SMALL probe burst can still hit the PX wall
during the real crawl (yeti.com jobs 2425/2427: probe said fingerprint
SUCCEEDED, extraction fetched 0/156 with ~5s of ban ladder per URL until the
tester's 300s wall). This module is the single source of truth for
"classify a ban" and "count consecutive bans" — drafts import it from
PROJECT_ROOT exactly like ``src.proxy`` / ``src.http_fetch`` / ``src.uc_relay``
(no per-template classifier forks).

Semantics (plan §2a):
- status in ``BLOCK_STATUS_CODES`` -> ban (parity with graph.py
  ``_BLOCK_STATUS_CODES`` and probe.py ``_SUSTAIN_BLOCK_STATUS_CODES``);
- strong PX/challenge markers ANYWHERE in the body -> ban (the wave-91
  spike-validated marker set — zero hits on real content pages);
- generic tokens ("captcha", "blocked", ...) -> ban ONLY when the body is
  SMALL (< 50,000 bytes, probe.py ``_UC_SMALL_PAGE_BYTES`` parity): a real
  challenge/interstitial page is tiny and real content is not, so the word
  "captcha" in 185KB of product prose is NOT a ban;
- 404/410 (missing page), other 5xx (server noise), 3xx, and empty bodies
  are NOT bans — occasional legit failures can never trip the breaker;
- ``BanBreaker`` counts CONSECUTIVE bans: a content-bearing success resets to
  0, a classified ban increments, anything else is neutral (neither);
  ``tripped`` when the counter reaches the limit. Limit comes from env
  ``SCRAPER_BAN_ABORT_N`` (default 5, ``0`` = off, malformed -> 5) read at
  construction when the caller does not pass one explicitly.
"""

from __future__ import annotations

import os

# "this identity was refused" — identical set to graph.py's
# ``_BLOCK_STATUS_CODES`` and probe.py's ``_SUSTAIN_BLOCK_STATUS_CODES``.
# 404/410 (bad URL) and other 5xx (server noise) are deliberately excluded:
# aborting a crawl cannot fix a missing page.
BLOCK_STATUS_CODES = {401, 403, 407, 429, 503}

# PX/challenge-class markers: ban when present ANYWHERE in the body, whatever
# the page size (mirrors browser_service/probe.py ``_UC_CHALLENGE_MARKERS``).
BAN_CHALLENGE_MARKERS = (
    "px-captcha",
    "press & hold",
    "press and hold",
    "human challenge",
    "access denied",
    "access-denied",
    "request blocked",
    "client side authentication",
    "unusual traffic",
    "are you a robot",
    "please verify you are a human",
    "akamai bot manager",
)

# Generic tokens: only meaningful on a SMALL page (a challenge/interstitial
# is tiny; real content that merely mentions "captcha" is not a wall).
GENERIC_BAN_MARKERS = ("captcha", "challenge", "blocked", "perimeterx", "px=")

# probe.py ``_UC_SMALL_PAGE_BYTES`` parity.
SMALL_PAGE_BYTES = 50_000

# [wave-93 review] DEFAULT OFF until the adversarial-fix pass lands: three
# independent reviews found false-ban shapes (prose-phrase strong markers,
# pre-extraction ordering, 403-as-delisted, stale sentinel pre-read) that
# could convert healthy crawls into failures. The fix pass re-enables with
# corrected semantics; until then the breaker is opt-in via
# SCRAPER_BAN_ABORT_N=<N> set in the executing container.
DEFAULT_BAN_ABORT_N = 0
BAN_ABORT_ENV = "SCRAPER_BAN_ABORT_N"


def ban_abort_limit(default: int = DEFAULT_BAN_ABORT_N) -> int:
    """Tolerant read of ``SCRAPER_BAN_ABORT_N``: default 5, ``0`` = off,
    malformed -> default, negative -> off. Read at construction time."""
    raw = (os.environ.get(BAN_ABORT_ENV) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < 0:
        return 0
    return value


def classify_ban(status_code, body_text) -> bool:
    """True when a response is a measured block of this identity.

    ``status_code`` may be an int or ``None``/``0`` (transport/unknown).
    ``body_text`` may be ``None``/"" (no body read). A status in
    ``BLOCK_STATUS_CODES`` bans on its own; body markers ban per the
    small-page rule; everything else is NOT a ban.
    """
    try:
        status = int(status_code or 0)
    except (TypeError, ValueError):
        status = 0
    if status in BLOCK_STATUS_CODES:
        return True
    if not body_text:
        return False
    lower = str(body_text).lower()
    if any(marker in lower for marker in BAN_CHALLENGE_MARKERS):
        return True
    if len(str(body_text)) < SMALL_PAGE_BYTES:
        if any(marker in lower for marker in GENERIC_BAN_MARKERS):
            return True
    return False


class BanBreaker:
    """Consecutive-ban counter for a phase-2 crawl.

    ``limit`` defaults to the ``SCRAPER_BAN_ABORT_N`` env read (constructor
    arg wins so tests can pin it directly). ``limit == 0`` disables the
    breaker entirely (``tripped`` stays False — today's behavior).
    """

    def __init__(self, limit: int | None = None):
        self.limit = ban_abort_limit() if limit is None else max(0, int(limit))
        self.bans = 0
        self.last_url = ""
        self.last_status = 0

    def observe_ban(self, url: str = "", status=0) -> None:
        self.bans += 1
        if url:
            self.last_url = url
        try:
            status_val = int(status or 0)
        except (TypeError, ValueError):
            status_val = 0
        if status_val:
            self.last_status = status_val

    def observe_success(self) -> None:
        """A content-bearing success resets the consecutive counter."""
        self.bans = 0

    def observe_neutral(self) -> None:
        """404/410/5xx-noise/transport noise: neither increments nor resets."""

    @property
    def tripped(self) -> bool:
        return self.limit > 0 and self.bans >= self.limit
