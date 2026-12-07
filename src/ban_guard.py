"""Fail-fast ban circuit breaker for generated scrapers [wave-93 item 2].

A plain transport that clears a SMALL probe burst can still hit the PX wall
during the real crawl (yeti.com jobs 2425/2427: probe said fingerprint
SUCCEEDED, extraction fetched 0/156 with ~5s of ban ladder per URL until the
tester's 300s wall). This module is the single source of truth for
"classify a ban" and "count consecutive bans" — drafts import it from
PROJECT_ROOT exactly like ``src.proxy`` / ``src.http_fetch`` / ``src.uc_relay``
(no per-template classifier forks).

Semantics (plan §2a, as CORRECTED by the wave-93 adversarial-review fix pass
F1-F6+A+B+C):

- status in ``BLOCK_STATUS_CODES`` ({401, 407, 429}) bans on its own —
  [F4] 503 was dropped (the classic transient blip: 5xx including 503 is
  transient/server noise -> neutral) and [B] 403 is deliberately NOT a
  status-alone ban: delisted-PDP catalogs serve delisted pages as bare 403
  (at 30% delisted, ~30% odds of 5 consecutive bare 403s in a crawl), so 403
  bans only when the body carries a wall marker;
- strong PX/challenge markers ANYWHERE in the body -> ban — [F3] the set is
  now vendor/tech vocabulary only (widget DOM ids, app-id variables, vendor
  product names, the PX challenge-page title and CTA). Ordinary English
  phrases ("access denied", "unusual traffic", "are you a robot", ...) that
  appear in novel titles, news headlines, legal footers and appliance/radio/
  toy PDP instructions were demoted to the small-page GENERIC set;
- generic tokens ("captcha", "blocked", the demoted prose phrases, ...) ->
  ban ONLY when the body is SMALL (< 50,000 bytes, probe.py
  ``_UC_SMALL_PAGE_BYTES`` parity): a real challenge/interstitial page is
  tiny and real content is not, so the word "captcha" in 185KB of product
  prose is NOT a ban;
- 404/410 (missing page), other 5xx (server noise), 3xx, and empty bodies
  are NOT bans — occasional legit failures can never trip the breaker;
- [F2] EXTRACT-FIRST: templates must extract BEFORE classifying — a
  content-bearing page is a SUCCESS (see ``decide_ban_verdict``) regardless
  of page markers, so instruction prose ("press and hold the POWER button")
  never reaches the classifier at all. The CTA token "press and hold" stays
  strong-anywhere BECAUSE real PX challenge pages are LARGE (185KB yeti
  spike) where small-page-only rules never fire — the ordering, not the
  vocabulary, is what protects prose pages;
- [F5] reset-on-neutral: ``BanBreaker`` counts CONSECUTIVE bans — a
  content-bearing success resets to 0, a classified ban increments, and a
  NEUTRAL observation (404/gone/server-noise/transport-refused) also resets
  to 0: a benign response proves the identity still works, so a dead-link-
  heavy crawl (ban, neutral, ban, neutral, ...) can never trip;
- [A] the trip is not blind: ``attempt_recheck`` sleeps a cooldown
  (``SCRAPER_BAN_ABORT_RECHECK_S``, default 45, ``0`` = off -> immediate
  abort), re-fetches the last banned URL ONCE, and on a non-ban answer
  resets the breaker so the crawl continues (a tail-wall trip that lifts is
  worth more than a terminal FAILED + a rerun into the same wall).

Limit comes from env ``SCRAPER_BAN_ABORT_N`` (default 5, ``0`` = off,
malformed -> 5) read at construction when the caller does not pass one
explicitly. [F] the adversarial-fix pass RE-ENABLED the default 5 — the
interim default-OFF kill existed only until the corrected semantics above
landed.
"""

from __future__ import annotations

import os

