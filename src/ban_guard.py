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
- [F2, refined by reviews N2] EXTRACT-FIRST: templates must extract BEFORE
  classifying, but extraction success no longer suppresses the measured
  arms — the STRONG (vendor/tech) set, the challenge-TITLE vocabulary and
  the status-alone refusals run EVEN WHEN a title extracted (an Akamai wall
  whose <h1>Access Denied</h1> becomes the "extracted" title must ban, not
  reset). Extraction success suppresses ONLY the generic small-page arm.
  The prose CTA tokens ("press and hold the POWER button") are protected by
  VOCABULARY now: they are demoted to the small-page generic set, so a
  title-bearing PDP carrying them is a success at BOTH layers;
- [F5 -> N4] reset-on-neutral, refined: ``BanBreaker`` counts CONSECUTIVE
  bans — a content-bearing success resets to 0, a classified ban increments,
  and ONLY a genuinely benign observation (404/410 / a real content-bearing
  200) resets to 0 via ``observe_neutral_reset``. Unproven observations —
  transport-refused None, bare 403, 5xx — are ``observe_neutral_no_reset``:
  they neither increment nor reset, so transport noise can no longer launder
  bans (ban, None, ban, None, ... now TRIPS).
- [A] the trip is not blind: ``attempt_recheck`` sleeps a cooldown
  (``SCRAPER_BAN_ABORT_RECHECK_S``, default 45, ``0`` = off -> immediate
  abort), re-fetches the last banned URL ONCE, and on a CONTENT-BEARING
  success answer resets the breaker so the crawl continues (a tail-wall trip
  that lifts is worth more than a terminal FAILED + a rerun into the same
  wall). [R-N4a] the pass criterion is the ``"success"`` verdict ONLY — a
  neutral re-probe (transport-refused / 5xx / bare 403 / a 404/410
  ``neutral_reset``) is NOT a lift: the wall is still unproven-lifted and
  the crawl aborts. [R-N4b] rechecks are capped at ``MAX_BAN_RECHECKS`` (2)
  per job — hard, no env override; after two re-probes the next trip aborts
  without re-probing. [R-N4c] the nav lane runs the cooldown AFTER its
  as_completed batch drains (queued workers cancelled first) so the pool
  cannot bank bans behind the sleeping consumer.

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

# [F3, refined by reviews N2/N3] PX/challenge-class markers: ban when
# present ANYWHERE in the body, whatever the page size. Every member is
# vendor/tech vocabulary a content page does not carry — the set must stay
# PROSE-SAFE because [N2] this arm now runs EVEN WHEN a title extracted:
#   "px-captcha"                 — PX widget DOM id
#   "_pxappid"                   — PX tech variable (matched lowercase)
#   "perimeterx"                 — vendor tech token
#   "akamai bot manager"         — vendor product name
#   "client side authentication" — PX challenge page title
#   "cf-chl"                     — Cloudflare challenge token (query/JS var) [N3]
#   "cf-browser-verification"    — Cloudflare verification endpoint/JS [N3]
#   "just a moment"              — Cloudflare challenge title/CTA [N3] (body-
#                                  anywhere risk: the phrase appears in prose
#                                  rarely and only large pages reach this arm
#                                  unconditionally — accepted + documented)
#   "checking your browser"      — Cloudflare/old-shield CTA [N3] (same risk note)
#   "datadome"                   — DataDome tech token [N3]
#   "kasada"                     — Kasada tech token [N3]
# "press & hold"/"press and hold" were DEMOTED to the generic set [N2]: they
# are ordinary appliance/radio/toy instruction prose ("press and hold the
# POWER button"), and with the strong arm running on title-bearing pages a
# prose token there would re-create the false-ban class F3 closed.
BAN_CHALLENGE_MARKERS = (
    "px-captcha",
    "_pxappid",
    "perimeterx",
    "akamai bot manager",
    "client side authentication",
    "cf-chl",
    "cf-browser-verification",
    "just a moment",
    "checking your browser",
    "datadome",
    "kasada",
)

# [N2] Challenge-vocabulary TITLES — exact-match (after whitespace strip +
# lowercase + trailing-punctuation strip) against the page's EXTRACTED
# title. This arm exists because the UC lane's title is JSON-LD OR the first
# <h1>: an Akamai wall whose <h1>Access Denied</h1> becomes the "extracted"
# title read as SUCCESS (breaker RESET) when extraction success suppressed
# every arm. Kept deliberately TIGHT — vendor interstitial titles only, no
# compound shapes ("Access Denied | Privacy Policy" does NOT match):
#   "access denied"          — Akamai/Apache wall (repo probe_page.html fixture)
#   "just a moment"          — Cloudflare (renders "Just a moment...")
#   "please wait"            — challenge interstitial CTA title
#   "checking your browser"  — Cloudflare/old-shield
#   "attention required"     — Cloudflare ("Attention Required! | Cloudflare"
#                              normalizes to the bare phrase via the trailing
#                              punctuation strip)
CHALLENGE_TITLES = frozenset(
    {
        "access denied",
        "just a moment",
        "please wait",
        "checking your browser",
        "attention required",
    }
)


def title_is_challenge_vocabulary(title) -> bool:
    """[N2] True when the EXTRACTED title itself is challenge vocabulary —
    the h1-fallback wall shape. Normalization: whitespace strip, lowercase,
    and a trailing-punctuation strip (Cloudflare renders "Just a moment...").
    Exact-match only: compound titles ("Access Denied | site.com") and any
    prose containing the phrase do NOT match."""
    t = str(title or "").strip().lower()
    if not t:
        return False
    t = t.rstrip(". \t…!?").strip()
    return t in CHALLENGE_TITLES


# Generic tokens: only meaningful on a SMALL page (a challenge/interstitial
# is tiny; real content that merely mentions "captcha" is not a wall). [F3]
# the demoted prose phrases live here: "access denied" (novel titles, news
# headlines, legal footers), "request blocked", "unusual traffic", "human
# challenge", "are you a robot", "please verify you are a human" (reviewer
# bodies) — a LARGE page carrying them is prose, not a wall. [N2] joined by
# the PX CTA pair "press & hold"/"press and hold" (appliance-instruction
# prose; see the strong-set note above).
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
    "press & hold",
    "press and hold",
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

# [R-N4a] the recheck PASS criterion: CONTENT-BEARING success only. Both
# verdict helpers (``decide_ban_verdict`` / ``decide_fetch_evidence_verdict``)
# produce exactly one content-bearing verdict — ``"success"`` — so a re-probe
# that comes back neutral (transport-refused / 5xx / soft-block / bare 403)
# or benign-but-empty (404/410 → ``"neutral_reset"``) is NOT a lift: the wall
# is still unproven-lifted and the crawl aborts.
RECHECK_PASS_VERDICTS = frozenset({"success"})

# [R-N4b] total rechecks per job, HARD cap — deliberately NOT env-overridable:
# a wall that survives two cooldowns + re-probes is the site's verdict, and
# each further cooldown only burns wall-clock while the site stays walled.
MAX_BAN_RECHECKS = 2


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
    """[F2, refined by reviews N2] EXTRACT-FIRST verdict for a phase-2 item
    fetch: ``"success"`` | ``"ban"`` | ``"neutral"``.

    Decision order ([N2]):
      1. strong (vendor/tech) marker anywhere in the body -> BAN ALWAYS —
         the post-F3 set is prose-safe, which is what makes running it on a
         title-bearing page correct;
      2. the extracted TITLE itself is challenge vocabulary (exact match,
         see ``title_is_challenge_vocabulary``) -> BAN — this is the arm
         that catches the h1-fallback walls (``<h1>Access Denied</h1>``);
      3. status-alone refusals (401/407/429) -> BAN — extraction success
         suppresses ONLY the generic arm, never a measured status refusal;
      4. extraction EMPTY -> ``classify_ban`` decides ban vs neutral (the
         generic small-page arm lives here, title-gated);
      5. title extracted, nothing above fired -> SUCCESS.

    The appliance-prose false-ban class is protected by the VOCABULARY (the
    prose tokens are demoted to the small-page generic set) plus this
    title-gating — not by skipping classification outright.
    """
    if body_text:
        lower = str(body_text).lower()
        if any(marker in lower for marker in BAN_CHALLENGE_MARKERS):
            return "ban"
    if title_is_challenge_vocabulary(extracted_title):
        return "ban"
    try:
        st = int(status_code or 0)
    except (TypeError, ValueError):
        st = 0
    if st in BLOCK_STATUS_CODES:
        return "ban"
    if not extracted_title:
        if classify_ban(status_code, body_text):
            return "ban"
        return "neutral"
    return "success"