# "this identity was refused outright" — [F4] 503 removed (transient/server
# noise -> neutral) and [B] 403 removed from the STATUS-ALONE set (marker-
# gated in ``classify_ban`` instead: bare 403 = delisted page, marked 403 =
# wall). NOTE the deliberate divergence from graph.py's ``_BLOCK_STATUS_CODES``
# and probe.py's ``_SUSTAIN_BLOCK_STATUS_CODES`` (both keep
# {401,403,407,429,503}, pinned in tests): a probe rung re-measure may
# legitimately advance on a 503; a crawl must not die on it.
BLOCK_STATUS_CODES = {401, 407, 429}

# [F3] PX/challenge-class markers: ban when present ANYWHERE in the body,
# whatever the page size (mirrors browser_service/probe.py
# ``_UC_CHALLENGE_MARKERS``). Each survivor is vendor/tech vocabulary a
# content page does not carry:
#   "px-captcha"                   — PX widget DOM id
#   "_pxappid"                     — PX tech variable (matched lowercase)
#   "perimeterx"                   — vendor tech token
#   "akamai bot manager"           — vendor product name
#   "client side authentication"   — PX challenge page title
#   "press & hold"/"press and hold" — PX challenge CTA (see F2 note above)
BAN_CHALLENGE_MARKERS = (
    "px-captcha",
    "_pxappid",
    "perimeterx",
    "akamai bot manager",
    "client side authentication",
    "press & hold",
    "press and hold",
)

# Generic tokens: only meaningful on a SMALL page (a challenge/interstitial
# is tiny; real content that merely mentions "captcha" is not a wall). [F3]
# the demoted prose phrases live here: "access denied" (novel titles, news
# headlines, legal footers), "request blocked", "unusual traffic", "human
# challenge", "are you a robot", "please verify you are a human" (reviewer
# bodies) — a LARGE page carrying them is prose, not a wall.
GENERIC_BAN_MARKERS = (
    "captcha",
    "challenge",
    "blocked",
    "px=",
    "access denied",
    "access-denied",
    "request blocked",
    "unusual traffic",
    "human challenge",
    "are you a robot",
    "please verify you are a human",
)

# probe.py ``_UC_SMALL_PAGE_BYTES`` parity.
SMALL_PAGE_BYTES = 50_000

# [F] the adversarial-fix pass re-enabled the default: the interim default-OFF
# kill (DEFAULT_BAN_ABORT_N = 0, commit f192613) existed only until the
# corrected semantics (F1-F6+A+B+C) landed. ``0`` via env still disables; the
# recheck switch (``SCRAPER_BAN_ABORT_RECHECK_S``) is independent.
DEFAULT_BAN_ABORT_N = 5
BAN_ABORT_ENV = "SCRAPER_BAN_ABORT_N"

# [A] tail-wall recheck: cooldown before the single re-probe of last_url.
BAN_RECHECK_ENV = "SCRAPER_BAN_ABORT_RECHECK_S"
DEFAULT_BAN_RECHECK_S = 45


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