def decide_fetch_evidence_verdict(evidence, soup=None, status=0) -> str:
    """[N1] requests-lane mapping for a fetch that collapsed to a falsy
    return (``None`` after ladder exhaust, or a :class:`~src.http_fetch.
    SoftBlock`). ``fetch_page`` attaches last-seen evidence to the CLOSURE
    (``fetch_page.last_fetch_evidence = {"last_status": int|None,
    "ban_detected": bool, "soft_block": bool}``, optionally ``"body"`` on the
    ban evidence); this helper turns that evidence into a breaker verdict so
    a 403 ladder exhaust (the job-2425 PX-wall shape) is no longer
    indistinguishable from transport noise.

    Returns ``"success" | "ban" | "neutral_reset" | "neutral"``:
    - a genuine soup (truthy) -> ``"success"`` (the caller still applies its
      own extract/marker refinement before feeding the breaker);
    - ``ban_detected`` with a carried body -> ``classify_ban(last_status,
      body)`` decides (the [B] delisted class — a bare marker-less 403 —
      stays out of the ban count exactly as in the classify path);
    - ``ban_detected`` WITHOUT a body -> the flag alone is the wall signal
      -> ``"ban"`` (the ladder already measured the refusal; there is no
      body to re-litigate it);
    - ``soft_block`` without the ban flag -> ``"neutral"`` (unproven — a
      challenge-shaped 200 is not proof the identity works, so never reset);
    - ``last_status`` 404/410 -> ``"neutral_reset"`` (benign, [N4]);
    - everything else (transport-refused None, bare 403, 5xx) ->
      ``"neutral"`` (NO reset, [N4]).
    """
    if soup:
        return "success"
    if not isinstance(evidence, dict) or not evidence:
        return "neutral"
    last_status = evidence.get("last_status")
    if evidence.get("ban_detected"):
        body = evidence.get("body")
        if body:
            if classify_ban(last_status, body):
                return "ban"
            # flag fired but the carried body proves otherwise (the bare-403
            # delisted class): fall through to the status classes below —
            # never a ban, and an unproven 403 does not reset [N4].
        else:
            return "ban"
    if evidence.get("soft_block"):
        return "neutral"
    try:
        st = int(last_status or 0)
    except (TypeError, ValueError):
        st = 0
    if st in (404, 410):
        return "neutral_reset"
    return "neutral"


class BanBreaker:
    """Consecutive-ban counter for a phase-2 crawl.

    ``limit`` defaults to the ``SCRAPER_BAN_ABORT_N`` env read (constructor
    arg wins so tests can pin it directly). ``limit == 0`` disables the
    breaker entirely (``tripped`` stays False — today's behavior).

    [A] ``recheck_attempted``/``recheck_ok`` record the trip-point re-probe
    so the abort metadata can state whether the wall was re-measured.
    [R-N4b] ``recheck_count`` counts rechecks ATTEMPTED this job (successes
    included) against the hard ``MAX_BAN_RECHECKS`` cap — at the cap the next
    trip aborts without re-probing.
    """

    def __init__(self, limit: int | None = None):
        self.limit = ban_abort_limit() if limit is None else max(0, int(limit))
        self.bans = 0
        self.last_url = ""
        self.last_status = 0
        self.recheck_attempted = False
        self.recheck_ok = False
        self.recheck_count = 0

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

    def observe_neutral_reset(self) -> None:
        """[N4] benign-neutral: a GENUINELY benign response — 404/410, or a
        real content-bearing 200 — proves the identity still works, so it
        RESETS the consecutive counter to 0. A dead-link-heavy crawl (ban,
        404, ban, 404, ...) can therefore never trip; only back-to-back bans
        can."""
        self.bans = 0

    def observe_neutral_no_reset(self) -> None:
        """[N4] unproven-neutral: a response that does NOT prove the identity
        alive — transport refused (None), a bare 403, a 5xx, a challenge-
        shaped 200 without markers — NEITHER increments NOR resets. Phase 4's
        catch-all reset let a transport-noise-strewn crawl launder bans
        (ban, None, ban, None, ... never tripped); only proven-benign
        responses reset now."""
        return None

    def observe_neutral(self) -> None:
        """[N4] STALE-CALLER ALIAS == ``observe_neutral_no_reset`` (NO
        reset). Phase 4's F5 semantics ("every neutral resets") were the
        reset-exploit reviews 2-3 N4 closed; any caller that has not migrated
        to the explicit classes gets the SAFE behavior — an unproven response
        must never reset the counter. Use ``observe_neutral_reset`` for the
        benign (404/410 / genuine-200) class."""
        return None

    @property
    def tripped(self) -> bool:
        return self.limit > 0 and self.bans >= self.limit

    def plan_recheck(self) -> tuple[int, bool]:
        """[A] the trip-point plan: ``(cooldown_s, do_recheck)``. A cooldown
        of 0 (``SCRAPER_BAN_ABORT_RECHECK_S=0``) disables the re-probe
        entirely — the caller aborts immediately. [R-N4b] at the hard
        ``MAX_BAN_RECHECKS`` cap (2 per job, no env override) ``do`` is False
        and the caller aborts without re-probing."""
        cooldown = ban_recheck_seconds()
        return cooldown, cooldown > 0 and self.recheck_count < MAX_BAN_RECHECKS

    def record_recheck(self, ok: bool) -> bool:
        """[A] consume a re-probe result. ``True`` resets the breaker (crawl
        continues); ``False`` leaves the trip standing (abort). Returns
        ``ok`` so callers can branch directly."""
        self.recheck_attempted = True
        self.recheck_ok = bool(ok)
        if ok:
            self.bans = 0
        return bool(ok)


def attempt_recheck(breaker: BanBreaker, verdict_fn, sleep_fn=None) -> bool:
    """[A] tail-wall recheck: cooldown sleep, then ONE fresh fetch of
    ``breaker.last_url`` via ``verdict_fn`` (lane-supplied closure returning
    the fetch's breaker VERDICT STRING — the ``decide_ban_verdict`` /
    ``decide_fetch_evidence_verdict`` vocabulary: ``"success"`` / ``"ban"`` /
    ``"neutral"`` / ``"neutral_reset"``). [R-N4a] only the CONTENT-BEARING
    ``"success"`` verdict lifts the trip; any neutral answer (transport
    refused, 5xx, bare 403, a 404/410) fails the recheck and the caller
    aborts — the wall is still unproven-lifted and resetting onto it would
    walk the crawl straight back into the same wall. A disabled recheck, an
    exhausted [R-N4b] cap, or a failed recheck leaves the trip standing, with
    ``breaker.recheck_attempted``/``recheck_ok`` recorded for the abort
    metadata. Unit-testable: pass a fake ``verdict_fn`` + monkeypatched
    ``sleep_fn``. Returns True only when the crawl should continue.
    """
    cooldown, do = breaker.plan_recheck()
    if not do:
        # SCRAPER_BAN_ABORT_RECHECK_S=0 = off, or [R-N4b] the hard cap is
        # exhausted -> immediate abort; no fetch, no count, and no fake
        # "attempted" flag (nothing was attempted).
        return False
    if sleep_fn is not None and cooldown > 0:
        sleep_fn(cooldown)
    breaker.recheck_count += 1
    try:
        verdict = str(verdict_fn(breaker.last_url) or "").strip().lower()
    except Exception:
        verdict = ""
    return breaker.record_recheck(verdict in RECHECK_PASS_VERDICTS)