def ban_recheck_seconds(default: int = DEFAULT_BAN_RECHECK_S) -> int:
    """Tolerant read of ``SCRAPER_BAN_ABORT_RECHECK_S`` [wave-93 A]: default
    45, ``0`` = recheck disabled (immediate abort on trip), malformed ->
    default, negative -> off."""
    raw = (os.environ.get(BAN_RECHECK_ENV) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return 0
    return value


def classify_ban(status_code, body_text) -> bool:
    """True when a response is a measured block of this identity.

    ``status_code`` may be an int or ``None``/``0`` (transport/unknown).
    ``body_text`` may be ``None``/"" (no body read). 401/407/429 ban on the
    status alone; [B] 403 bans only when the body carries a wall marker
    (bare 403 = the delisted-PDP class — neutral); body markers ban per the
    small-page rule; [F4] 5xx including 503 is transient/server noise ->
    neutral; everything else is NOT a ban.
    """
    try:
        status = int(status_code or 0)
    except (TypeError, ValueError):
        status = 0
    if status in BLOCK_STATUS_CODES:
        # 401/407/429: the identity was refused — no body needed.
        return True
    if not body_text:
        return False
    lower = str(body_text).lower()
    strong = any(marker in lower for marker in BAN_CHALLENGE_MARKERS)
    small = len(str(body_text)) < SMALL_PAGE_BYTES
    generic = small and any(marker in lower for marker in GENERIC_BAN_MARKERS)
    if strong or generic:
        # Covers both the 200-with-markers wall and [B] the 403-with-markers
        # wall; a bare 403 (no markers) already returned False above via the
        # empty-body guard, and a marker-less non-empty 403 body falls to the
        # final return below.
        return True
    return False


def decide_ban_verdict(extracted_title, status_code, body_text) -> str:
    """[F2] EXTRACT-FIRST verdict for a phase-2 item fetch:
    ``"success"`` | ``"ban"`` | ``"neutral"``.

    Content-bearing (truthy extracted title / non-empty record) -> SUCCESS
    regardless of page markers — the classifier is NEVER reached for a page
    that extracted. Extraction empty -> ``classify_ban`` decides ban vs
    neutral (status rules + markers). Templates mirror this order; the
    appliance-prose false-ban class is protected HERE, not in the marker
    vocabulary.
    """
    if extracted_title:
        return "success"
    if classify_ban(status_code, body_text):
        return "ban"
    return "neutral"


class BanBreaker:
    """Consecutive-ban counter for a phase-2 crawl.

    ``limit`` defaults to the ``SCRAPER_BAN_ABORT_N`` env read (constructor
    arg wins so tests can pin it directly). ``limit == 0`` disables the
    breaker entirely (``tripped`` stays False — today's behavior).

    [A] ``recheck_attempted``/``recheck_ok`` record the trip-point re-probe
    so the abort metadata can state whether the wall was re-measured.
    """

    def __init__(self, limit: int | None = None):
        self.limit = ban_abort_limit() if limit is None else max(0, int(limit))
        self.bans = 0
        self.last_url = ""
        self.last_status = 0
        self.recheck_attempted = False
        self.recheck_ok = False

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
        """[F5] reset-on-neutral: a benign response — 404/gone/server-noise/
        transport-refused — proves the identity still works, so it RESETS the
        consecutive counter to 0. A dead-link-heavy crawl (ban, neutral, ban,
        neutral, ...) can therefore never trip; only back-to-back bans can."""
        self.bans = 0

    @property
    def tripped(self) -> bool:
        return self.limit > 0 and self.bans >= self.limit

    def plan_recheck(self) -> tuple[int, bool]:
        """[A] the trip-point plan: ``(cooldown_s, do_recheck)``. A cooldown
        of 0 (``SCRAPER_BAN_ABORT_RECHECK_S=0``) disables the re-probe
        entirely — the caller aborts immediately."""
        cooldown = ban_recheck_seconds()
        return cooldown, cooldown > 0

    def record_recheck(self, ok: bool) -> bool:
        """[A] consume a re-probe result. ``True`` resets the breaker (crawl
        continues); ``False`` leaves the trip standing (abort). Returns
        ``ok`` so callers can branch directly."""
        self.recheck_attempted = True
        self.recheck_ok = bool(ok)
        if ok:
            self.bans = 0
        return bool(ok)


def attempt_recheck(breaker: BanBreaker, content_fn, sleep_fn=None) -> bool:
    """[A] tail-wall recheck: cooldown sleep, then ONE fresh fetch of
    ``breaker.last_url`` via ``content_fn`` (lane-supplied closure returning
    True when the fetch extracts content / classifies non-ban). A True answer
    resets the breaker and the crawl CONTINUES; a False answer (or a
    disabled/failed recheck) leaves the trip standing so the caller aborts,
    with ``breaker.recheck_attempted``/``recheck_ok`` recorded for the abort
    metadata. Unit-testable: pass a fake ``content_fn`` + monkeypatched
    ``sleep_fn``. Returns True only when the crawl should continue.
    """
    cooldown, do = breaker.plan_recheck()
    if not do:
        # SCRAPER_BAN_ABORT_RECHECK_S=0 = off -> immediate abort; no fetch,
        # and no fake "attempted" flag (nothing was attempted).
        return False
    if sleep_fn is not None and cooldown > 0:
        sleep_fn(cooldown)
    try:
        ok = bool(content_fn(breaker.last_url))
    except Exception:
        ok = False
    return breaker.record_recheck(ok)
