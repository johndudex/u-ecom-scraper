"""Routing function after the code-tester phase.

[ADP #6/#7 / HIP #6 / G2]
"""

import logging
import re

from ..constants import (
    BAN_ABORT_SENTINEL,
    DEAD_STATUS_CODES,
    FINAL_RETRY_SENTINEL,
    FINGERPRINT_METHOD_PREFIXES,
    MAX_REMAPS,
    MAX_TEST_RETRIES,
    SEED_STAGE_ABSENT_STAMP,
    SOFT_404_MARKERS,
    STEALTH_METHOD_PREFIXES,
    ban_abort_token,
    parse_ban_abort_token,
)
from ..state import ScrapeState

logger = logging.getLogger(__name__)


# ── [wave-93 B5] Fail-fast ban-abort transport ─────────────────────────────


def _carries_ban_abort(report, reason: str = "") -> bool:
    """True when the verdict evidence carries the ban-abort sentinel.

    Reads the same crash channels ``classify_test_failure`` reads (top-level
    ``crash_error`` + nested ``script_checks.crash_error``) plus the verdict
    reason. Deterministic — no LLM reliance.
    """
    if BAN_ABORT_SENTINEL in (reason or ""):
        return True
    if isinstance(report, dict):
        if BAN_ABORT_SENTINEL in (report.get("crash_error") or ""):
            return True
        _sc = report.get("script_checks")
        if isinstance(_sc, dict) and BAN_ABORT_SENTINEL in (
            _sc.get("crash_error") or ""
        ):
            return True
    return False


def _stamp_banned_abort_partial(state, report, ba, reason: str = "") -> None:
    """[wave-93 F7] tester-side structured partial-harvest stamp.

    The router returns bare strings and cannot write state, so the flag rides
    the job row directly (the wave-72 P1-4 ORM-stamp idiom, NO migration):
    ``job.notes`` gains a leading ``Partial harvest: …`` line and
    ``field_notes["banned_abort"]`` carries the structured dict. The finalize
    arm re-stamps with the execution run's own numbers later — this write is
    the tester-window record. Exception-safe by contract.
    """
    job_id = (state or {}).get("job_id") if isinstance(state, dict) else None
    if not job_id:
        return
    try:
        ban = dict(ba) if isinstance(ba, dict) else None
        if not ban:
            # The sentinel came from the tester's report (run_scraper appended
            # it) rather than the pre-read — parse the token instead.
            _sc = report.get("script_checks") if isinstance(report, dict) else None
            crash = (
                (report.get("crash_error") or "")
                if isinstance(report, dict)
                else ""
            )
            if isinstance(_sc, dict) and not crash:
                crash = _sc.get("crash_error") or ""
            ban = parse_ban_abort_token(crash)
        if not isinstance(ban, dict):
            return
        ban.setdefault("rows_banked", _extracted_item_count(report or {}))
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.only("notes", "field_notes").get(pk=job_id)
        line = (
            f"Partial harvest: blocked after {int(ban.get('consecutive_bans') or 0)} "
            f"consecutive bans ({int(ban.get('rows_banked') or 0)} rows banked; "
            f"last={ban.get('last_url') or ''})"
        )
        notes = job.notes or ""
        if "Partial harvest: blocked after" not in notes:
            job.notes = f"{line}\n{notes}".strip()
        merged = dict(job.field_notes or {})
        merged["banned_abort"] = {
            "consecutive_bans": int(ban.get("consecutive_bans") or 0),
            "last_url": str(ban.get("last_url") or ""),
            "last_status": int(ban.get("last_status") or 0),
            "rows_banked": int(ban.get("rows_banked") or 0),
        }
        job.field_notes = merged
        job.save(update_fields=["notes", "field_notes"])
        logger.warning(
            "route_after_testing: stamped banned_abort partial flag on job %s "
            "(rows_banked=%s) — %s",
            job_id, ban.get("rows_banked"), reason,
        )
    except Exception as exc:
        logger.debug("banned-abort partial stamp skipped (job %s): %s", job_id, exc)


def _job_created_floor(state) -> float | None:
    """[wave-93 R-N5] last-resort floor: the job row's ``created_at`` —
    ALWAYS present (``auto_now_add``), so the pre-read floor chain can never
    legitimately end at 0.0 (a 0.0 floor re-admits ANY prior job's stamped
    artifact on the site). Same -2s skew epsilon as ``_ban_preread_floor``'s
    fresh-stamp arm; ``None`` only when there is no job context or the row
    itself is unreadable (defensive — unreachable for a real job)."""
    job_id = (state or {}).get("job_id") if isinstance(state, dict) else None
    if not job_id:
        return None
    try:
        from scraper.models import ScrapeJob

        created = ScrapeJob.objects.only("created_at").get(pk=job_id).created_at
    except Exception:
        return None
    if not created:
        return None
    return max(0.0, created.timestamp() - 2.0)


def _ban_preread_floor(state) -> float:
    """[wave-93 C] mtime floor for the ban pre-read: the CURRENT tester-run
    start (``state.last_tested_at``, stamped at tester ENTRY by
    ``_invoke_code_tester``), falling back to this job's ``started_at`` (the
    ``_job_started_floor`` precedent), then to the job's ``created_at``
    ([R-N5] — always present on ScrapeJob, so the chain ends here, never at
    0.0), and only defensively to 0.0 (no job context at all).

    0.0 — not None — because a ``None`` floor re-enables ``_find_newest_output``'s
    File-Master fallback, which would launder ANY prior job's stamped output
    back into this verdict: exactly the stale-scan poisoning C removes.

    Clock-skew bound (why the -2s epsilons): the wall-clock stamps here
    (``last_tested_at``/``started_at``/``created_at``) are written by the
    celery container while the artifact ``mtime`` is written by whichever
    container runs the scraper subprocess (browser_service) — separate hosts
    in deploy can skew by a couple of seconds, so each DB-derived floor is
    relaxed by 2s rather than admitting a same-run trip artifact as stale.
    """
    lt = (state or {}).get("last_tested_at") if isinstance(state, dict) else None
    try:
        lt_f = float(lt)
    except (TypeError, ValueError):
        lt_f = 0.0
    if lt_f > 0:
        return max(0.0, lt_f - 2.0)
    floor = _job_started_floor(state)
    if floor is not None:
        return floor
    created_floor = _job_created_floor(state)
    if created_floor is not None:
        return created_floor
    return 0.0


def _inject_ban_abort_token(report, state, root: str | None = None):
    """[B5-belt] Deterministic pre-read BEFORE the classify call.

    The tester LLM may drop the sentinel ``run_scraper`` appended to its tool
    result. When the report's crash channels lack it, read the persisted
    workspace output directly (the ``_find_newest_output`` ground-truth
    precedent) and inject the token into ``report["crash_error"]`` when its
    metadata carries ``banned_abort`` — guaranteeing the strategy verdict
    even if the tester was silent. Exception-safe: any read failure leaves
    the report byte-identical.

    [wave-93 C] The scan is WORKSPACE-ONLY with an mtime floor (the current
    tester-run start): once any job trips, a floor-less scan of workspace AND
    ``scrapers/{slug}`` would let the stamped artifact poison every later
    failure classification on that site forever.

    Returns the ``banned_abort`` metadata dict when the pre-read found one
    (else None) — the [F6/F7] pass-with-flag stamp consumes it.
    """
    if _carries_ban_abort(report):
        return None
    if not isinstance(report, dict):
        return None
    slug = str((state or {}).get("site_slug") or "").strip()
    if not slug:
        return None
    try:
        import json as _json
        import os as _os

        from .run_execution import _find_newest_output

        base = root if root is not None else _os.environ.get("PROJECT_ROOT", "/app")
        path = _find_newest_output(
            _os.path.join(base, "workspace", slug),
            slug=slug,
            mtime_floor=_ban_preread_floor(state),
        )
        if not path or not _os.path.isfile(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = _json.load(fh)
        meta = (data.get("metadata") or {}) if isinstance(data, dict) else {}
        ba = meta.get("banned_abort") if isinstance(meta, dict) else None
        if not isinstance(ba, dict):
            return None
        token = ban_abort_token(
            int(ba.get("consecutive_bans") or 0),
            str(ba.get("last_url") or ""),
            last_status=int(ba.get("last_status") or 0),
        )
        crash = report.get("crash_error") or ""
        report["crash_error"] = ((crash + "\n") if crash else "") + token
        logger.warning(
            "route_after_testing: injected ban-abort sentinel from persisted "
            "output %s — %s", path, token,
        )
        return ba
    except Exception as exc:
        logger.debug("ban-abort pre-read skipped: %s", exc)
        return None

# Strategies where "0 items extracted" means ACCESS failed (the strategy can't
# reach the content) — switch strategy, don't retry the same one.
_HTTP_LIKE_STRATEGIES = {
    "http_requests", "internal_api", "api", "requests", "shopify_api",
    "http_navigation",
}
_TRACEBACK_RE = re.compile(
    # any Python exception/warning name (NameError, RecursionError, PlaywrightError, …).
    # is_timeout takes precedence so TimeoutError is treated as access, not code-bug.
    r"\b\w*(?:Error|Exception|Warning)\s*:",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"\btimed?\s*out\b|\btimeout\b|\bexceeded\b", re.IGNORECASE)
_BLOCKED_RE = re.compile(
    r"\b(blocked|forbidden|403|captcha|access denied|unavailable|oop[s]!|"
    r"robot|rate[\s-]?limit)\b",
    re.IGNORECASE,
)
# [A1] An explicit 429 / too-many-requests: the site rate-limited the window.
# Distinct from _BLOCKED_RE's "rate limit" token — this keys on the status
# code / reason phrase so a throttled test run routes to a same-draft re-test
# instead of a strategy switch or a code fix.
_RATE_LIMITED_RE = re.compile(r"\b429\b|too many requests", re.IGNORECASE)
# Playwright/Selenium "element not found" crashes — unambiguous CODE bugs (a
# wrong selector), NOT access/strategy failures. Without this they fall through
# to the generic "no items extracted — likely wrong strategy" branch and the
# cascade abandons a viable strategy (e.g. locumtenens Playwright crash on a
# non-existent `select[name='Specialties']`).
_SELECTOR_CRASH_RE = re.compile(
    r"failed to find element|eval_on_selector|query_selector|"
    r"element.{0,20}not found|no element found|locator.{0,20}not found|"
    r"waiting for selector|unable to find element",
    re.IGNORECASE,
)
# [T1.4/wave-13] The draft file itself is missing — the tester ran `python
# scraper_draft.py …` against a file that was never written (writer no-op) or
# was destroyed (wipe/re-drive race). ANCHORED on scraper_draft.py: a bare
# "No such file" is any ENOENT (input_urls.json, a probe artifact) and must
# NOT route here. 58% of the campaign's test verdicts were missing-draft
# cycles — as a strategy verdict they mis-swap rungs; as its own class they
# route to a draft re-generation (code_writer) that touches neither the
# strategy ladder nor the fix budget.
_ABSENT_DRAFT_RE = re.compile(
    r"scraper_draft\.py[^,\n]{0,80}(?:no such file|can't open|does not exist|not found)"
    r"|(?:no such file|can't open)[^,\n]{0,80}scraper_draft\.py"
    r"|scraper_draft\.py.{0,60}was never (?:generated|written)",
    re.IGNORECASE,
)
# [wave-71 W1iii] Browser LAUNCH/death failures are ENVIRONMENT, not code
# (1637 seq 195/197/201: pthread_create ENOMEM at browserType.launch — and
# seq 205's router text said "environment, not code" while still consuming
# fix budget). Deliberately NOT in browser_http._INFRA_MARKERS: that tuple
# feeds the park route + the tester's infra-issue census, and park is the
# wrong medicine for a launch problem (a bounded retest is the right one).
# Launch-anchored timeout forms are matched explicitly so a plain navigation
# "Timeout 30000ms exceeded" keeps the strategy-timeout classification.
_LAUNCH_FAILURE_RE = re.compile(
    r"failed to launch"
    r"|pthread_create"
    r"|resource temporarily unavailable"
    r"|target (?:page, context or browser )?(?:has been )?(?:crashed|closed)"
    r"|browser (?:has been )?closed"
    r"|executable doesn'?t exist"
    r"|exceeded.*during (?:the )?browser(?:Type)?\.?launch"
    r"|during browserType\.launch"
    r"|launch .*exceeded.*timeout",
    re.IGNORECASE,
)
# [wave-93.4 B1] DRIVER/RELAY transport death = environment, not code
# (prod 2579 cycles 1-3: UC driver died ~72s in on a refused driver port;
# relay preflight FAILED / UcRelayUnavailable on all launch attempts).
# Deliberately NOT in browser_http._INFRA_MARKERS: that tuple feeds the
# report-level park + infra census, and a single dead run wants the wave-71
# bounded retest, not a park. Anchors are loopback/driver/relay SPECIFIC so a
# draft's "Connection refused" to the TARGET SITE stays a code/strategy
# signal (_TRACEBACK_RE / zero-item arms keep it). A bare
# InvalidSessionIdException is deliberately NOT matched here — a
# driver-quit-then-use is a DRAFT bug and must keep its writer cycle.
_TRANSPORT_DEATH_RE = re.compile(
    r"ucrelayunavailable"                                   # template raise (no Error suffix — _TRACEBACK_RE misses it)
    r"|uc relay unavailable"                                # template message :428/:452
    r"|uc relay preflight failed"                           # template :328/:338 + runner :580/:594 declines
    r"|uc relay staging (?:declined|unavailable)"           # runner :591/:599/:604 staging declines
    r"|maxretryerror[^\n]{0,160}/session/"                  # urllib3 pool hitting the webdriver WIRE endpoint (/session/<id>) — a target-site MaxRetryError never carries /session/
    r"|(?:127\.0\.0\.1|localhost|\[::1\])[^\n]{0,160}(?:connection\s?refused|econnrefused|connectionrefusederror|max retries exceeded)"
    r"|(?:connection\s?refused|connectionrefusederror|econnrefused)[^\n]{0,160}(?:127\.0\.0\.1|localhost)"
    r"|(?:chromedriver|geckodriver|msedgedriver)[^\n]{0,120}(?:refused|died|not reachable|has exited|unexpectedly exited)"
    r"|webdriverexception[^\n]{0,160}(?:not reachable|cannot connect|devtoolsactiveport|refused|disconnected|tab crashed)"
    r"|devtoolsactiveport file doesn'?t exist"
    r"|chrome not reachable"
    r"|(?:cannot connect to the (?:chromedriver|driver))",
    re.IGNORECASE,
)
# [wave-93.4 P1 §1c] HARNESS vocabulary — the staged seed file is missing for
# the mode. Two channels, both classing "harness":
#   1. SEED_STAGE_ABSENT_STAMP (imported from ..constants) — the honesty stamp
#      run_scraper emits when a url_list run starts with NO seed at all (the
#      heal's write-failure path is indistinguishable to the caller, so the
#      check keys on the PREFIX; consumed in derive_complaint_classes step 2).
#   2. _SEED_MISSING_RE — the FileNotFoundError vocabulary (the prod-2579 c3
#      shape). ANCHORED on the canonical staged seed name only: a draft
#      misreading a DIFFERENT path stays "code".
_SEED_MISSING_RE = re.compile(
    r"input_urls\.json[^,\n]{0,120}(?:no such file|not found|does not exist"
    r"|filenotfounderror)"
    r"|(?:filenotfounderror|no such file|can't open)[^,\n]{0,120}input_urls\.json",
    re.IGNORECASE,
)
# [wave-93.4 P1 §1c] The tester's own zero-discovery CLAIM. Only decisive
# under DIVERGENCE (items extracted this window while discovery claimed 0) —
# a proven-yield window contradicts the claim, so the claim is a link-
# extraction BUG (code), never a wall.
_ZERO_DISCOVERY_CLAIM_RE = re.compile(
    r"\b(?:discovery|phase\s*1)[^,\n]{0,60}\b(?:returned|found|yielded|produced)?\s*0\b"
    r"|\b0\s+(?:urls?|links?|item urls?)\b",
    re.IGNORECASE,
)


def _remap_proven_dead(state: dict, fields: list) -> bool:
    """[wave-32 C2] True when EVERY named failing field's mapping was PROVEN
    dead on a full-fidelity render (field_verification wrote
    ``tested="empty"`` under ``render_provenance="full"``). A stale verdict
    (provenance not full — e.g. the write-time gate downgraded it or the
    mapping is fresh) or an untested mapping keeps the remap alive: the
    denial fires only when re-mapping demonstrably cannot create a source.
    """
    if not fields:
        return False
    analysis = state.get("content_analysis") or state.get("product_analysis") or {}
    entries = analysis.get("fields") if isinstance(analysis, dict) else None
    if not isinstance(entries, dict):
        return False
    checked = 0
    for name in fields:
        info = entries.get(name) if isinstance(entries, dict) else None
        if not isinstance(info, dict):
            return False
        checked += 1
        if not (
            info.get("tested") == "empty"
            and info.get("render_provenance") == "full"
        ):
            return False
    return checked > 0


_PROBE_VERB_RE = re.compile(
    r"\b(checked|probed|sampled|verified|examined)\b", re.IGNORECASE,
)
# [wave-72 e2e, local 721] the contract rule also arrives as a NOUN phrase —
# "Evidence (>=3 samples per NOT-available rule):" — the verb arm alone
# rejected a REAL artifact. Second quantifier arm, contract-shaped.
_PROBE_CONTRACT_COUNT_RE = re.compile(
    r"(?:>=?\s*\d+\s*samples?)"
    r"|(?:\b\d+\s+(?:distinct\s+)?(?:pdps?|samples?|products?|items?|urls?|looks?|codes?|cards?|pages?)\b)"
    r"|(?:\bon all (?:three|four|five|six|seven|eight|nine|ten)\b)",
    re.IGNORECASE,
)
_PROBE_COUNT_RE = re.compile(
    r"\b(\d+|three|four|five|six|seven|eight|nine|ten)\b", re.IGNORECASE,
)
_PROBE_IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{3,}")
# Digit-bearing tokens are sample-code shaped WHEREVER they appear (ml2010,
# sy8407 — local 721 glues its third code into running prose past any
# segment cap). Non-digit words only count inside BARE comma-list segments —
# the 1669 style list ("sy8407, ml2010, winona, ...") whose members may be
# pure-alpha (winona, landon).
_PROBE_CODE_TOKEN_RE = re.compile(
    r"\b(?=[A-Za-z0-9_.\-]*\d)[A-Za-z0-9][A-Za-z0-9_.\-]{3,}\b"
)
# A segment qualifies as an identifier-list member only when it is a bare
# token (letters/digits/space/underscore/dot/hyphen/dash) — prose segments
# ("Checked 3 PDPs: sy8407") carry ':' or quotes and are excluded, so the
# verb words themselves never inflate the distinct-identifier count.
_PROBE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_ .\-—–]{0,25}$")


def _probe_quantified(notes: str) -> bool:
    """The quantifier HALF of the probe floor: a contract-shaped count OR a
    sentence carrying a probe verb AND a count (see _proven_probe_notes)."""
    text = str(notes or "")
    if not _PROBE_CONTRACT_COUNT_RE.search(text):
        return any(
            _PROBE_VERB_RE.search(sentence) and _PROBE_COUNT_RE.search(sentence)
            for sentence in re.split(r"[.\n!?]", text)
        )
    return True


def _sibling_probe_evidence(entries: dict, field: str) -> bool:
    """[wave-72 e2e #2, local 722] Sibling-coherent sample evidence.

    The REAL 722 analyzer verified five not-available fields on the SAME
    4 named PDPs but wrote the sample identities into only SOME entries'
    notes — currency/original_price carry the quantified claim without
    repeating the codes. A SIBLING entry of the same analysis that passes
    the FULL floor (anchor-free + quantifier + >=3 named idents) proves
    the probe set was real and named; the field inherits it. A lazy
    analysis has no code-bearing sibling, so the lazy-prose pin holds.
    Anchor-free is required of the sibling: a MAPPED field's named items
    are extraction targets, not probe samples.
    """
    for name, info in entries.items():
        if name == field or not isinstance(info, dict):
            continue
        anchor = (
            info.get("selector") or info.get("api_path")
            or info.get("api_fallback_path") or info.get("jsonld_key")
            or info.get("attribute") or ""
        )
        if str(anchor).strip():
            continue
        if _proven_probe_notes(str(info.get("notes") or "")):
            return True
    return False


def _proven_probe_notes(notes: str) -> bool:
    """[wave-72] Deterministic floor for NOT-available evidence.

    Always-on has no kill switch left, so lazy prose ("no price on this
    site") must NOT exempt. BOTH required (P0-2):
    (i) probe quantifier — a contract-shaped count ("6 distinct PDPs",
    ">=3 samples", "on all four") OR a sentence carrying a probe verb AND a
    count — validated against BOTH real vocabularies: prod-1669 ("Checked
    6 distinct PDPs: …") and local-721 ("Evidence (>=3 samples per
    NOT-available rule): …", .opencode/agents/product-analyzer.md:120-137);
    (ii) >=3 DISTINCT identifier tokens: digit-bearing code tokens count
    anywhere; non-digit words only inside bare comma-list segments (the
    real vocabulary is style codes/SKUs, NOT URLs).
    """
    text = str(notes or "")
    if not text.strip():
        return False
    if not _probe_quantified(text):
        return False
    idents = set()
    for segment in re.split(r"[,;]", text):
        seg = segment.strip()
        if not _PROBE_SEGMENT_RE.match(seg):
            continue
        m = _PROBE_IDENT_RE.search(seg)
        if m:
            idents.add(m.group(0).lower())
    idents.update(m.group(0).lower() for m in _PROBE_CODE_TOKEN_RE.finditer(text))
    return len(idents) >= 3


def _field_documented_unavailable(state: dict, field: str) -> bool:
    """[wave-71 W1i, wave-72 always-on] The analyzer's PROVEN not-available
    evidence contract.

    Prod 1637/1669 (truesociety): the product-analyzer PROVED the site
    publishes no price — sampled PDPs named in ``notes``, NO anchor — yet
    the router chased the null column through the full cascade to a 0-row
    cleanup (185 writer calls, ~9.6M input tokens). A field the analyzer
    declined to map because the site does not publish it is not a mapping
    bug; burning writer cycles on it cannot create the content.

    Always-on since wave-72 (SCRAPER_FIELD_UNAVAIL_EXEMPT removed): the
    load-bearing gate is the evidence floor itself (``_proven_probe_notes``).

    Evidence contract (.opencode/agents/product-analyzer.md:120-137):
    - NO extraction anchor (selector/api_path/api_fallback_path/jsonld_key/
      attribute all empty — the :1548-1552 idiom): a MAPPED field can always
      be re-anchored, so it never exempts;
    - no ``resolved_value`` (a concrete value contradicts "unavailable");
    - probe-floor evidence: the field's ``notes`` OR the analysis-level
      ``not_available_fields[field].evidence`` passes ``_proven_probe_notes``;
    - ``tested`` carries NO live-render verdict: "verified"/"empty"
      disqualify (the render outranks analyzer prose). "skipped" on an
      anchor-free entry is NO verdict — pre-wave-72 field_verification
      stamped it unconditionally, so treating it as live would keep the
      exemption permanently inert on poisoned artifacts (the real 1669
      artifact carries tested="skipped"). Healing, not weakening: anchored
      fields can still be re-stamped by a later render. Boolean False is
      the analyzer's own UNPROVEN marker; boolean True would claim a live
      verification the render never wrote.
    """
    analysis = state.get("content_analysis") or state.get("product_analysis") or {}
    entries = analysis.get("fields") if isinstance(analysis, dict) else None
    if not isinstance(entries, dict):
        return False
    info = entries.get(field)
    if not isinstance(info, dict):
        return False
    anchor = (
        info.get("selector") or info.get("api_path")
        or info.get("api_fallback_path") or info.get("jsonld_key")
        or info.get("attribute") or ""
    )
    if str(anchor).strip():
        return False
    if info.get("resolved_value"):
        return False
    tested = info.get("tested")
    if isinstance(tested, str):
        if tested.strip().lower() in ("verified", "empty"):
            return False
        # "skipped" on an anchor-free entry: no verdict (artifact healing).
    elif tested is False:
        # [contract :136-137] the analyzer's UNPROVEN marker — a
        # not-available claim beside it violates the contract.
        return False
    # tested=True on an ANCHOR-FREE entry is the analyzer's own
    # verified-by-probe marker (contract output examples :261/:276), NOT a
    # render verdict — the render writes strings, and since wave-72 P0-1a
    # it no longer stamps anchor-free entries at all. No opinion here; the
    # notes floor carries the proof. [wave-72 e2e, local 721: the REAL
    # artifact carries tested=true — commit-1's boolean disqualifier
    # rejected genuine evidence.]
    if _proven_probe_notes(str(info.get("notes") or "")):
        return True
    # [wave-72 e2e #2, local 722] Sibling-coherent evidence: the field's own
    # notes carry a quantified probe claim (they are honest about WHAT was
    # checked) and a sibling entry of the same analysis names the samples —
    # one probe set, per-field notes ellipsis. The identity floor stays
    # load-bearing AT THE ANALYSIS LEVEL.
    if _probe_quantified(str(info.get("notes") or "")) and _sibling_probe_evidence(
        entries, field
    ):
        return True
    nav = analysis.get("not_available_fields")
    if isinstance(nav, dict):
        ev = nav.get(field)
        if isinstance(ev, dict):
            return _proven_probe_notes(str(ev.get("evidence") or ""))
    return False


def _effective_missing_core(state: dict, missing_core):
    """[wave-71 W1i, wave-72 always-on] The veto-driving value: None when
    EVERY dead core column is documented-unavailable, else the raw
    ``missing_core``.

    Fail-closed on the first non-exempt dead column — whichever registry
    order surfaces it (the R1 kill: documenting only the FIRST dead column
    must not exempt a second, undocumented one).
    """
    if not missing_core:
        return missing_core
    page_type = (state.get("page_type") or "product").lower()
    try:
        from src.field_mapping import core_judged_set, union_output_fields

        cfg = state.get("content_type_config") or {}
        core_order = core_judged_set(
            union_output_fields(state),
            page_type,
            cfg.get("core_field_names") if isinstance(cfg, dict) else None,
        )
    except Exception:
        return missing_core
    if not core_order:
        return missing_core
    readable, dead = _artifact_core_coverage(state, core_order)
    if not readable or not dead:
        return missing_core
    # [wave-72 Path B] the UNION: analyzer-documented ∪ empirically declared.
    declared = _declared_unavailable_set(state)
    if all(
        _field_documented_unavailable(state, str(f)) or str(f) in declared
        for f in dead
    ):
        logger.warning(
            "route_after_testing: core field(s) %s documented unavailable in "
            "content_analysis (no anchor, samples in notes) — exempting from "
            "severity force and rescue vetoes",
            ", ".join(str(f) for f in dead),
        )
        return None
    return missing_core


def _extracted_item_count(report: dict) -> int:
    """Best-effort count of items the scraper actually extracted.

    Reads both top-level AND nested under ``results`` — code-tester writes
    ``successful_extractions`` nested in ``results`` (code-tester.md:99-100), so
    a top-level-only read returns 0 for a successful extraction and misroutes a
    viable strategy to "no items extracted" (the uindex false strategy-switch
    bug). The sibling _core_field_zero_coverage already reads the nested path.
    """
    results = report.get("results") if isinstance(report, dict) else None
    for key in ("successful_extractions", "extracted_items", "item_count"):
        v = report.get(key)
        if v is None and isinstance(results, dict):
            v = results.get(key)
        if isinstance(v, (int, float)) and v:
            return int(v)
    sp = report.get("sample_products") or []
    if sp:
        return len(sp)
    so = report.get("sample_output") or {}
    if isinstance(so, dict):
        for v in so.values():
            if isinstance(v, list):
                return len(v)
    return 0


# Discovery-coverage gate (Phase 3). Tier 1 stop_reasons that mean the scraper
# GAVE UP (errors / blocks / rate-limiting), NOT exhausted the source. A boolean
# ``exhausted`` would have passed these — the H4 false-pass the gate exists to stop.
# ``empty_first_page`` ([job-58 birkenstock]) is the zero-URL run with no hard
# error: an anti-bot challenge/consent wall served with HTTP 200 yields zero
# product links, which the template loop misread as a genuine end-of-catalog.
# ``empty_render`` ([jobs 83/88]) is the browser-tier sibling: every session
# rendered an EMPTY page (200 OK, zero links) — a soft wall, never a catalog end.
# Its absence here let the anti-bot downgrade rewrite the tester's
# ``target: "strategy"`` verdict into ``scraper`` (job 83).
_COVERAGE_FAIL_STOP_REASONS = {
    "navigate_error", "dedup_flat", "empty_first_page", "empty_render",
    # [wave-19 T1.2] The probe's identity escalation re-ran the discovery at
    # the next configured proxy tier and it STILL yielded nothing — every
    # network identity this deployment can wear is blocked.
    "all_tiers_blocked",
    # [wave-24 W24-3] Browser-service backpressure (our own 429) is a
    # coverage wall too — the router's _cov_reason consumers (ground-truth
    # veto, anti-bot exemption) must see it consistently. classify's throttle
    # guard still outranks this set, so the "retest" lane is unchanged.
    "navigate_throttled",
    # [wave-57 class 3] job-1082 wonderbly: the listing is a client-rendered
    # shell (zero parseable item anchors) whose client-side pagination
    # re-serves the SAME document — the "exhaustion" was starvation with a
    # transport cause. A field-PASS on the 2-link salvage must fall through
    # to the strategy cascade (browser lane / algolia-first), not ship.
    # Deliberately NOT in _ACCESS_WALL_STOP_REASONS: a transport flip CAN
    # fix this — it is a strategy-class wall, not infra.
    "client_shell_duplicate",
}

# [wave-24 W24-3] Infra-class discovery walls: no writer cycle can fix these
# (prod 393 burned three ~1800s writer turns against throttling/tier-blocks).
# Explicitly OUT: ``navigate_unavailable`` (own park/resume lane — counting it
# would FAIL jobs the gateway killed), ``dedup_flat`` / ``phase1_skipped`` /
# ``malformed_discovery_urls`` (code bugs wearing a FAIL label), and
# ``soft_block``/``captcha``/``sitemap_*`` (not stop_reasons at all).
_ACCESS_WALL_STOP_REASONS = {
    "navigate_throttled", "all_tiers_blocked", "empty_render",
    "empty_first_page", "navigate_error",
}


def _discovery_coverage_failure(report: dict, state: ScrapeState | None = None) -> str | None:
    """Return a short reason if discovery coverage is insufficient, else None.

    Reads ``test_report.discovery_coverage`` (code_tester copies it from the
    scraper output's ``metadata.discovery_coverage``). Tier 1 (always on, fully
    generic): ``stop_reason`` in {navigate_error, dedup_flat, empty_first_page}
    → the scraper stopped due to errors/blocks/rate-limiting, NOT exhaustion.

    ``state`` (optional trailing kwarg — all single-arg callers stay valid)
    scopes the one ambiguous signal: ``navigate_error`` on a run that EXTRACTED
    items AND satisfied its declared scope (firstn/filter/scope_value) is
    advisory, not a veto — the scraper reached what was asked of it (job-118
    class: 20/20 extracted under firstn against a 1000+-item catalogue). The
    zero-URL stop reasons (empty_first_page/empty_render/dedup_flat) stay
    UNCONDITIONAL — they carry no items and no scope can excuse zero.

    Returns None when discovery didn't run or signals are absent — the gate is a
    NO-OP on missing data (never blocks).
    """
    if not isinstance(report, dict):
        return None
    cov = report.get("discovery_coverage")
    if not isinstance(cov, dict) or not cov.get("ran_phase1", True):
        return None
    stop_reason = cov.get("stop_reason")
    if stop_reason in _COVERAGE_FAIL_STOP_REASONS:
        if stop_reason == "navigate_error" and state is not None:
            _extracted = _extracted_item_count(report)
            _scope = (state.get("scope") or "").strip().lower()
            _scope_satisfied = _scope in ("firstn", "filter") or bool(
                (state.get("scope_value") or "").strip()
            )
            if _extracted > 0 and _scope_satisfied:
                return None
        return f"discovery {stop_reason} (gave up, not exhausted)"
    return None


def _remediation_scraper_diagnosis(report: dict) -> str | None:
    """Concrete tester diagnosis naming the CODE as the fix target [wave-20 T1].

    Jobs 359/360: the tester ran the draft, isolated the bug (inert JSON-LD
    parse; a mode gate that ignores discovery flags) and wrote
    ``remediation.target: "scraper"`` with a concrete field — and the
    classifier overrode that expert diagnosis with the zero-item /
    coverage-failure heuristics, strategy-switched, and the writer
    regenerated near-identical drafts against the same context until a gate
    killed the job. A diagnosis counts as concrete when it carries a
    ``field``, a ``fix``, non-empty ``issues``, or — [wave-93.1 W93.1-4b] —
    the PLURAL channels the production tester actually writes: a non-empty
    ``fields`` list or a non-empty ``reason`` (job 2482 round 3: 12/12 rows
    extracted, an explicit "fix the draft's discovery truncation, do NOT
    switch strategy" verdict — and the navigate_error coverage heuristic
    strategy-switched anyway, one discovery-retry from PASS). A bare
    ``{"target": "scraper"}`` still changes nothing (guards the heuristic's
    "strategy never got a fair window" concern).
    """
    if not isinstance(report, dict):
        return None
    rem = report.get("remediation")
    if not (isinstance(rem, dict) and rem.get("target") == "scraper"):
        return None
    field = str(rem.get("field") or "").strip()
    if field:
        return field
    fix = str(rem.get("fix") or "").strip()
    if fix:
        return fix
    issues = report.get("issues")
    if isinstance(issues, list) and issues:
        first = issues[0]
        msg = (
            (first.get("message") or first.get("description") or "")
            if isinstance(first, dict)
            else str(first)
        )
        if msg.strip():
            return msg.strip()
    # [wave-93.1 W93.1-4b] the plural/verdict channels (yeti-class testers).
    fields = rem.get("fields")
    if isinstance(fields, (list, tuple)) and fields:
        joined = ", ".join(str(f) for f in fields).strip()
        if joined:
            return joined
    reason = str(rem.get("reason") or "").strip()
    if reason:
        return reason
    return None


def classify_test_failure(
    report: dict, strategy: str, state: ScrapeState | None = None
) -> tuple[str, str]:
    """Classify a failed test into an action + reason.

    Returns (action, reason) where action ∈ {"strategy", "scraper", "mapping",
    "refine", "retest", "absent", "park_unhealthy", "pass"}:
    - "strategy": access/strategy-class failure → switch strategy (timeout, 0-item
      http/api run, blocked). The current strategy can't reach the content.
    - "scraper": a code bug (Python traceback, not a timeout) → fix the scraper.
    - "mapping": items extracted but a core field is at ~0% → re-map (caller checks).
    - "refine": items extracted, fields mostly present, low quality → tweak.
    - "retest": the run is UNPROVEN coverage (429 / browser-service throttle /
      transient render block) — re-test the SAME draft, no strategy switch and
      no code change. Neither the strategy nor the code was on trial.
    - "absent": [T1.4] the draft file itself never existed for this run — a
      draft re-generation, not a strategy verdict.
    - "park_unhealthy": [wave-16 B3] browser_service itself was DOWN during the
      run (stop_reason=navigate_unavailable) — the router picks retest vs park.
    - "pass": [wave-93 F6] ban-abort sentinel with REAL rows banked — a
      PASS-with-flag verdict: the router routes it to the clean-PASS
      destination (field_confirmation) and stamps the F7 structured flag.

    ``state`` (optional trailing kwarg) only scopes the navigate_error coverage
    signal; every existing two-arg caller is unchanged.

    Deterministic — used as a guard that can override code_tester's LLM diagnosis.
    """
    crash = (report.get("crash_error") or "") if isinstance(report, dict) else ""
    # code_tester nests crash info at script_checks.crash_error (not top-level).
    # Without this fallback, AttributeError tracebacks are invisible to the
    # classifier → misclassified as "low quality" instead of "code error".
    if not crash and isinstance(report, dict):
        _sc = report.get("script_checks")
        if isinstance(_sc, dict):
            crash = _sc.get("crash_error") or _sc.get("error_message") or ""
    # [wave-93 B5/C10] Fail-fast ban abort: the draft measured N consecutive
    # bans and exited 2 with a partial artifact. TOP placement is load-
    # bearing: "blocked" appears in the sentinel text, so any lower placement
    # lets _BLOCKED_RE (zero-item-blocked arm) or an LLM "scraper got
    # blocked" remediation steal the verdict; the launch/selector/429 arms
    # below would likewise misread it.
    # [wave-93 F6/D] the arm is item- and status-aware:
    #   sentinel + last_status=429 → "retest" (D: the UNPROVEN-window
    #     family — same action/vocabulary as the launch-death and rate-limit
    #     arms below; back off and re-test the SAME draft, never a strategy
    #     switch, regardless of the row count);
    #   sentinel + rows > 0 → "pass" (F6 PASS-with-flag: the sample banked
    #     REAL rows before the wall — strategy-switching would burn
    #     uc_residential where the old rc=0-with-rows shape likely PASSED;
    #     the router routes "pass" to field_confirmation and stamps the F7
    #     flag);
    #   sentinel + 0 rows → "strategy" (today's verdict: the current
    #     transport cannot reach the content).
    items = _extracted_item_count(report or {})
    if BAN_ABORT_SENTINEL in crash:
        _ban_last = re.search(r"last_status=(\d{1,3})", crash)
        if _ban_last and int(_ban_last.group(1)) == 429:
            return (
                "retest",
                f"banned_abort with last_status=429 — rate limited at the "
                f"abort window, back off and re-test ({crash[:80]})",
            )
        if items > 0:
            return (
                "pass",
                f"banned_abort partial harvest — {items} rows banked before "
                f"the wall ({crash[:120]})",
            )
        return (
            "strategy",
            f"banned_abort — site blocked the transport mid-crawl ({crash[:120]})",
        )
    is_absent_draft = bool(_ABSENT_DRAFT_RE.search(crash))
    is_timeout = bool(_TIMEOUT_RE.search(crash))
    is_blocked = bool(_BLOCKED_RE.search(crash))
    is_rate_limited = bool(_RATE_LIMITED_RE.search(crash))
    is_traceback = bool(_TRACEBACK_RE.search(crash)) and not is_timeout
    is_selector_crash = bool(_SELECTOR_CRASH_RE.search(crash))
    strat = (strategy or "").strip()
    is_http_like = strat in _HTTP_LIKE_STRATEGIES
    # W8: discovery stopped on browser-service backpressure (429 throttle).
    _cov_dc = report.get("discovery_coverage") if isinstance(report, dict) else None
    is_throttled = (
        isinstance(_cov_dc, dict) and _cov_dc.get("stop_reason") == "navigate_throttled"
    )

    # [wave-71 W1iii] Browser LAUNCH/death = environment, not code. FIRST —
    # before the selector arm: a dead browser proves nothing about any
    # selector. The Error-shaped spill text on a launch failure matches
    # _TRACEBACK_RE, so without this arm the classifier said "scraper" and
    # burned fix budget on code that was fine (1637 seq 205).
    if _LAUNCH_FAILURE_RE.search(crash):
        return (
            "retest",
            f"browser launch/death — environment, not code ({crash[:80]})",
        )

    # [wave-93.4 B1] Driver/relay TRANSPORT death = environment, not code
    # (same medicine + same consumer as the launch arm above: capped-2 retest,
    # budget untouched; prod 2579 burned a writer cycle per dead driver).
    if _TRANSPORT_DEATH_RE.search(crash):
        return (
            "retest",
            f"browser/driver transport died — environment, not code "
            f"({crash[:80]})",
        )

    # Code bug: a wrong CSS selector — the strategy is fine, the selector is
    # wrong. This MUST be checked before the access/strategy branches below,
    # otherwise a selector crash on a viable browser strategy gets misrouted to
    # "switch strategy" and the cascade abandons the only working approach.
    if is_selector_crash:
        return ("scraper", f"selector crash — element not found ({crash[:80]})")

    # [T1.4] Missing draft ≠ strategy verdict. Checked before every crash
    # classifier: no strategy rung, code fix, or retest can act on a run whose
    # subject file was never on disk. The router owns the counter + cap.
    if is_absent_draft:
        return ("absent", f"scraper_draft.py missing at test time ({crash[:100]})")

    # [A1] An explicit 429/too-many-requests is neither a strategy verdict nor
    # a code bug — the site rate-limited the window. Re-test the same draft
    # after a backoff (the router owns the backoff + the retest cap). Checked
    # before the zero-item branches for the same reason as is_throttled below.
    if is_rate_limited:
        return ("retest", f"rate limited (429) — back off and re-test ({crash[:80]})")

    # Browser-service backpressure: a run stopped by a 429 throttle is UNPROVEN
    # coverage, not a verdict on the strategy or the code. It must be checked
    # BEFORE the zero-item branches — a throttled run completes cleanly (no
    # traceback), so `items == 0 and is_http_like` would strategy-switch (the
    # strategy never got a fair window), and omitting "navigate_throttled" from
    # the coverage-FAIL set would otherwise just fall through to "refine"
    # (code_writer tweaking field mappings on a zero-item run — equally wrong).
    if is_throttled:
        return (
            "retest",
            (
                "navigate throttled (browser-service backpressure) — re-test, "
                "no strategy switch"
            ),
        )

    # [wave-16 B3] Discovery stopped because browser_service /navigate itself
    # was down (stop_reason=navigate_unavailable) — an INFRA verdict, not a
    # strategy or code one. Checked before the zero-item branches for the same
    # reason as is_throttled: a downed gateway would otherwise read as
    # "{strat} returned no items" and strategy-switch. The ROUTER decides
    # between an immediate retest (gateway healthy again) and parking the job.
    if (
        isinstance(_cov_dc, dict)
        and _cov_dc.get("stop_reason") == "navigate_unavailable"
    ):
        return (
            "park_unhealthy",
            "browser-service unavailable during discovery — park for "
            "auto-resume, no strategy switch",
        )

    # Access/strategy-class: the strategy can't reach the content.
    if is_timeout and strat in ("playwright", "stealth_browser", "seleniumbase_uc", ""):
        return ("strategy", f"playwright timed out ({crash[:80]})")
    # [wave-20 T1] The tester RAN the draft and named the code as the fix
    # target with a concrete diagnosis — that outranks the zero-item and
    # discovery-coverage verdicts below (jobs 359/360), but NOT the
    # unproven-run guards above (selector crash / absent draft / 429 /
    # throttle / gateway-down). Placement note: this must also precede the
    # ``_discovery_coverage_failure`` return further down — 360's cycle 2
    # extracted 1 seed item, so its verdict came from the coverage branch.
    _tester_diag = _remediation_scraper_diagnosis(report if isinstance(report, dict) else {})
    if _tester_diag:
        return ("scraper", f"tester diagnosis: {_tester_diag[:80]}")
    # [wave-20 T2] The probe stamped ``phase1_skipped``: the draft skipped
    # its own Phase 1 (an invented mode gate returned on the seed file, job
    # 360 marimekko). That is a CODE verdict — targeted fix — never a
    # strategy-switch. Deliberately NOT in ``_COVERAGE_FAIL_STOP_REASONS``:
    # that set means the SITE blocks discovery; this one means the code
    # never looked.
    if isinstance(report, dict):
        _skcov = report.get("discovery_coverage")
        if (
            isinstance(_skcov, dict)
            and str(_skcov.get("stop_reason") or "") == "phase1_skipped"
        ):
            return ("scraper", "discovery: draft skipped Phase 1 (phase1_skipped)")
    # [wave-48 T4] Known-yield gap (job 1082 class): the source provably
    # offers more than discovery shipped (probe-measured client-rendered
    # shell, or an honest traverse reaching a rich listing). The current
    # http_requests approach cannot see the content — switch strategy.
    # Placement: AFTER the unproven-run guards (throttle/gateway-down
    # outrank — a throttled run's low yield proves nothing) and read from
    # the report stamp so the two-arg caller in graph._decide_strategy
    # (which passes no state) works. Only http_requests has a flip target
    # worth a cycle (ladder: http_navigation → playwright).
    if (
        isinstance(report, dict)
        and report.get("known_yield_gap")
        and strat == "http_requests"
    ):
        return (
            "strategy",
            f"known yield gap: {str(report.get('known_yield_gap'))[:120]}",
        )
    if items == 0 and is_http_like and not is_traceback:
        # [w6h W3 S2] Evidence guard (job 695): a gated empty that is
        # CONTRADICTED by the salvage's own validated sample run is not a
        # strategy verdict — re-test the same draft once instead of letting
        # the cascade strategy-switch away a finisher-validated draft. The
        # stamp is written ONLY at real salvage merge points
        # (_validated_sample_evidence via _find_newest_output), is consumed
        # by the retest it arms (one-shot), and an explicit block outranks
        # it (site truth). Routers cannot write state, so this branch only
        # READS the stamp; arming/consumption live in _invoke_code_tester's
        # exit seam (graph._s2_tester_exit). state=None callers (the
        # two-arg _decide_strategy) are inert here by design.
        if not is_blocked:
            _stamp = int((state or {}).get("draft_sample_validated_count") or 0)
            if _stamp > 0:
                return (
                    "retest",
                    f"gated empty contradicted by a validated sample "
                    f"({_stamp} rows) — re-test the same draft, "
                    "no strategy switch",
                )
        return ("strategy", f"{strat} returned no items ({is_blocked and 'blocked' or 'empty'})")
    if items == 0 and is_blocked and not is_traceback:
        return ("strategy", f"blocked ({crash[:80]})")
    # Code bug: a real exception (not a timeout/blocked access issue).
    if is_traceback:
        return ("scraper", f"code error ({crash[:80]})")
    # Job-311: a TRANSIENT site-side render block is not a strategy verdict.
    # When the newest test output stopped with empty_render while an earlier
    # output in the same phase carried items (evidence attached by
    # _attach_transient_render_evidence), the draft+strategy demonstrably
    # work — re-test the same draft ("retest" action: same draft, no strategy
    # switch, the rung is NOT recorded tried) instead of burning it on a block
    # window that may already have passed (job 311's had).
    _tr = report.get("discovery_transient") if isinstance(report, dict) else None
    if items == 0 and isinstance(_tr, dict) and _tr.get("suspected"):
        return (
            "retest",
            "transient render block — newest test run rendered 0 items "
            f"(stop_reason={_tr.get('latest_stop_reason')}) while an earlier "
            f"run in this phase extracted {_tr.get('best_items')} items; "
            "re-test the same draft, no strategy switch",
        )
    # Items extracted but poor → let the caller decide mapping vs refine.
    if items == 0:
        return ("strategy", "no items extracted — likely wrong strategy")
    # [T1.7(a)/wave-13] A mapping remediation with items on the table outranks
    # the coverage verdict: the tester named the broken fields and a fix
    # target — that is a precisely-known edit, while the coverage signal only
    # says discovery under-covered. Promoting it HERE (not in the caller's
    # refine→mapping promo, which coverage's "strategy" return could never
    # reach) makes the mapping arm reachable for the first time on
    # coverage-flagged runs (job-118 class: 20/20 extracted, price empty,
    # remediation.target=mapping buried under a coverage verdict). Coverage is
    # kept as context in the reason.
    _remediation_early = report.get("remediation") if isinstance(report, dict) else None
    if (
        isinstance(_remediation_early, dict)
        and _remediation_early.get("target") == "mapping"
        and _remediation_early.get("fields")
    ):
        _cov_ctx = _discovery_coverage_failure(report, state)
        _ctx = f"; discovery: {_cov_ctx}" if _cov_ctx else ""
        return ("mapping", f"field gap: {_remediation_early.get('fields')}{_ctx}")
    # Discovery-coverage failure: items WERE extracted, but discovery gave up
    # (navigate_error/dedup_flat). This is a strategy/access problem (the current
    # approach can't cover the source), not a field-quality problem — switch
    # strategy rather than "refine".
    _cov = _discovery_coverage_failure(report, state)
    if _cov:
        return ("strategy", _cov)
    return ("refine", f"{items} items, low quality")

MIN_CONFIDENCE_PASS = 0.85
MIN_CONFIDENCE_PARTIAL = 0.5

# [wave-94 M7] Baseline yield floor: the B0 discovery count of the reuse run
# must be at least this fraction of the source generation's discovery count.
# A code constant (documented row in docs/env_knobs.md — NOT an env kill
# switch, wave-93.5 doctrine). Absent source count = SKIPPED + logged.
_REUSE_M7_YIELD_FLOOR = 0.5


def _reuse_baseline_stage(state) -> bool:
    """[wave-94] True while this run rides the reuse baseline — the guard,
    the no-report override and the belts compare the stage EXACTLY (so
    ``"fell_back"`` is inert everywhere)."""
    return (state.get("reuse_listing") or {}).get("stage") == "baseline"


def _reuse_baseline_spent(state) -> bool:
    """[wave-94 D10] The one-shot gate: any non-zero ``baseline_attempts``
    makes the fallback unreachable — the human_approval resume path (an
    approved re-test re-enters routing with stage still ``baseline``) can
    fire the fallback at most ONCE per invocation."""
    return (state.get("reuse_listing") or {}).get("baseline_attempts", 0) != 0


def _reuse_phase1_tested(report, state) -> bool:
    """[wave-94] Phase-coverage leg of the reuse guard — the :3674-3682 gate's
    condition, shared so the guard and the arm's internal gate stay one
    definition. Non-phase-1 modes are trivially ok."""
    _input_mode = (state.get("input_mode") or "").strip()
    if _input_mode not in ("navigation", "list_page", "search_term"):
        return True
    _phases = report.get("phases_tested") if isinstance(report, dict) else None
    return bool(
        _phases.get("phase1_discovery") if isinstance(_phases, dict) else False
    )


def _m7_source_regression(report, state) -> tuple[bool, str]:
    """[wave-94 M7 / R19 #4] Yield regression against the SOURCE generation.

    Current-run count: ``report["discovery_coverage"]["discovered_urls"]``
    (probe-stamped INT by the tester node — zero-yield arm stamps 0, positive
    arm stamps the probe count; list form → len, the ``_volume_gap``
    precedent). Source count: ``state["reuse_listing"]["evidence"]
    ["source_discovered"]`` (fed by ``_source_discovery_count`` — the
    prior.product_count rung first, then the archive report's discovery
    fields).

    SKIPPED (False, "skipped: ...") — never a fail and never a silent pass —
    when either side is absent: a source-count-unavailable or an inconclusive
    probe (NO discovery_coverage key, [D9a]) leaves the verdict standing.
    Deliberately NOT consulted: ``results.successful_extractions`` /
    ``sample_size`` (tester-sample-bounded) — B1's extracted count is
    governed by the existing certified-PASS vetoes.
    """
    _src = ((state.get("reuse_listing") or {}).get("evidence") or {}).get(
        "source_discovered"
    )
    if not (isinstance(_src, int) and not isinstance(_src, bool) and _src > 0):
        reason = "skipped: source generation discovery count unavailable"
        logger.info(
            "route_after_testing: [LISTING-REUSE] M7 skipped: source "
            "generation discovery count unavailable"
        )
        _log_cascade(state, "reuse-m7-skipped", reason)
        return False, reason
    cov = report.get("discovery_coverage") if isinstance(report, dict) else None
    if not isinstance(cov, dict):
        reason = "skipped: inconclusive probe (no discovery_coverage)"
        logger.info(
            "route_after_testing: [LISTING-REUSE] M7 skipped: inconclusive "
            "probe — no discovery_coverage block ([D9a])"
        )
        _log_cascade(state, "reuse-m7-skipped", reason)
        return False, reason
    cur = cov.get("discovered_urls")
    if isinstance(cur, list):
        cur = len(cur)
    if not (isinstance(cur, int) and not isinstance(cur, bool) and cur >= 0):
        reason = "skipped: inconclusive probe (no discovered_urls count)"
        logger.info(
            "route_after_testing: [LISTING-REUSE] M7 skipped: inconclusive "
            "probe — no discovered_urls count"
        )
        _log_cascade(state, "reuse-m7-skipped", reason)
        return False, reason
    floor = _REUSE_M7_YIELD_FLOOR * _src
    if cur < floor:
        return (
            True,
            f"yield regression: B0 discovered {cur} vs source generation's "
            f"{_src} (<{_REUSE_M7_YIELD_FLOOR:.0%} floor) — the new listing "
            "under-delivers vs what the reused scraper's source covered",
        )
    return False, ""


def _certified_pass_veto(report, assessment, confidence, retry_count,
                         high_severity, _contract_bad, _count_regression,
                         _volume_reason, _det_blockers) -> str | None:
    """[wave-94 R19 #9 / D3] The certified-PASS veto list, extracted VERBATIM
    from the wave-74 arm's conjunction (:3637-3652) so the reuse guard and
    the arm share ONE definition — a veto added to the arm propagates to the
    guard automatically, and a 0-row PASS can never be judged clean by the
    guard and dirty by the arm. Returns the veto reason string or None.

    The guard and the arm disagree ONLY on the two additions the guard makes
    on top of this helper: phase-coverage (``_reuse_phase1_tested``) and M7
    (``_m7_source_regression``)."""
    if not assessment == "PASS":
        return "verdict is not PASS"
    if not (
        confidence >= MIN_CONFIDENCE_PASS
        or (
            int(retry_count or 0) < MAX_TEST_RETRIES
            and report.get("ready_for_execution") is True
            and confidence >= MIN_CONFIDENCE_PARTIAL
        )
    ):
        return "confidence below the pass bar"
    if not _extracted_item_count(report) > 0:
        return "zero extracted items"
    if high_severity:
        return "high severity issue present"
    if _contract_bad:
        return "CLI contract violation"
    if _count_regression:
        return "count regression"
    if _volume_reason:
        return "volume gap"
    if _det_blockers:
        return "deterministic blockers present"
    return None

def _is_dead_product(p: dict) -> bool:
    status = p.get("status_code", 200)
    if status in DEAD_STATUS_CODES:
        return True
    remarks = (p.get("remarks") or "").lower()
    if any(marker in remarks for marker in SOFT_404_MARKERS):
        return True
    return False


def _is_discovery_output(data: dict) -> bool:
    """Is this output file a ``--discover-only`` artifact (URL stubs, no
    extraction)?

    Two-phase templates tag their output with ``metadata.phase`` (job-76
    myhouse: the discovery file's 40 ``{url, src_url}`` stubs polluted every
    consumer that just counted rows). Files without the tag are treated as
    extraction — pre-tagging outputs keep their old meaning.
    """
    try:
        return (data.get("metadata") or {}).get("phase") == "discovery"
    except AttributeError:
        return False


def _scraper_produced_valid_output(state: ScrapeState) -> bool:
    """Did the scraper produce at least 1 valid item? (output-file-aware)

    Previously read only ``report.sample_products`` — a field code_tester NEVER
    populates (not in its prompt schema). The function could essentially never
    return True. Now delegates to ``_scraper_has_real_items`` which has the
    3-tier fallback: report → sample_output → output JSON files on disk.
    """
    # Adaptive min_count: url_list/list_page jobs extract from specific URLs —
    # 1 real item with rich data IS a success. Navigation/search_term jobs need
    # 3+ to prove discovery worked.
    _mode = (state.get("input_mode") or "").strip()
    _min = 1 if _mode in ("url_list", "list_page") else 3
    return _scraper_has_real_items(state, min_count=_min)


def _freshness_floor(
    state: ScrapeState, draft_path: str, relaxed_floor: float | None = None
) -> float:
    """[A6] Output-freshness floor keyed to the draft's CONTENT, not its mtime.

    Job 309's floor (draft mtime) stops outputs from PREVIOUS drafts rescuing
    the current one — but a no-op fix cycle (A2) re-tests a byte-identical
    draft, and an unchanged draft's mtime stays old: the previous attempt's
    outputs remain >= floor and the best-of-5 scan happily reads a stale run
    that predates the current test. When the draft fingerprint matches the one
    recorded at last test time (state.last_tested_draft_fp, written by
    _invoke_code_tester), raise the floor to last_tested_at so only THIS
    attempt's outputs count as ground truth.

    ``relaxed_floor`` (C5/job-88): when the current attempt never reached
    extraction (a zero-yield discovery stop — empty_first_page/empty_render),
    the draft's extraction machinery is UNPROVEN either way, and this job's own
    earlier attempts' outputs stay admissible ground truth. Callers pass the
    job-start floor (``_job_started_floor``) — never 0/None-unsafe: it only
    LOWERS the floor (min), so job-309's cross-draft protection still excludes
    anything older than this job.
    """
    import hashlib as _hash
    import os as _os

    floor = 0.0
    try:
        if draft_path and _os.path.isfile(draft_path):
            floor = _os.path.getmtime(draft_path)
            with open(draft_path, "rb") as fh:
                fp = _hash.sha1(fh.read()).hexdigest()
            last_fp = str(state.get("last_tested_draft_fp") or "")
            try:
                last_at = float(state.get("last_tested_at") or 0.0)
            except (TypeError, ValueError):
                last_at = 0.0
            if fp and last_fp and fp == last_fp and last_at > 0:
                # [W26-10/prod-410] The live draft's content matches the one
                # the tester tested, so THIS attempt's outputs (written during
                # the test window) are ground truth regardless of any later
                # mtime touch — a leaked writer thread re-stamping the file
                # must not raise the floor past the tester's own run. A draft
                # whose CONTENT actually changed is W24-1's
                # draft_mutated_during_test latch, not the floor's business.
                floor = last_at
            if relaxed_floor is not None and relaxed_floor > 0:
                floor = min(floor, relaxed_floor)
    except Exception:
        pass
    return floor


def _zero_yield_stop(state: ScrapeState) -> bool:
    """[C5/job-88] Did the CURRENT attempt stop on a zero-yield discovery wall?

    empty_first_page / empty_render: the run got HTTP 200s but zero links —
    an access window, not an extraction verdict. Under that signature the
    freshness floor relaxes to this job's start (earlier attempts of the SAME
    job are admissible ground truth); cross-job artifacts stay excluded.
    """
    try:
        report = state.get("test_report") or {}
        cov = report.get("discovery_coverage") if isinstance(report, dict) else None
        if isinstance(cov, dict) and cov.get("stop_reason") in (
            "empty_first_page", "empty_render",
        ):
            return True
    except Exception:
        pass
    return False


def _row_url_has_path(row: dict) -> bool:
    """[wave-51 T9 / wave-55 C3] Item-shaped URL floor for ground-truth
    counting: a row whose URL is root-only or fragment-only (job 499's
    ``/#main`` shell row, title+price populated) — or a navigation/listing
    position (``/collections/<slug>``, ``/new-in``; the PDP-shape tier in
    ``src.discovery_quality``) — is never an item, so it must not count
    toward the ground-truth override. Rows with no URL key at all are not
    this floor's verdict (URL presence is other bars' job) and fail open, as
    does import trouble — ground truth must never go blind over a broken
    helper."""
    url = row.get("url") or row.get("product_url") or ""
    if not url:
        return True
    try:
        from src.discovery_quality import row_url_is_item_shaped

        return row_url_is_item_shaped(url)
    except Exception:
        return True


def _listing_seed_rows_unexpanded(state: ScrapeState, rows=None) -> bool:
    """[wave-58 1d] rows == the submitted listing-shaped seeds ⇒ not items.

    Job 613's PASS: 3 listing-shaped url_list seeds, 3 rows whose URLs ARE
    those seeds (category titles, defaulted prices), every counter read them
    as data. The C2 scope gate passes such rows (item-shaped, same host), so
    the verdict has to live where the credit is granted.

    Bars (critique S1/B2): url_list only; the seed SET must read as
    listings; more than one all-seed row (a correct one-product store whose
    only page sits at a listing-shaped URL is byte-identical to the junk
    shape); rows without a URL key are unverifiable and never assert; and
    at least ONE row must sit outside the seed set to clear — item-shaped
    seed sets (PDP pastes) are the mode's own contract and are never judged
    here.

    [wave-58 guardian change 3] An all-seed SAMPLE is not enough to veto:
    the sample is a slice, so the verdict is confirmed against the FULL
    output file read through the job's started-time floor (``_items_from_
    output_file(slug, mtime_floor=_job_started_floor(state))``) — any
    off-seed row in the floored artifact refuses the veto, while the floor
    keeps a PREVIOUS job's artifact from rescuing this run.
    """
    st = state or {}
    if str(st.get("input_mode") or "").strip().lower() != "url_list":
        return False
    seed_list = [u for u in (st.get("input_urls") or []) if str(u or "").strip()]
    if not seed_list:
        return False
    try:
        from src.discovery_quality import (
            listing_seed_urls,
            seeds_are_listing_shaped,
        )

        if not seeds_are_listing_shaped(seed_list):
            return False
        if not listing_seed_urls(seed_list):
            return False
    except Exception:
        return False
    if rows is None:
        report = st.get("test_report") or {}
        rows = report.get("sample_products") or []
        if not rows:
            so = report.get("sample_output") or {}
            if isinstance(so, dict):
                ct_config = st.get("content_type_config") or {}
                output_key = (
                    ct_config.get("output_key", "products")
                    if ct_config else "products"
                )
                rows = so.get(output_key) or so.get("products", [])
    urls = [
        str(r.get("url") or r.get("src_url") or "").strip()
        for r in (rows or [])
        if isinstance(r, dict)
    ]
    urls = [u for u in urls if u]
    if len(urls) < 2:
        return False
    try:
        from .run_execution import _submitted_url_key

        seeds = {_submitted_url_key(u) for u in seed_list}
        if any(_submitted_url_key(u) not in seeds for u in urls):
            # At least one row already sits outside the seed set — real
            # extraction is on the sample; the seeds that DID come back are
            # the deterministic_output_issues MEDIUM's business, not a veto.
            return False
    except Exception:
        return False
    # [wave-58 guardian change 3] the SAMPLE is all-seed, but the sample is a
    # slice — judge the FULL freshness-floored output file before vetoing. A
    # run whose artifact holds off-seed rows (a fuller page, a later cycle)
    # is a real extraction, not seed echo. The floor is MANDATORY: it keeps a
    # PREVIOUS job's artifact from rescuing this run (job-309's inverse
    # false-pass), while this run's own newest file is the one read.
    file_urls = _floored_output_urls(st)
    try:
        return not any(_submitted_url_key(u) not in seeds for u in file_urls)
    except Exception:
        return False


def _floored_output_urls(state: ScrapeState) -> list:
    """[wave-58 guardian change 3] Every URL row in the newest output file at
    or after this job's started floor (best-effort: ``[]`` on any trouble —
    the veto then rests on the tester sample alone)."""
    st = state or {}
    slug = str(st.get("site_slug") or "")
    if not slug:
        return []
    try:
        rows = _items_from_output_file(slug, mtime_floor=_job_started_floor(st))
    except Exception:
        return []
    return [
        str(r.get("url") or r.get("src_url") or "").strip()
        for r in (rows or [])
        if isinstance(r, dict)
    ]


def _seed_rows_among(state: ScrapeState, rows) -> tuple:
    """[wave-58 guardian change 3] ``(seed_url_rows, total_url_rows)`` among
    ``rows`` for a listing-seed url_list job — ``(0, 0)`` when the state is
    not one (PDP pastes are the mode's own contract and are never judged)."""
    st = state or {}
    if str(st.get("input_mode") or "").strip().lower() != "url_list":
        return (0, 0)
    seed_list = [u for u in (st.get("input_urls") or []) if str(u or "").strip()]
    if not seed_list:
        return (0, 0)
    try:
        from src.discovery_quality import (
            listing_seed_urls,
            seeds_are_listing_shaped,
        )

        from .run_execution import _submitted_url_key

        if not seeds_are_listing_shaped(seed_list) or not listing_seed_urls(
            seed_list
        ):
            return (0, 0)
        seeds = {_submitted_url_key(u) for u in seed_list}
    except Exception:
        return (0, 0)
    urls = [
        str(r.get("url") or r.get("src_url") or "").strip()
        for r in (rows or [])
        if isinstance(r, dict)
    ]
    urls = [u for u in urls if u]
    if not urls:
        return (0, 0)
    n_seed = sum(1 for u in urls if _submitted_url_key(u) in seeds)
    return (n_seed, len(urls))


def _drop_example_rows(state: ScrapeState, rows: list) -> list:
    """[wave-66] list_page: rows whose URL is the submitted example page are
    extraction fixtures, not yield (job 672 — see the caller). Central so
    the ground-truth predicate and its OUTPUT-AS-TRUTH fallback judge the
    same way; url_list/navigation keep today's semantics."""
    st = state or {}
    if str(st.get("input_mode") or "").strip().lower() != "list_page":
        return rows
    try:
        from .run_execution import _submitted_url_key as _suk

        _example_key = _suk(str(st.get("url") or ""))
    except Exception:
        return rows
    if not _example_key:
        return rows
    return [
        p for p in (rows or [])
        if _suk(str(p.get("url") or p.get("src_url") or "")) != _example_key
    ]


def _scraper_has_real_items(state: ScrapeState, min_count: int = 3) -> bool:
    """GROUND-TRUTH check: did the scraper extract enough real items to PASS?

    Overrides the code_tester LLM's subjective assessment (it's strict + variance-
    prone). The success criterion is: enough items with a ``title`` AND at least
    one of the content type's core fields — content-type-aware via
    ``src.content_types.output_filter_fields`` (products: price/availability;
    jobs: company/location; articles: author/publish_date). A scraper that
    extracted real jobs (title+company) WORKS, even though it has no price.

    Checks (in order): test_report.sample_products → test_report.sample_output →
    the actual output JSON file in workspace/ (the true ground truth).
    """
    report = state.get("test_report") or {}
    sample_products = report.get("sample_products") or []
    # [C5/job-88] Zero-yield discovery stop → this job's earlier attempts stay
    # admissible ground truth (best-effort: any miss degrades to the strict
    # A6 floor, never the reverse).
    _relaxed_floor = None
    try:
        if _zero_yield_stop(state):
            _relaxed_floor = _job_started_floor(state)
    except Exception:
        _relaxed_floor = None
    if not sample_products:
        so = report.get("sample_output") or {}
        if isinstance(so, dict):
            ct_config = state.get("content_type_config") or {}
            output_key = ct_config.get("output_key", "products") if ct_config else "products"
            sample_products = so.get(output_key) or so.get("products", [])

    # Content-type-aware "real item" check (price for products, company/location
    # for jobs, etc.). Falls back to title-only for unknown content types.
    # [job-73 F2] Computed BEFORE the file scan: the scan now ranks candidate
    # output files by GOOD item count, which needs this predicate.
    try:
        from src.content_types import output_filter_fields
        ct_config = state.get("content_type_config") or {}
        ct = ct_config.get("content_type", "") if ct_config else ""
        fields = output_filter_fields(ct) or []
    except Exception:
        fields = []
    # [C5/job-118] SCHEMA-AWARE field set: when the job's own schema asks for
    # NONE of the content type's filter fields, judge rows by the fields the
    # user actually requested. Job 118 requested no availability (and the run
    # filled neither price nor currency), so the products filter set marked
    # all 20 real rows "not real" and closed every rescue arm. The F15 guard
    # is untouched: whenever the schema DOES include any filter field, the
    # content-type set stays authoritative (job-337 brand-only rows stay
    # blocked). The predicate itself — ``any(p.get(f) for f in fields)`` —
    # is byte-identical below.
    try:
        # [wave-36 B1] union (resolved ∪ raw ∪ custom) — rows carry both key
        # vocabularies pre-rename.
        from src.field_mapping import union_output_fields

        _schema_fields: list = [
            str(f).strip().lower()
            for f in union_output_fields(state)
            if str(f).strip()
        ]
        _os_schema = state.get("output_schema")
        if not _schema_fields and isinstance(_os_schema, dict):
            _schema_fields = [
                str(k).strip().lower() for k in _os_schema.keys() if str(k).strip()
            ]
        _schema_fields = [f for f in _schema_fields if f not in ("title", "url", "src_url")]
        if _schema_fields and fields and not (set(fields) & set(_schema_fields)):
            fields = _schema_fields
    except Exception:
        pass
    try:
        from src.content_types import _field_has_value, has_substantive_field
    except Exception:

        def has_substantive_field(p):  # type: ignore
            return bool(p.get("title"))

    # FALLBACK: read the actual output JSON file (ground truth from the scraper run)
    if not sample_products:
        try:
            import json as _json
            import os as _os
            slug = state.get("site_slug", "")
            root = _os.environ.get("PROJECT_ROOT", "/app")
            ws = _os.path.join(root, "workspace", slug)
            if _os.path.isdir(ws):
                # FRESHNESS FLOOR (job 309 / F16 lesson): only outputs produced
                # by the CURRENT draft count as ground truth. Without this, the
                # scan below happily reads output files left by PREVIOUS retry
                # cycles' drafts — job 309: the http_requests/http_navigation
                # cycles' verification outputs (a few real items) rescued the
                # exhausted playwright draft into execution, which then
                # extracted 0 and finalized COMPLETED. The tester always runs
                # the current draft AFTER the writer's last edit, so a legit
                # rescue's outputs are always >= the draft's mtime.
                _floor = _freshness_floor(
                    state, _os.path.join(ws, "scraper_draft.py"),
                    relaxed_floor=_relaxed_floor,
                )
                outs = sorted(
                    [f for f in _os.listdir(ws)
                     if f.startswith("output_") and f.endswith(".json")
                     and _os.path.getmtime(_os.path.join(ws, f)) >= _floor],
                    key=lambda f: _os.path.getmtime(_os.path.join(ws, f)),
                    reverse=True,
                )
                if not outs:
                    # [job-73 F5] The floor is the only thing that can empty
                    # this scan — say so, loudly. Job 73's 20/20 output was
                    # excluded with zero signal; only the routing warning
                    # remained, and the failure looked like "no items".
                    logger.warning(
                        "route_after_testing: ground-truth scan found NO output "
                        "files in %s — freshness floor %.0f excluded everything "
                        "(draft mtime %.0f, last_tested_at %.0f). If outputs "
                        "exist on disk with later mtimes, the A6 floor is "
                        "blinding the current attempt.",
                        ws, _floor,
                        _os.path.getmtime(_os.path.join(ws, "scraper_draft.py"))
                        if _os.path.isfile(_os.path.join(ws, "scraper_draft.py")) else 0.0,
                        float(state.get("last_tested_at") or 0.0),
                    )
                ct_config = state.get("content_type_config") or {}
                output_key = ct_config.get("output_key", "products") if ct_config else "products"
                # Bug A fix: take the BEST output file (max real items), not the
                # newest. code_tester runs Phase 2 first (5 items) then Phase 1
                # (1 item — discovery crash). The newest file is always the WORST
                # result → 1 < 3 → cascade. Taking MAX across the last 5 files
                # lets the 5-item Phase-2 result pass the gate.
                # [job-73 F2] "Best" = most GOOD items (core-field-carrying,
                # non-dead), not most raw rows: an untagged --discover-only
                # stub file (40 {url, src_url} rows) must not outrank a
                # 20-row extraction file and then fail the filter below.
                _best_items = []
                _best_good = 0
                for _out_name in outs[:5]:
                    try:
                        _data = _json.load(open(_os.path.join(ws, _out_name)))
                        # job-76 myhouse: a --discover-only run's output holds
                        # URL stubs ({url, src_url}), never extraction — it
                        # must not stand in for Phase-2 ground truth.
                        if _is_discovery_output(_data):
                            continue
                        _items = _data.get(output_key) or _data.get("products", [])
                        _live_i = [p for p in _items if not _is_dead_product(p)]
                        _good_i = (
                            [p for p in _live_i
                             if _row_url_has_path(p)
                             and any(_field_has_value(p.get(f)) for f in fields)]
                            if fields
                            else [p for p in _live_i
                                  if _row_url_has_path(p)
                                  and has_substantive_field(p)]
                        )
                        if len(_good_i) > _best_good:
                            _best_items = _items
                            _best_good = len(_good_i)
                    except Exception:
                        pass
                sample_products = _best_items
        except Exception:
            pass

    # Content-type-aware "real item" check — fields/has_substantive_field are
    # computed above (the file scan ranks by them too).
    live = [p for p in sample_products if not _is_dead_product(p)]
    # [wave-58 1d / critique B2] Central listing-seed veto. Every arm this
    # predicate gates (ground-truth override, no-report rescue, exhausted
    # ladder, dead-store, final-attempt) reads the SAME answer: rows that are
    # byte-identical to the submitted listing seeds are not items. One
    # predicate here, not ten per-arm patches.
    try:
        if _listing_seed_rows_unexpanded(state, live):
            return False
    except Exception:
        pass
    # [wave-66] The submitted EXAMPLE page is job metadata, not yield. A
    # list_page run whose only real row is the example PDP itself has
    # discovered nothing (job 672: discovery probe ended ZERO-YIELD
    # all_tiers_blocked, the draft re-extracted the submitted example PDP,
    # and the ≥1-item override promoted a SUCCESS with pc=0 — hollow pass).
    # In list_page mode the example URL is an extraction fixture; the scope
    # is the listing the user pointed at. Central helper so the
    # OUTPUT-AS-TRUTH fallback below judges the same way.
    live = _drop_example_rows(state, live)
    if fields:
        # F15: when the content type defines filter fields, a "real" item must
        # carry at least one of THEM — not just any substantive field. The old
        # `or has_substantive_field(p)` escape let job 337 ship 36 rows whose
        # only populated field was `brand` while price/availability sat at 0%
        # (the ground-truth override then blessed a FAIL/0.35 test report).
        # `any(filter_fields)` (not all-fields) so a product missing only
        # availability/currency still counts — 320's 511 rows stay safe.
        # [wave-50 T3] `_field_has_value`: typed numeric zero is data (468),
        # empty string is not — a defaulted currency no longer papers over
        # an unpopulated price (1116's five junk rows).
        good = [p for p in live
                if _row_url_has_path(p)
                and any(_field_has_value(p.get(f)) for f in fields)]
    else:
        good = [p for p in live
                if _row_url_has_path(p) and has_substantive_field(p)]
    if len(good) >= min_count:
        return True

    # OUTPUT-AS-TRUTH FALLBACK: code_tester is an LLM that independently
    # re-derives "what counts as success" — it may report sample_products=[]
    # despite the output file having real items (the whack-a-mole root cause:
    # every stage independently judges). The output file is the GROUND TRUTH.
    # Read it directly + count real items with the content-type-agnostic
    # has_substantive_field predicate. This bypasses the LLM's summary.
    try:
        import glob as _glob
        import json as _json
        import os as _os
        _slug = state.get("site_slug", "")
        if _slug:
            _root = _os.environ.get("PROJECT_ROOT", "/app")
            # Same freshness floor as the primary fallback above (job 309): a
            # previous cycle's output must not rescue the current draft.
            _draft2 = _os.path.join(_root, "workspace", _slug, "scraper_draft.py")
            _floor2 = _freshness_floor(
                state, _draft2, relaxed_floor=_relaxed_floor
            )
            _pattern = _os.path.join(_root, "workspace", _slug, "output_*.json")
            _outputs = sorted(
                [p for p in _glob.glob(_pattern) if _os.path.getmtime(p) >= _floor2],
                key=lambda f: _os.path.getmtime(f), reverse=True,
            )
            # Bug A fix: iterate the last 5 outputs, take the one with the MOST
            # real items (not the newest — the newest may be the 1-item Phase-1
            # crash file while a 5-item Phase-2 file exists alongside it).
            for _out_path in _outputs[:5]:
                try:
                    with open(_out_path) as _f:
                        _out = _json.load(_f)
                    if _is_discovery_output(_out):
                        continue  # discovery stubs are never extraction truth
                    for _ck in ("products", "jobs", "articles", "results", "items", "threads", "pages"):
                        _items = _out.get(_ck)
                        if isinstance(_items, list) and _items:
                            _live = _drop_example_rows(
                                state,
                                [p for p in _items if not _is_dead_product(p)],
                            )
                            # F15: same core-field requirement as the primary
                            # predicate — a file full of brand-only rows must
                            # not rescue a failing test (job 337 pattern).
                            # [wave-55 C3] same item-shape floor too, or the
                            # fallback would count the very nav rows the
                            # primary predicate just rejected.
                            if fields:
                                _good = [p for p in _live
                                         if _row_url_has_path(p)
                                         and any(_field_has_value(p.get(f)) for f in fields)]
                            else:
                                _good = [p for p in _live
                                         if _row_url_has_path(p)
                                         and has_substantive_field(p)]
                            if len(_good) >= min_count:
                                logger.info(
                                    "route_after_testing: OUTPUT-AS-TRUTH rescue — found %d real "
                                    "items in %s (≥%d) → PASS",
                                    len(_good), _os.path.basename(_out_path), min_count,
                                )
                                return True
                except Exception:
                    pass
    except Exception:
        pass
    return False


# Back-compat alias for any external callers.
_scraper_has_priced_products = _scraper_has_real_items


def _discovery_evidence_ok(report) -> bool:
    """[wave-74 task-2/job-1832] True when the test run shows a real phase-1
    discovery walk with yield.

    Threshold is `found` (post-filter real items), never `discovered_urls`
    (raw pre-filter diagnostic — contract §1). url_list jobs are exempt at
    the call site (seeds ARE the input contract).

    Fail-closed: no coverage block → False. Accepted false-negative
    (deliberate, recorded): drafts from templates that emit no
    discovery_coverage block (undetected_chromedriver_scraper.py:599-604,
    shopify_scraper.py, playwright_scraper.py, api_scraper.py — critic-verified)
    can never override and ladder into fix cycles instead. The modern
    two-phase templates all emit the block (navigation_scraper.py
    `_provisional_coverage` :1043-1055, http_navigation_scraper.py:1757-1762,
    requests_scraper.py:670-687, ssr_div_list_scraper.py:343).
    """
    cov = report.get("discovery_coverage") or {}
    try:
        found = int(cov.get("found") or 0)
    except (TypeError, ValueError):
        found = 0
    return cov.get("ran_phase1") is True and found > 0


# [wave-55 GAP-C] The price-bearing core fields, and only these, may be judged
# absent by a digit-free string. `currency` is deliberately NOT priceish: 'USD'
# carries no digit and is real data, so the absence reading must never reach it.
_PRICEISH = {"price", "current_price", "sale_price", "list_price",
             "was_price", "regular_price"}


def null_core_columns(
    rows: list[dict], page_type: str, core_field_names: list[str] | None = None
) -> list[str]:
    """[wave-55 M1] Every CORE field that is empty on ALL of ``rows``.

    THE one row predicate behind the null-core checks: ``_artifact_core_coverage``
    (the router's coverage gate) and the finalize/partner stamps in
    ``scraper/tasks.py`` + ``api/sample_persist.py`` all consume it, so a
    column the router calls dead is the column every stamp names. Judged on
    the LIVE rows only (``_is_dead_product`` — the tester's own schema excludes
    dead URLs from quality) and reported in the content type's declared order;
    ``[]`` when nothing is provable (no live rows, unknown content type).

    ``core_field_names`` overrides the registry — a job whose
    ``content_type_config`` carries its own core set is judged against that
    set. Emptiness is ``_field_has_value`` — the same wave-49 "typed numeric
    zero is data, empty string is not" rule the ground-truth check uses, so a
    legitimate $0.00 price is never miscounted as a null column. [wave-55
    GAP-C] a price column may also read as empty through a digit-free string
    ('Book an appointment') — the same absence predicate the price gate uses,
    so a producer's spelling of 'no price' cannot keep a dead column honest.
    """
    from src.field_mapping import price_string_is_absent
    core = [
        str(f).strip().lower() for f in (core_field_names or []) if str(f).strip()
    ]
    if not core:
        try:
            from src.content_types import get_content_type

            ct = get_content_type((page_type or "product").lower())
            if ct and getattr(ct, "core_fields", None):
                core = [str(f).lower() for f in ct.core_fields]
        except Exception:
            core = []
    if not core:
        return []
    try:
        from src.content_types import _field_has_value
    except Exception:

        def _field_has_value(v):  # type: ignore
            return bool(v)

    live = [
        r for r in (rows or []) if isinstance(r, dict) and not _is_dead_product(r)
    ]
    if not live:
        return []

    def _col_is_dead(f: str) -> bool:
        # A row carries a value when `_field_has_value` says so — except on a
        # price column, where a digit-free string is a *spelling* of absence
        # rather than data (the same rule the price gate judges by).
        priceish = f in _PRICEISH
        return not any(
            _field_has_value(r.get(f))
            and not (priceish and price_string_is_absent(r.get(f)))
            for r in live)

    return [f for f in core if _col_is_dead(f)]


def _artifact_core_coverage(
    state: ScrapeState, core_order: list[str]
) -> tuple[bool, list[str]]:
    """[wave-55 M1] Null-aware core-field coverage, read FROM THE OUTPUT ROWS.

    Returns ``(rows_readable, dead_fields)``. ``rows_readable`` is True when at
    least one live (non-dead) row was recovered from the newest output
    artifact; ``dead_fields`` is then every core field — in the content
    type's declared order — that is empty on EVERY one of those rows (empty
    list when they all carry data). [wave-71 W1i] the FULL list now: the
    documented-unavailable exemption must judge every dead column, not just
    the first. ``rows_readable`` False means the artifact said nothing (no
    rows, unreadable, or every row a dead URL) and the caller may fall back
    to the tester's own claims.

    The column predicate is the shared ``null_core_columns`` — the finalize
    and partner-sample stamps read the same helper, so they can never name a
    different field than the gate that rejected the run.
    """
    slug = (state.get("site_slug") or "").strip()
    if not slug:
        return False, []
    rows = _items_from_output_file(
        slug, mtime_floor=_job_started_floor(state), skip_discovery=True
    )
    live = [r for r in rows if isinstance(r, dict) and not _is_dead_product(r)]
    if not live:
        return False, []
    dead = null_core_columns(
        rows, (state.get("page_type") or "product").lower(),
        core_field_names=core_order,
    )
    return True, list(dead)


def _declared_unavailable_set(state: dict) -> set[str]:
    """[wave-72 Path B] The mid-job empirical declaration, as a set."""
    return {
        str(f) for f in ((state or {}).get("fields_unavailable") or [])
        if str(f).strip()
    }


def _live_row_floor(input_mode: str) -> int:
    """[wave-72 P1-5] Live-row floor for the declaration trigger, replacing
    the `_scraper_has_real_items` junk guard — that guard requires a
    populated output field (title + price/availability), which is circular
    on the flagship class (all-null core ⇒ no row passes ⇒ Path B could
    never declare). url_list/list_page samples judge on 1 row;
    discovery-bearing modes need 3."""
    return 1 if (input_mode or "") in ("url_list", "list_page") else 3


def _declare_unavailable_fields(state: dict, update: dict) -> list[str]:
    """[wave-72 Path B] Empirical mid-job declaration of unextractable core
    fields. Called from the TESTER NODE's single return exit (routers
    return bare strings and cannot write state — F8), AFTER the
    auth-wall/force-FAIL arms have had their say, so the verdict read here
    is the verdict the router will actually see.

    Trigger (F9, all required — fail-closed):
    - a dict test_report exists AND (verdict PASS OR the retry ladder is
      exhausted) — the mandate's "after cycle 3"; MAX_TEST_RETRIES=2 puts
      exhaustion at the 3rd verdict;
    - the field is a JUDGED core column dead on every live row
      (``null_core_columns`` — the same predicate the finalize/partner
      stamps and the router gate read);
    - evidence gate, WINDOW-DEPENDENT: at EXHAUSTION the mandate's trigger
      is empirical — every window spent, any dead core column declares
      (wave-72 e2e #3: per-field evidence is stochastic across analyzer
      runs). On an earlier PASS window the field needs one honest remap
      attempt (``remediation_fields_seen``, P1-3) OR analyzer-documented
      evidence (Path A);
    - live-row floor (P1-5): junk rows must not declare.

    Writes: state channel ``fields_unavailable`` (read-modify-write),
    SessionLog cascade row, and the DECLARATION-TIME job-row ORM stamp
    (P1-4: finalize_from_artifacts completes jobs with NO graph state — a
    finalize-only copy leaves the flag empty exactly on long
    chase-then-declare jobs). The job keeps extracting the remaining
    fields; the router consumes the union (documented ∪ declared).
    """
    report = state.get("test_report")
    if not isinstance(report, dict):
        return []
    verdict = str(report.get("overall_assessment") or "").strip().upper()
    retry = state.get("test_retry_count", 0)
    exhausted = (
        retry == FINAL_RETRY_SENTINEL
        or (isinstance(retry, int) and retry >= MAX_TEST_RETRIES)
    )
    if verdict != "PASS" and not exhausted:
        return []
    page_type = (state.get("page_type") or "product").lower()
    try:
        from src.field_mapping import core_judged_set, union_output_fields

        cfg = state.get("content_type_config") or {}
        core_order = core_judged_set(
            union_output_fields(state),
            page_type,
            cfg.get("core_field_names") if isinstance(cfg, dict) else None,
        )
    except Exception:
        return []
    if not core_order:
        return []
    slug = (state.get("site_slug") or "").strip()
    if not slug:
        return []
    rows = _items_from_output_file(
        slug, mtime_floor=_job_started_floor(state), skip_discovery=True
    )
    live = [r for r in rows if isinstance(r, dict) and not _is_dead_product(r)]
    if len(live) < _live_row_floor(state.get("input_mode") or ""):
        return []
    dead = null_core_columns(live, page_type, core_field_names=core_order)
    if not dead:
        return []
    attempted = {
        str(f) for f in (state.get("remediation_fields_seen") or [])
        if str(f).strip()
    }
    # [wave-72 Path A] analyzer-documented fields declare WITHOUT a remap
    # attempt — the evidence contract already proved the site does not
    # publish them (local 721: first-PASS with price null on 5/5 rows must
    # still complete WITH the flag, not empty).
    documented = {
        str(f) for f in dead
        if _field_documented_unavailable(state, str(f))
    }
    existing = _declared_unavailable_set(state)
    # [wave-72 e2e #3, local 723] AT EXHAUSTION the mandate's own trigger is
    # EMPIRICAL — "if the field is really not available in any of the sample
    # even after cycle 3": every remap window is spent, so any core column
    # still dead on every live row IS unavailable. Evidence (attempted /
    # documented) only ACCELERATES declaration on earlier PASS windows — the
    # analyzer's per-field notes vocabulary is stochastic across runs (722:
    # availability passed the floor, currency failed it; 723's fresh run was
    # the exact reverse), so a per-field evidence requirement at exhaustion
    # leaves a random dead column outside the union → severity force →
    # exhausted-FAIL on a perfectly shippable PASS (the 1669 replay, fourth
    # shape).
    if exhausted:
        newly = [str(f) for f in dead if str(f) not in existing]
    else:
        newly = [
            str(f) for f in dead
            if str(f) not in existing
            and (str(f) in attempted or str(f) in documented)
        ]
    if not newly:
        return []
    declared = sorted(existing | set(newly))
    update["fields_unavailable"] = declared
    job_id = (state or {}).get("job_id")
    if job_id:
        try:
            from scraper.models import ScrapeJob

            ScrapeJob.objects.filter(pk=job_id).update(
                fields_unavailable=declared,
            )
        except Exception as exc:
            logger.warning(
                "declare-unavailable: job-row stamp failed (job %s): %s",
                job_id, exc,
            )
        _log_cascade(
            state, "field-declared-unavailable",
            "core column(s) {} dead on every live row after a remap "
            "attempt — declared unavailable; extraction continues for the "
            "remaining fields".format(", ".join(newly)),
        )
    logger.warning(
        "declare-unavailable: core field(s) %s declared unavailable "
        "(job %s) — verdict %s, retry %s",
        ", ".join(newly), job_id, verdict or "exhausted", retry,
    )
    return newly


def _core_field_zero_coverage(report: dict, state: ScrapeState) -> str | None:
    """Return the name of a CORE output field the scraper left at ~0% coverage.

    [wave-55 M1] NULL-AWARE, computed from the OUTPUT ARTIFACT: the newest
    output's live rows are counted per core field and a field empty on every
    one of them is a coverage failure — regardless of what code_tester
    claimed. Prod 1219: 10/10 rows with ``price=None`` while the tester's own
    ``results.field_coverage`` said price
    ``{count: 19, coverage: "100%", status: "CORRECT", quality: "excellent"}``;
    gating on that claim shipped the run as PASS. The LLM block is kept for
    display only — it survives here solely as the fallback for a run whose
    rows could not be read, where it can only be as wrong as before and can no
    longer paper over a null column.

    A systematically empty core field is a mapping bug (the code-writer pulled
    from the wrong source) and must trigger a retry so the loop remaps it —
    otherwise a scraper that silently drops a required field ships as PASS.
    Returns the missing field name, or None.
    """
    page_type = (state.get("page_type") or "product").lower()
    # [wave-55 GAP-1b] The judged set is the job's OWN contract INTERSECTED
    # with the registry core — the same source `_scraper_has_real_items` uses
    # for its job-118 schema-aware floor. Seeding the gate with the union
    # wholesale (the first GAP-1b cut) made any requested OPTIONAL field the
    # site never publishes strict core: it escalated to high severity, vetoed
    # the PASS and failed the job, instead of the T2.8 medium remap issue the
    # contract mandates. And the registry alone over-judged the other
    # direction — a title+price+url job never asked for availability/currency,
    # so an honest run against a site that does not publish them is not a
    # 0%-coverage mapping bug. Only a job that requested nothing falls back to
    # the full core set.
    try:
        from src.field_mapping import core_judged_set, union_output_fields

        cfg = state.get("content_type_config") or {}
        core_order = core_judged_set(
            union_output_fields(state),
            page_type,
            cfg.get("core_field_names") if isinstance(cfg, dict) else None,
        )
    except Exception:
        core_order = []
    if not core_order:
        return None

    readable, dead_fields = _artifact_core_coverage(state, core_order)
    if readable:
        return dead_fields[0] if dead_fields else None

    # FALLBACK — display-grade input only: no artifact rows were readable, so
    # the tester's per-field claims are all that is left. code_tester records
    # per-field coverage in ``results.field_coverage`` (e.g. ``{"company":
    # {"count": 0, "coverage": "0%", "status": "MISSING"}}``) but only
    # promotes SOME problems into the ``issues`` list.
    results = report.get("results") or {}
    field_coverage = results.get("field_coverage") or {}
    if not field_coverage:
        return None
    # Only meaningful when the scrape actually extracted rows (otherwise the
    # whole run failed for other reasons and those issues already dominate).
    successful = results.get("successful_extractions", 0)
    try:
        successful = int(successful)
    except (ValueError, TypeError):
        successful = 0
    if successful <= 0:
        return None

    core = set(core_order)
    for field, info in field_coverage.items():
        if not isinstance(info, dict) or str(field).lower() not in core:
            continue
        status = str(info.get("status") or "").upper()
        cov = info.get("coverage", info.get("coverage_pct"))
        is_zero = status == "MISSING"
        if isinstance(cov, str):
            try:
                is_zero = is_zero or float(cov.strip().rstrip("%")) < 1.0
            except ValueError:
                pass
        elif isinstance(cov, (int, float)):
            is_zero = is_zero or float(cov) < 1.0
        if is_zero:
            return field
    return None


def _requested_field_zero_coverage(report: dict, state: ScrapeState) -> list[str]:
    """T2.8: user-REQUESTED non-core fields the scraper left at ~0% coverage.

    Core misses route through ``_core_field_zero_coverage`` (strict — forces a
    remap retry, job-337). A requested non-core field sitting empty is a
    mapping bug too, but it must not escalate severity by itself: this
    sibling only IDENTIFIES them so the caller can inject a medium targeted
    issue the writer's next cycle acts on. Returns the field names ([] none).
    """
    results = report.get("results") or {}
    field_coverage = results.get("field_coverage") or {}
    if not field_coverage:
        return []
    successful = results.get("successful_extractions", 0)
    try:
        successful = int(successful)
    except (ValueError, TypeError):
        successful = 0
    if successful <= 0:
        return []
    # [wave-36 B1] union — same two-vocabulary rule as the schema-aware set.
    try:
        from src.field_mapping import union_output_fields

        _union = union_output_fields(state)
    except Exception:
        _union = None
    requested = {
        str(f).lower() for f in (_union or state.get("target_fields") or [])
    }
    if not requested:
        return []
    core: set[str] = set()
    try:
        from src.content_types import get_content_type

        ct = get_content_type((state.get("page_type") or "product").lower())
        if ct and getattr(ct, "core_fields", None):
            core = {str(f).lower() for f in ct.core_fields}
    except Exception:
        pass
    cfg = state.get("content_type_config") or {}
    if cfg.get("core_field_names"):
        core = {str(f).lower() for f in cfg["core_field_names"]}

    missing: list[str] = []
    for field, info in field_coverage.items():
        fkey = str(field).lower()
        if fkey not in requested or fkey in core:
            continue
        if not isinstance(info, dict):
            continue
        status = str(info.get("status") or "").upper()
        cov = info.get("coverage", info.get("coverage_pct"))
        is_zero = status == "MISSING"
        if isinstance(cov, str):
            try:
                is_zero = is_zero or float(cov.strip().rstrip("%")) < 1.0
            except ValueError:
                pass
        elif isinstance(cov, (int, float)):
            is_zero = is_zero or float(cov) < 1.0
        if is_zero:
            missing.append(field)
    return missing


# ── T2.1/T2.2/T2.3 deterministic output signals ──────────────────────────────
# The tester's LLM misses mechanical defects (double-joined URLs, inverted
# price pairs, mapped-but-empty fields); these checks read the OUTPUT rows
# directly and never depend on the model noticing. Severity stays MEDIUM —
# routing arms only on the WRONG_VALUE+anchored-fix shape (see
# _det_blockers in route_after_testing), not on severity.

_SAMPLE_CAP = 5  # code_tester's --sample run is 5-bounded
_PRICE_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_EMPTY_STRINGS = ("", "none", "null", "[]", "n/a", "na")
# Job-303: product_analyzer mapped `ratings` → numberOfReviews (a COUNT), the
# writer shipped it, and every review-bearing product got its review count as
# its star rating. A rating must be the average/star VALUE.
_RATING_FIELDS = frozenset({
    "ratings", "rating", "average_rating", "avg_rating", "rating_value",
    "star_rating", "averagerating",
})
_COUNT_TOKEN_RE = re.compile(
    r"num(?:ber)?\s*_?of\s*_?reviews|review\s*_?count|reviews?\s*_?count",
    re.IGNORECASE,
)


def _price_value(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = _PRICE_RE.search(str(v).replace(" ", " "))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _is_double_host(url: str) -> bool:
    """True for the double-join artifact: base_url + an already-absolute URL.

    Catches both shapes seen in the wild — a duplicated scheme
    (``https://hosthttps://host/path``) and a host repeated inside the path
    (``https://host/https://host/path`` or ``https://host/host/path``).
    """
    u = str(url or "").strip()
    if u.lower().count("://") > 1:
        return True
    m = re.match(r"^[a-z][a-z0-9+.\-]*://([^/?#]+)", u.lower())
    if not m:
        return False
    host = m.group(1).split("@")[-1].split(":")[0]
    rest = u.lower()[m.end():]
    return (f"//{host}" in rest) or (f"/{host}/" in rest)


def _items_from_output_file(
    slug: str, mtime_floor: float | None = None, skip_discovery: bool = False
) -> list[dict]:
    """Read the newest scrape output's item rows (any content type).

    Scans every top-level list-of-dicts (products/articles/jobs/…) — no
    content-type coupling. Empty when nothing was written (the checks are
    then silent — same no-op-on-missing-data philosophy as the coverage gate).

    ``mtime_floor`` (job 306): the F16 best-of-N picker ranks by substantive
    count, so a PREVIOUS job's larger production output outranks this run's
    5-row sample and the checks validate the map against the wrong job's rows.
    Callers pass the current job's started_at so stale files are excluded —
    the same stale-artifact re-injection class as prod job 12.

    ``skip_discovery`` [wave-55 M1]: a ``--discover-only`` artifact holds URL
    stubs, not extraction rows — a coverage check reading it would report a
    0%-filled extraction run that never happened.
    """
    if not slug:
        return []
    import json
    import os as _os

    try:
        from .run_execution import _find_newest_output
    except Exception:
        return []
    try:
        root = _os.environ.get("PROJECT_ROOT", "/app")
        path = _find_newest_output(
            _os.path.join(root, "workspace", slug),
            _os.path.join(root, "scrapers", slug),
            slug=slug,
            mtime_floor=mtime_floor,
        )
        if not path or not _os.path.isfile(path):
            return []
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception as exc:
        logger.debug("_items_from_output_file: read failed for %s: %s", slug, exc)
        return []
    if not isinstance(data, dict):
        return []
    if skip_discovery and _is_discovery_output(data):
        return []
    for v in data.values():
        if isinstance(v, list) and v and all(isinstance(r, dict) for r in v):
            return [r for r in v if isinstance(r, dict)]
    return []


def _job_started_floor(state: ScrapeState) -> float | None:
    """mtime floor for output reads: this job's started_at (job 306).

    A floor of None means "no job context" (unit tests, playground) — the
    legacy best-of-N pick then applies. Best-effort by design: a DB hiccup
    degrades to the legacy behavior rather than blinding the checks.
    """
    job_id = (state or {}).get("job_id") if isinstance(state, dict) else None
    if not job_id:
        return None
    try:
        from scraper.models import ScrapeJob

        started = ScrapeJob.objects.only("started_at").get(pk=job_id).started_at
    except Exception:
        return None
    if not started:
        return None
    return max(0.0, started.timestamp() - 5.0)


def deterministic_output_issues(slug: str, state: ScrapeState) -> list[dict]:
    """Deterministic checks over the newest OUTPUT file rows.

    Three checks, each emitting a tester-shaped issue dict (so they land in
    ``test_report.issues`` next to the LLM's own findings):

    1. double-host URL — base+absolute double-join on >50% of rows;
    2. inverted price pair — previous_price < current_price on >50% of rows
       with both present (orient by VALUE: lower=current);
    3. mapped-but-empty field (T2.3) — a field with a non-empty selector /
       api_path in the analysis field map that is non-empty on <20% of rows.

    Requires ≥3 rows (fewer is a different failure class, already routed).
    """
    rows = _items_from_output_file(slug, mtime_floor=_job_started_floor(state))
    if len(rows) < 3:
        return []
    issues: list[dict] = []
    n = len(rows)

    # [wave-58 1d] Listing-seed no-op — the same class the run_execution
    # expansion gate fails honestly post-run, surfaced here so the TESTER's
    # report carries it (the tester's own sample is what the override reads).
    try:
        if _listing_seed_rows_unexpanded(state, rows):
            issues.append({
                "field": "url",
                "issue_type": "WRONG_VALUE",
                "severity": "high",
                "count": n,
                "description": (
                    f"Deterministic check: all {n} extracted rows ARE the "
                    "submitted listing seeds — these seeds are LISTING pages, "
                    "not items; SCRAPER_LISTING_URL discovery never ran (or "
                    "produced nothing), so Phase 1 returned nothing and the "
                    "listing pages themselves were extracted as products"
                ),
                "suggested_fix": (
                    "Implement/listen to Phase-1 discovery from the listing "
                    "seeds (SCRAPER_LISTING_URL env — run_execution injects "
                    "it): walk each listing's pagination, harvest item URLs, "
                    "then extract those. Do not extract the listing pages."
                ),
            })
        else:
            # [wave-58 guardian change 3] PARTIAL run: some rows are real
            # items but the seeds came back as rows too. Real extraction is
            # present, so this is not the veto class — a non-blocking count
            # the writer's fix cycle can act on.
            n_seed, n_total = _seed_rows_among(state, rows)
            if n_seed and n_total > n_seed:
                issues.append({
                    "field": "url",
                    "issue_type": "WRONG_VALUE",
                    "severity": "medium",
                    "count": n_seed,
                    "description": (
                        f"Deterministic check: {n_seed} of {n_total} extracted "
                        "rows ARE the submitted listing seeds (seed rows "
                        "extracted as items) — discovery partially expanded"
                    ),
                    "suggested_fix": (
                        "Keep the expanded item rows; drop the seed rows from "
                        "the output (Phase 1 must harvest item URLs from each "
                        "listing, not extract the listing pages themselves)"
                    ),
                })
    except Exception:
        pass

    dbl = sum(
        1 for r in rows
        if _is_double_host(str(r.get("url") or r.get("src_url") or ""))
    )
    if dbl > n // 2:
        issues.append({
            "field": "url",
            "issue_type": "WRONG_VALUE",
            "severity": "medium",
            "count": dbl,
            "description": (
                f"Deterministic check: {dbl}/{n} item URLs contain the host twice "
                "(base_url + already-absolute URL double-join)"
            ),
            "suggested_fix": (
                "Join with urllib.parse.urljoin(base_url, raw_url) — urljoin passes "
                "absolute URLs through unchanged; never string-concatenate a base and "
                "an absolute path."
            ),
        })

    pairs = [
        (_price_value(r.get("previous_price")), _price_value(r.get("price")))
        for r in rows
    ]
    both = [(p, c) for p, c in pairs if p is not None and c is not None]
    if both:
        inv = sum(1 for p, c in both if p < c)
        if inv > len(both) // 2:
            issues.append({
                "field": "price",
                "issue_type": "WRONG_VALUE",
                "severity": "medium",
                "count": inv,
                "description": (
                    f"Deterministic check: {inv}/{len(both)} rows have previous_price "
                    "< current_price (inverted price pair)"
                ),
                "suggested_fix": (
                    "Orient price pairs by VALUE: the lower number is the CURRENT "
                    "price, the higher is the previous/was price — regardless of the "
                    "source field names; only fall back to naming when values tie."
                ),
            })

    analysis = state.get("content_analysis") or state.get("product_analysis") or {}
    fields = analysis.get("fields") if isinstance(analysis, dict) else None
    if isinstance(fields, dict):
        for fname, meta in fields.items():
            if not isinstance(meta, dict) or not fname:
                continue
            anchor = (
                meta.get("selector") or meta.get("api_path")
                or meta.get("api_fallback_path") or meta.get("jsonld_key")
                or meta.get("attribute") or ""
            )
            if not str(anchor).strip():
                continue
            filled = sum(
                1 for r in rows
                if str(r.get(fname) or "").strip().lower() not in _EMPTY_STRINGS
            )
            if filled / n < 0.2:
                issues.append({
                    "field": str(fname),
                    "issue_type": "MISSING",
                    "severity": "medium",
                    "count": n - filled,
                    "description": (
                        f"Deterministic check: field '{fname}' is mapped ({anchor!r}) "
                        f"but empty on {n - filled}/{n} rows"
                    ),
                    "suggested_fix": (
                        f"The mapping for '{fname}' yields nothing on the live pages — "
                        "re-anchor it to a populated source (verify the selector/api_path "
                        "against the live DOM/API and prefer the structured JSON-LD/API "
                        "value over a brittle CSS path) instead of shipping empty."
                    ),
                })

    # 4. rating mapped from a review-COUNT source (job-303 class). Deliberately
    # NOT the mapped-but-empty check: products without reviews legitimately
    # leave ratings empty, so sparseness alone is a false-positive magnet. The
    # defect is in the MAP — a rating field anchored at a count field is wrong
    # wherever it fires.
    if isinstance(fields, dict):
        for fname, meta in fields.items():
            if not isinstance(meta, dict) or str(fname).lower() not in _RATING_FIELDS:
                continue
            _map_text = " ".join(
                str(meta.get(k) or "")
                for k in ("json_path", "api_path", "api_fallback_path",
                          "selector", "jsonld_key")
            )
            # Structural anchors ONLY (job 306): 'notes' is prose — the analyzer
            # legitimately writes "only has numberOfReviews (a count, not a
            # rating value)" when DECLINING to map, and regexing that prose
            # fired the check on a correct artifact. A declined map has no
            # anchor at all → empty _map_text → silent (the right verdict).
            if not _COUNT_TOKEN_RE.search(_map_text):
                continue
            if not any(
                str(r.get(fname) or "").strip() not in _EMPTY_STRINGS
                for r in rows
            ):
                continue  # nothing extracted — different failure class
            issues.append({
                "field": str(fname),
                "issue_type": "WRONG_VALUE",
                "severity": "medium",
                "description": (
                    f"Deterministic check: '{fname}' is mapped to a review-COUNT "
                    f"source ({_map_text.strip()[:80]!r}) — it carries the number "
                    "of reviews, not the star/average value"
                ),
                "suggested_fix": (
                    f"Map '{fname}' to the average-rating VALUE field "
                    "(e.g. averageRating / rating_value), never a count field "
                    "(numberOfReviews / reviewCount). The count answers 'how "
                    "many reviews exist'; the rating answers 'what score'."
                ),
            })
    return issues


def _volume_gap(report: dict, state: ScrapeState) -> str | None:
    """T2.1: discovered-vs-extracted gap, armed ONLY beyond sample scope.

    The tester's --sample run is 5-bounded: judging volume on it fails the run
    that SUCCEEDED (a job-302-shaped state — PASS / 5 extracted / 97 discovered
    — must stay silent). Arms when the tester extracted beyond the sample cap,
    the run is not scope-narrowed, discovery covered ≥2 pages' worth of URLs,
    and extraction captured <50% of them. Returns a reason string or None.
    """
    if not isinstance(report, dict):
        return None
    cov = report.get("discovery_coverage")
    if not isinstance(cov, dict) or not cov.get("ran_phase1", True):
        return None
    try:
        discovered = int(cov.get("found") or len(cov.get("discovered_urls") or []) or 0)
    except (TypeError, ValueError):
        return None
    if discovered <= 0:
        return None
    extracted = _extracted_item_count(report)
    if extracted <= _SAMPLE_CAP:
        return None  # sample-shaped run — volume is unknowable from it
    scope = (state.get("scope") or "").strip().lower()
    if scope in ("firstn", "filter") or (state.get("scope_value") or "").strip():
        return None
    nav = state.get("navigation_analysis")
    ep = (nav.get("api_endpoint") or {}) if isinstance(nav, dict) else {}
    ipp = ep.get("items_per_page")
    if not isinstance(ipp, int) or isinstance(ipp, bool) or ipp <= 0:
        ipp = cov.get("items_per_page")
        if not isinstance(ipp, int) or isinstance(ipp, bool) or ipp <= 0:
            return None  # no page-size denominator → gate stays silent
    if discovered >= 2 * ipp and extracted < 0.5 * discovered:
        return (
            f"volume gap: discovery found {discovered} URLs (≥2 pages of {ipp}) but "
            f"the run extracted only {extracted} (<50%) — pagination/discovery is "
            "stopping early, not the strategy"
        )
    return None


def _log_cascade(state: ScrapeState, action: str, reason: str) -> None:
    """[T3.13h] One SessionLog row per test-cascade cycle.

    During the 70-112 campaign the job log showed verdicts and re-runs but
    never the ROUTER's decision (which arm fired, why, on which retry) — every
    re-drive RCA needed celery log archaeology to reconstruct the cascade.
    This mirrors graph._log_event_row (lazy import: graph imports this module's
    node, so a module-level import would be circular).
    """
    try:
        job_id = (state or {}).get("job_id")
        if not job_id:
            return
        from ..graph import _log_event_row

        _log_event_row(
            job_id,
            "route_after_testing",
            "[CASCADE] action={action} retry={retry}/{max_retries} "
            "strategy={strategy} remaps={remaps} reason={reason}".format(
                action=action,
                retry=state.get("test_retry_count", 0),
                max_retries=MAX_TEST_RETRIES,
                strategy=(state.get("scraper_analysis") or {}).get("strategy", "")
                if isinstance(state.get("scraper_analysis"), dict)
                else "",
                remaps=state.get("remap_count", 0),
                reason=str(reason)[:200],
            ),
        )
    except Exception:
        pass


def draft_file_fp(path: str) -> str:
    """[wave-22 B2] sha1 of the draft on disk ("" when absent/unreadable).

    Self-contained (no graph import — graph imports this module's node, so the
    reverse would be circular). The tester node uses the same helper to stamp
    ``last_tested_draft_fp``; the router uses it to compare, so both sides
    hash identically by construction.
    """
    import hashlib

    try:
        with open(path, "rb") as fh:
            return hashlib.sha1(fh.read()).hexdigest()
    except OSError:
        return ""


def _gate_is_contract_bad(gate) -> bool:
    """[wave-48 T4] Is the tester's ``deterministic_gate`` stamp a CLI-contract
    violation? Narrowed from whole-value truthiness so the belt cannot be
    hijacked by a non-contract annotation riding the same key: legacy STRING
    stamps (tests/test_cli_contract.py:329) and dicts carrying
    ``violation_kind`` (wave-40 call gate) stay contract-bad; any other dict
    is diagnostic, not a violation."""
    if not gate:
        return False
    if isinstance(gate, str):
        return True
    if isinstance(gate, dict):
        # Key presence, not value truthiness (a stamped kind is never empty).
        is_violation = "violation_kind" in gate
        return is_violation
    return True


# [wave-48 T4] Coverage verdicts the LADDER already owns — a known-yield-gap
# stamp must never fire on top of them (navigate_error/dedup_flat are FAIL
# verdicts with their own routing; phase1_skipped is a code verdict;
# checkpoint_reused means the yield lives in the reused set, not the
# coverage block; skipped means Phase 1 never ran).
_KYG_BLOCKED_STOP_REASONS = frozenset(
    {"navigate_error", "dedup_flat", "phase1_skipped", "checkpoint_reused",
     "skipped",
     # [wave-57 class 3] the duplicate-shell verdict is already a coverage
     # FAIL with its own cascade routing — the yield-gap gate must not
     # double-fire on top of it.
     "client_shell_duplicate"}
)

# [wave-48 T4 → wave-48b] The known-yield-gap checker and its routing were
# originally gated behind LISTING_YIELD_GATE for the local e2e. The env gate
# was REMOVED (owner call, wave-45b rule: an env var is not a proper switch —
# the reviewed merge/deploy is the switch; revert the commit to disable).


def known_yield_gap_issue(state: ScrapeState, report: dict) -> dict | None:
    """[wave-48 T4] Deterministic known-yield-gap detector (job 1082 class).

    Fires only when the run PROVED the source offers more than discovery
    shipped, via one of two independent measurements:

    - Source A ("probe"): the listing probe measured the HTML as a
      client-rendered shell (``listing_client_rendered`` — zero item
      anchors, rich body, HTTP rung won). An http_requests draft built on
      that HTML can only ever see what the shell embeds, so expected yield
      is the intake scope.
    - Source B ("traverse"): the browser traverse HONESTLY reached the
      listing (``traverse_reached`` — NOT the fabricated
      ``discovery.listing_reached`` the root fallback stamps True) with >= 5
      same-host item URLs in view, yet extraction shipped fewer than
      min(len(examples), scope_target).

    Returns a HIGH-severity issue dict for the router, or None. Never
    raises: ``discovered_urls`` is an INT in the templates, so ``len()`` of
    it would TypeError inside the router (the _volume_gap precedent).
    Unconditional since wave-48b (wave-45b: the merge is the switch).
    """
    if not isinstance(state, dict) or not isinstance(report, dict):
        return None
    if (state.get("input_mode") or "") not in (
        "navigation",
        "list_page",
        "search_term",
    ):
        return None
    cov = report.get("discovery_coverage")
    if not isinstance(cov, dict):
        return None
    stop = str(cov.get("stop_reason") or "")
    if not stop or stop in _KYG_BLOCKED_STOP_REASONS:
        return None
    raw = cov.get("found")
    if raw is None:
        raw = cov.get("discovered_urls")
    try:
        discovered = int(raw or 0)
    except (TypeError, ValueError):
        discovered = 0
    if discovered < 0:
        discovered = 0

    def _scope_floor() -> int:
        try:
            from .run_execution import _scope_target

            return max(1, int(_scope_target(state)))
        except Exception:
            return 1

    source = ""
    expected = None
    probe = state.get("probe_result")
    probe = probe if isinstance(probe, dict) else {}
    lc = probe.get("listing_connectivity")
    lc = lc if isinstance(lc, dict) else {}
    if lc.get("listing_client_rendered"):
        # [wave-48b H2] job-524 revolve guard, mirroring the T2 flip in
        # graph._derive_strategy: the listing probe's rung list rides the PDP
        # winner, and _is_http_method counts fingerprint_* as HTTP-flavoured —
        # so on a fingerprint/stealth-proven site a content-rich 0-anchor
        # shell stamps ``listing_client_rendered`` without any browser rung
        # having measured the lane. Steering discovery to a vanilla browser
        # lane there repeats the documented 2×1800s burn. Source B is
        # intentionally NOT guarded: an honest traverse_reached IS positive
        # evidence the browser lane reaches.
        _pdp_method = str(
            ((probe.get("connectivity") or {}).get("method_that_worked")) or ""
        )
        if not _pdp_method.startswith(
            (*STEALTH_METHOD_PREFIXES, *FINGERPRINT_METHOD_PREFIXES)
        ):
            # Source A: the probe MEASURED the shell.
            source, expected = "probe", _scope_floor()
    if not source:
        # Source B: the traverse's own verdict. The root fallback fabricates
        # discovery.listing_reached=True — keying on that would arm the gate
        # on exactly the jobs where the listing was NEVER reached. Also the
        # fallback when Source A declined (H2): the traverse itself is
        # positive evidence the browser lane reaches.
        nav = state.get("navigation_analysis")
        nav = nav if isinstance(nav, dict) else {}
        notes = str(nav.get("traverse_notes") or "").lower()
        if (
            nav.get("traverse_reached")
            and not nav.get("wrong_site_abort")
            and "wrong-site" not in notes
            and "wrong site" not in notes
        ):
            links = nav.get("item_links")
            examples = links.get("url_examples") if isinstance(links, dict) else None
            examples = [
                u for u in (examples or []) if isinstance(u, str) and u.startswith("http")
            ]
            if len(examples) >= 5:
                source = "traverse"
                expected = min(len(examples), _scope_floor())
    if not source or expected is None:
        return None
    if discovered >= expected:
        return None
    return {
        "severity": "high",
        "field": "discovery",
        "source": source,
        "expected": expected,
        "discovered": discovered,
        "description": (
            f"Deterministic check: known yield gap — discovery shipped "
            f"{discovered} of >= {expected} items the source demonstrably "
            f"offers (stop_reason={stop}, source={source})"
        ),
    }


# ── [wave-93.4 P1 §1] Complaint-class ontology ─────────────────────────────
# Deterministic per-issue classification of a test report into
# wall / infra / harness / code / mapping, from evidence the pipeline
# already gathered (infra markers, launch/transport regexes, blocked
# vocabulary, discovery stop_reason, extracted-item count, banked-URL
# checkpoint count). Zero new probes, zero LLM calls, zero new STATE keys —
# the class rides the report dict (report keys are free; wave-40 contract).
# Consumers: the router wall lane (§2a), the writer brief (§3), and the
# finalize diagnosis (§2e).

def _issue_text(i: dict) -> str:
    """The three-vocabulary read (message + description + details) — the
    same channels _summarize_test_report and graph's deterministic inserts
    write."""
    return f"{i.get('message', '')} {i.get('description', '')} {i.get('details', '')}"


def _marker_hit(txt: str) -> bool:
    """Infra/transport vocabulary: browser_http._INFRA_MARKERS (wave-37 +
    wave-93.4 B2 extension) plus this module's _TRANSPORT_DEATH_RE driver/
    relay family. P2 owns the strings; this module owns the routing."""
    from ..tools.browser_http import _INFRA_MARKERS

    return any(m in txt for m in _INFRA_MARKERS) or bool(
        _TRANSPORT_DEATH_RE.search(txt)
    )


def _rem_field_of(i, report) -> bool:
    """True when the issue carries a FIELD identity the report's remediation
    names. [master R3 GAP 1] Defensive fixed form — NEVER fires on an empty
    field: the round-2 tail's ``"" in [""]`` shape was always-True on
    fieldless (reason-only) issues, which would silently disarm the wall lane
    AND the conversion gate."""
    f = str(i.get("field") or "").strip()
    if f:
        rem = report.get("remediation") if isinstance(report, dict) else None
        if isinstance(rem, dict):
            fields = [str(x).strip() for x in (rem.get("fields") or [])]
            rf = str(rem.get("field") or "").strip()
            if rf:
                fields.append(rf)
            return f in fields
    return False


def _concrete_scraper_fix(report, *, wall_proven: bool = False) -> bool:
    """The NARROW fixability bar (§1d) — deliberately NOT the permissive
    wave-20 ``_remediation_scraper_diagnosis`` (whose reason-only arm would
    make every default-target report "fixable" and dead-keep the wall lane).

    [master §1c item 1] ``wall_proven`` guard comes FIRST: a proven-wall
    report carrying remediation.fields must not re-arm the writer through
    the concrete bar (2665 c3: description/category fields on a 403-all-
    tiers zero-item run). Kept pure — the wall_proven inputs are computed in
    the derivation and passed in."""
    if wall_proven:
        return False
    rem = report.get("remediation") if isinstance(report, dict) else None
    if not (isinstance(rem, dict) and rem.get("target") == "scraper"):
        return False
    if str(rem.get("field") or "").strip():
        return True
    if str(rem.get("fix") or "").strip():
        return True
    return bool(rem.get("fields"))


def _primary_class(per_issue: dict, issues: list) -> str:
    """The verdict's headline class: the first HIGH-severity issue's class,
    else the first classified issue's class, else the conservative default."""
    for idx, i in enumerate(issues):
        if (
            idx in per_issue
            and str(i.get("severity") or "").lower() == "high"
        ):
            return per_issue[idx]
    for idx in sorted(per_issue):
        return per_issue[idx]
    return "code"


def derive_complaint_classes(report, *, checkpoint_urls: int = -1) -> dict:
    """[wave-93.4 P1 §1c] PURE deterministic complaint-class derivation.

    Dict-in, dict-out, zero I/O, zero LLM, zero sleeps. Per-issue
    first-hit-wins: (1) infra vocabulary, (2) SEED_STAGE_ABSENT_STAMP,
    (2b) FileNotFoundError seed vocabulary, (3) divergence-zero-discovery
    claim → code, (4) evidence-anchored wall, (4b) field-gap complaint on a
    proven wall, (5) remediation-named field → mapping, (6) default code.

    Wall bar [C2-B1/RS-D7]: the wall CLASS is evidence-anchored, never
    word-level — ``wall_proven`` needs items==0 AND (checkpoint banked >0 OR
    all-tiers evidence OR a wall stop_reason). A zero-item code bug that
    merely DESCRIBES with blocked vocabulary keeps class=code (one legacy
    writer cycle = today's behavior; job-1641 FP family preserved).

    Returns the version-1 summary dict; ``issue_classes`` (aligned to the
    RAW issue list, None for non-dict entries) lets the stamp apply per-issue
    classes without re-deriving."""
    if not isinstance(report, dict):
        report = {}
    raw_issues = report.get("issues") or []
    issues = [i for i in (raw_issues or []) if isinstance(i, dict)]
    crash = str(report.get("crash_error") or "")
    if not crash and isinstance(report.get("script_checks"), dict):
        crash = str(
            report["script_checks"].get("crash_error")
            or report["script_checks"].get("error_message")
            or ""
        )
    cov = (
        report.get("discovery_coverage")
        if isinstance(report.get("discovery_coverage"), dict)
        else {}
    )
    stop = str(cov.get("stop_reason") or "")
    items = _extracted_item_count(report)
    try:
        found = int(cov.get("found") or 0)
    except (TypeError, ValueError):
        found = 0

    corpus = crash + " " + " ".join(_issue_text(i) for i in issues)
    from ..tools.browser_http import report_is_infra_blocked

    run_infra = bool(report_is_infra_blocked(report)) or bool(
        _LAUNCH_FAILURE_RE.search(crash)
    )
    # [master §1c] all-tiers evidence — computed HERE, above wall_proven:
    # the stop_reason channel (stamped at the graph's all-tiers flip), the
    # corpus phrase, or the tier-ladder prose co-occurrence (a "missing UA
    # header" code bug never says "tiers" — keeps the C2-B1/D7 guard).
    all_tiers_evidence = (
        stop == "all_tiers_blocked"
        or bool(re.search(r"\bon all (?:proxy |browser )?tiers\b", corpus, re.I))
        or bool(
            re.search(
                r"\b(?:403|407|425|blocked|forbidden|denied)\b[^,\n]{0,40}\btiers\b"
                r"|\btiers\b[^,\n]{0,40}\b(?:403|407|425|blocked|forbidden|denied)\b",
                corpus,
                re.I,
            )
        )
    )
    # D4 divergence (2665 cycle 1): THIS window fetched + parsed HTTP-200
    # rows while discovery claimed 0 — the site was reachable, so "discovery
    # returned 0" is a link-extraction BUG, never a wall.
    divergence = items > 0 and found == 0 and not run_infra
    # D4 wall-confident (2665 cycle 4): checkpoint banked >0 proves the LOGIC
    # while the CURRENT window is blocked.
    checkpoint_proven = checkpoint_urls > 0
    wall_proven = items == 0 and (
        checkpoint_proven or all_tiers_evidence or stop in _ACCESS_WALL_STOP_REASONS
    )

    per_issue: dict = {}
    for idx, i in enumerate(raw_issues):
        if not isinstance(i, dict):
            continue
        txt = _issue_text(i)
        if _marker_hit(txt) or _LAUNCH_FAILURE_RE.search(txt):
            per_issue[idx] = "infra"        # 1. transport text outranks all
        elif SEED_STAGE_ABSENT_STAMP in txt:
            per_issue[idx] = "harness"      # 2. the heal's absent stamp (P2 A.4)
        elif _SEED_MISSING_RE.search(txt):
            per_issue[idx] = "harness"      # 2b. FileNotFoundError vocabulary (2579 c3)
        elif divergence and _ZERO_DISCOVERY_CLAIM_RE.search(txt):
            per_issue[idx] = "code"         # 3. D4a — fixable link-extraction bug
        elif (
            items == 0
            and not divergence
            and _BLOCKED_RE.search(txt)
            and wall_proven
        ):
            per_issue[idx] = "wall"         # 4. evidence-anchored wall
        elif wall_proven and _rem_field_of(i, report):
            per_issue[idx] = "wall"         # 4b. field gap downstream of the wall
        elif _rem_field_of(i, report):
            per_issue[idx] = "mapping"      # 5. remediation-named field
        else:
            per_issue[idx] = "code"         # 6. default = fixable (legacy behavior)

    concrete_diag = _concrete_scraper_fix(report, wall_proven=wall_proven)
    has_fixable = (
        any(c in ("code", "mapping") for c in per_issue.values())
        or concrete_diag
        or items > 0
    )
    return {
        "version": 1,
        "primary_class": _primary_class(per_issue, raw_issues),
        "classes_present": sorted(set(per_issue.values())),
        "has_fixable_issues": has_fixable,
        "concrete_scraper_diagnosis": concrete_diag,
        "divergence": "discovery_zero_vs_seed_yield" if divergence else "",
        "checkpoint_urls": int(checkpoint_urls),
        "extracted_items": items,
        "all_tiers_evidence": all_tiers_evidence,
        "issue_classes": [per_issue.get(idx) for idx in range(len(raw_issues or []))],
    }


def stamp_complaint_classes(
    report, *, workspace_dir, checkpoint_urls
) -> dict:
    """[wave-93.4 P1 §2d] Derive → stamp → write back ONE key.

    The ONLY I/O in the family: derives the summary, sets
    ``report["complaint_classes"]`` + per-issue ``issue["complaint_class"]``
    (in-memory), and writes ONLY the ``complaint_classes`` key back into
    ``workspace/{slug}/test_report.json`` — the archived copy tasks.py reads
    is a raw FILE copy (_preserve_test_report), so without the write-back the
    terminal diagnosis would never see the class. Every other on-disk key
    stays byte-identical. Missing file → skip the write (nothing to enrich).
    """
    summary = derive_complaint_classes(report, checkpoint_urls=checkpoint_urls)
    report["complaint_classes"] = summary
    issue_classes = summary.get("issue_classes") or []
    raw_issues = report.get("issues")
    if isinstance(raw_issues, list):
        for idx, i in enumerate(raw_issues):
            if (
                isinstance(i, dict)
                and idx < len(issue_classes)
                and issue_classes[idx]
            ):
                i["complaint_class"] = issue_classes[idx]
    try:
        import json as _json
        import os as _os

        path = _os.path.join(workspace_dir or "", "test_report.json")
        if _os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                on_disk = _json.load(fh)
            if isinstance(on_disk, dict):
                on_disk["complaint_classes"] = summary
                with open(path, "w", encoding="utf-8") as fh:
                    _json.dump(on_disk, fh)
    except Exception as exc:
        logger.debug(
            "stamp_complaint_classes: workspace write-back skipped: %s", exc
        )
    return report


def _complaint_verdict(report) -> dict | None:
    """Router-side read: None when the report is unstamped or the stamp is
    a foreign version."""
    if not isinstance(report, dict):
        return None
    cc = report.get("complaint_classes")
    return cc if isinstance(cc, dict) and cc.get("version") == 1 else None


def _exhausted_cleanup_redirect(
    state: ScrapeState,
    dest: str,
    *,
    cov_reason=None,
    missing_core=None,
    contract_bad=False,
    count_regression=None,
    volume_reason=None,
    det_blockers=None,
    known_yield_gap=False,
) -> str:
    """[W26-3/prod-410] Terminal-cleanup invariant: an exhausted arm may not
    end the job while a working scraper sits on disk.

    When ALL SEVEN ground-truth vetoes are clean (the same axes the
    GROUND-TRUTH PASS arm checks: discovery-coverage, empty-core,
    CLI-contract, count-regression, volume-gap, deterministic blockers —
    plus wave-48's known-yield-gap) AND
    ``_scraper_has_real_items(min_count=1)`` holds, ``cleanup`` is a
    contradiction — the job just proved it works. Route to execution
    instead. Prod 410: tester PASS 0.82 + 1 real product + 48 URLs died in
    the exhausted-cascade arm because the freshness floor (W26-10) blinded
    every min_count>=1 rescue. This invariant is the belt behind those
    rescues: vetoes clean ⇒ cleanup is unreachable.

    [wave-48 T4] ``known_yield_gap`` is the seventh veto: the rescue would
    re-run execution with the SAME strategy and re-apply exactly the
    starvation the override veto just blocked — buying nothing. A kyg run
    terminates honestly instead.

    [wave-74 task-2/job-1832, C1] The ground truth must be a DISCOVERY yield,
    not seed rows: the seven vetoes include no input-mode term and
    ``_discovery_coverage_failure`` is a deliberate no-op on a missing block,
    so a seed-only run (no ``discovery_coverage``) sailed through every veto
    and this invariant converted the honest cleanup into the doomed execution
    the suppression arms had just refused. Same conjunct as T2's rescue arms —
    ``_discovery_evidence_ok`` on the test report, ``url_list`` exempt (seeds
    ARE its input contract). The prod-410 purpose is untouched: that shape's
    run walked phase 1 with yield, which passes the evidence term.
    """
    if dest != "cleanup":
        return dest
    if (
        not cov_reason
        and not missing_core
        and not contract_bad
        and not count_regression
        and not volume_reason
        and not det_blockers
        and not known_yield_gap
        and _scraper_has_real_items(state, min_count=1)
        and (
            (state.get("input_mode") or "").strip() == "url_list"
            or _discovery_evidence_ok(state.get("test_report") or {})
        )
    ):
        logger.warning(
            "route_after_testing: exhausted arm tried cleanup but the seven "
            "vetoes are clean and the output holds real items backed by real "
            "phase-1 discovery evidence — routing to run_execution "
            "(terminal-cleanup invariant)"
        )
        _log_cascade(
            state, "working-scraper-rescue",
            "exhausted-arm cleanup vetoed: seven vetoes clean + real items on "
            "disk (phase-1 discovery evidence or url_list seeds) → "
            "run_execution",
        )
        return "run_execution"
    return dest


def _terminal_after_retest_check(state: ScrapeState, dest: str) -> str:
    """[wave-22 B2] Never terminate on a draft the tester never judged.

    Prod shape (329): a leaked writer thread edited the draft AFTER the
    tester's verdict; the cascade then terminated on a report describing a
    draft that no longer exists. Before ANY terminal cleanup/human_approval,
    if the current draft's fingerprint differs from the last JUDGED one, spend
    ONE forced tester pass on what is actually on disk.

    Guards (each returns ``dest`` unchanged):
    - per-job cap 1 via ``forced_retest_count`` — the tester node consumes the
      allowance when it enters with this exact mismatch signature, so a
      forced pass that fails to produce a verdict cannot bounce here forever;
    - ``tester_wall_clock_timeouts >= 2`` — twice against the same wall is a
      wall, not a draft that needs testing (the ×2 arm stays authoritative);
    - no prior judged fingerprint — nothing was ever tested (fresh job shapes
      route through the no-report ladder instead);
    - no readable draft — nothing on disk to test.
    """
    if dest not in ("cleanup", "human_approval"):
        return dest
    if int(state.get("forced_retest_count") or 0) >= 1:
        return dest
    if int(state.get("tester_wall_clock_timeouts") or 0) >= 2:
        return dest
    last_fp = str(state.get("last_tested_draft_fp") or "")
    if not last_fp:
        return dest
    slug = str(state.get("site_slug") or "")
    if not slug:
        return dest
    import os as _os

    path = _os.path.join(
        _os.environ.get("PROJECT_ROOT", "/app"),
        "workspace", slug, "scraper_draft.py",
    )
    cur_fp = draft_file_fp(path)
    if not cur_fp or cur_fp == last_fp:
        return dest
    logger.warning(
        "route_after_testing: draft changed since last verdict (fp %s…→%s…) "
        "→ ONE forced re-test before %s",
        last_fp[:8], cur_fp[:8], dest,
    )
    _log_cascade(state, "forced-retest", "draft ≠ last tested draft")
    return "code_tester"


def _remediation_fingerprint(report) -> str:
    """[wave-22 B3] Structural identity of a report's remediation ask.

    NEVER hashes the free-text ``fix`` — writers paraphrase the same defect a
    dozen ways and a text hash would call every cycle "new" (the ballooning
    loop re-opened). Key = target + field + sorted issue-type set + exception
    class. "" when the report carries nothing structural to attempt.
    """
    if not isinstance(report, dict):
        return ""
    rem = report.get("remediation")
    if not isinstance(rem, dict):
        return ""
    target = str(rem.get("target") or "").strip()
    # [wave-32 C3] Multi-field verdicts carry ``fields`` (a list — the same
    # shape the remap arm consumes); key them as the sorted comma-join so
    # distinct sets stop colliding on field="" and wave-29 B5's retry lines
    # match across cycles. Single-``field`` behavior is byte-identical.
    field = (
        str(rem.get("field") or "").strip()
        or ",".join(sorted(str(f) for f in (rem.get("fields") or [])))
    )
    types = sorted(
        {
            str(i.get("issue_type") or "").strip().upper()
            for i in (report.get("issues") or [])
            if isinstance(i, dict)
        }
        - {""}
    )
    crash = str(report.get("crash_error") or "")
    _m = _TRACEBACK_RE.search(crash)
    exc = _m.group(0).split(":")[0].strip() if _m else ""
    if not (target or field or types or exc):
        return ""
    import hashlib
    import json as _json

    payload = _json.dumps(
        {"target": target, "field": field, "issue_types": types, "exception": exc},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _terminal_after_grace_check(state: ScrapeState, dest: str) -> str:
    """[wave-22 B3] One grace fix cycle when the exhausted ladder would
    terminate with a NEVER-attempted remediation sitting in the report.

    Prod shape (359/360): the tester isolated the defect with
    ``remediation.target`` + a concrete field, but the retry budget was gone —
    the fix was never attempted. Grants ONE writer cycle for a structurally
    NEW remediation only; the writer node appends each attempted fingerprint
    to ``remediation_fps_seen`` and consumes the ``remediation_grace_used``
    allowance when it enters on the grace signature, so a repeat diagnosis
    (same structure, new prose) cannot re-open the ballooning loop.

    Guards (each returns ``dest`` unchanged):
    - FINAL_RETRY_SENTINEL — a human-approved final retry has its own
      contract; the grace never overrides it;
    - no structural fingerprint in the report — nothing concrete to attempt;
    - fingerprint already attempted this job;
    - per-job allowance spent (hard cap 1).
    """
    if dest not in ("cleanup", "human_approval"):
        return dest
    if state.get("test_retry_count") == FINAL_RETRY_SENTINEL:
        return dest
    if int(state.get("remediation_grace_used") or 0) >= 1:
        return dest
    fp = _remediation_fingerprint(state.get("test_report"))
    if not fp:
        return dest
    if fp in (state.get("remediation_fps_seen") or []):
        return dest
    # [wave-71 W1i] A remediation targeting a documented-unavailable field is
    # not "never-attempted" — it is UNATTEMPTABLE: a writer cycle cannot
    # create content the site does not publish (1637 seq 531's 4th window
    # chased exactly this). Always-on since wave-72.
    _rem = (state.get("test_report") or {}).get("remediation") or {}
    if isinstance(_rem, dict):
        _rem_fields = [f for f in ([_rem.get("field")] + list(_rem.get("fields") or [])) if f]
        # [wave-72 Path B] declared fields join documented ones (F5): a
        # declared field is unattemptable — the grace must not re-arm.
        if any(
            _field_documented_unavailable(state, str(f))
            or str(f) in _declared_unavailable_set(state)
            for f in _rem_fields
        ):
            logger.warning(
                "route_after_testing: remediation targets a documented-"
                "unavailable field (%s) — grace not re-armed",
                ", ".join(str(f) for f in _rem_fields),
            )
            _log_cascade(
                state, "grace-field-unavail-exempt",
                "remediation targets a field documented unavailable in "
                "content_analysis → one grace cycle cannot fix it",
            )
            return dest
    logger.warning(
        "route_after_testing: exhausted ladder but report carries a "
        "never-attempted remediation (fp %s…) → ONE grace code_writer cycle",
        fp[:8],
    )
    _log_cascade(state, "remediation-grace", "new remediation, budget exhausted")
    return "code_writer"


# [wave-55 M2] Tester dead-site verdicts: ``site_status`` values that mean the
# store itself is gone (prod 1205's ``DEAD_STORE_SUNSET``). Substring match on
# the normalized value so compound stamps ("site_dead", "parked_domain") match
# without enumerating every wording an LLM has produced.
_DEAD_SITE_TOKENS = (
    "dead", "sunset", "closed", "cease", "defunct", "parked", "out_of_business",
)

# [wave-55 GAP-2] …but a substring test cannot read negation: the tester that
# writes ``not_dead`` / ``dead_store_ruled_out`` is describing a LIVE site, and
# every one of those contains ``dead``. A value carrying a negation marker is
# skipped before the token test — a live site's run must not die on a "not".
# ``not`` is deliberately bare: it covers ``not_dead``, ``not dead`` and
# ``notdead`` in one marker, and no dead stamp in the vocabulary contains it.
_DEAD_SITE_NEGATIONS = (
    "not", "no_", "ruled_out", "alive", "active", "live", "operational",
)


def _dead_store_evidence(report: dict) -> str:
    """[wave-55 M2] The tester's own dead-site verdict, "" when there is none.

    Reads the two stamps the tester's dead-site handling produces — a
    top-level ``site_status`` and ``dead_site_assessment.site_status``
    (prod 1205 wrote both). Only the REPORT is read: a stale
    ``product_analysis`` verdict from a previous job must not fail this one.
    Negated values (``not_dead``, ``ruled_out``, ``operational``) are never
    evidence — see ``_DEAD_SITE_NEGATIONS``.
    """
    if not isinstance(report, dict):
        return ""
    stamps = [report.get("site_status")]
    assessment = report.get("dead_site_assessment")
    if isinstance(assessment, dict):
        stamps.append(assessment.get("site_status"))
        stamps.append(assessment.get("status"))
    for raw in stamps:
        value = str(raw or "").strip().lower()
        if not value or any(neg in value for neg in _DEAD_SITE_NEGATIONS):
            continue
        if any(tok in value for tok in _DEAD_SITE_TOKENS):
            return value
    return ""


def _fast_fail_escalation_enabled() -> bool:
    """[wave-40 T1 guard 5] Kill-switch for the A5 named fast-fail arm.

    ``fast_fail_detail`` was an UNDECLARED channel until wave-40 T1 — the
    tester's stamp was stripped from every node return, so this arm never fired
    and no behavior ever accrued to it. Declaring the channel would have
    activated it silently as a side effect; instead it stays OFF by default and
    must be switched on deliberately with ``SCRAPER_FAST_FAIL=1`` (a prod
    rollout decision, not a code-path accident).
    """
    import os

    return str(os.environ.get("SCRAPER_FAST_FAIL", "0")).strip().lower() in (
        "1", "true", "yes", "on",
    )


def _terminal_pass_rescue_enabled() -> bool:
    """[wave-71 W1iv] SCRAPER_TERMINAL_PASS_RESCUE env; anything but
    {1,true,yes,on} → False → byte-identical router (default-OFF allow-set,
    sibling of the wave-71 documented-unavailable contract — which went
    always-on in wave-72 and lost its own switch)."""
    import os

    return str(os.environ.get("SCRAPER_TERMINAL_PASS_RESCUE", "0")).strip().lower() in (
        "1", "true", "yes", "on",
    )


def route_after_testing(state: ScrapeState) -> str:
    report = state.get("test_report")
    retry_count = state.get("test_retry_count", 0)
    is_final_attempt = retry_count == FINAL_RETRY_SENTINEL

    # [wave-16 B3] Pre-flight park: the tester never ran because browser_service
    # was unhealthy at node entry (its pre-flight stamps this flag and skips
    # the invocation). There is no draft verdict to judge — park (non-terminal,
    # beat-resumed on recovery) rather than fall into the no-report retry arms
    # and regenerate a draft against a dead gateway.
    #
    # [wave-37 W37-NEW-A] Report-level sibling: the tester DID run but every
    # failure signal in its report is browser-service infra (prod 671/672 —
    # the outage banner landed inside the written report and burned 4 retest
    # arms). Classify before the verdict ladder; park without consuming an
    # arm. navigate_throttled graduates from wave-24's backoff-retest to the
    # budget-bounded park (the parked-time budget, not the retest cap, now
    # bounds sustained-outage exposure).
    from ..tools.browser_http import report_is_infra_blocked

    _infra = report_is_infra_blocked(report or {})
    # [wave-40 T1 guard 1] browser_unavailable_detail is now a DECLARED channel
    # (it used to be stripped, so this arm only ever fired on _infra). The
    # detail is cleared on every tester pass that actually runs (graph.py's
    # success stamp) and on run_execution's non-infra returns, but a resume
    # path can still land here holding a stale detail. Only trust it when there
    # is NO report to judge — a real verdict means the gateway was up, and
    # parking on a stale detail would loop the park forever.
    if _infra or (state.get("browser_unavailable_detail") and not report):
        if _infra and not state.get("browser_unavailable_detail"):
            # Routing functions cannot mutate state — log loudly so the
            # SessionLog carries the classification (the park node's own
            # detail recovery can't see a report-only outage).
            logger.warning(
                "route_after_testing: test report is INFRA-blocked (%s) — "
                "parking without consuming a cascade arm (retry_count stays %s)",
                _infra[:120],
                state.get("test_retry_count"),
            )
        _log_cascade(
            state,
            "park-browser-service",
            "tester pre-flight: gateway unhealthy" if not _infra
            else f"report-level infra outage: {_infra[:120]}",
        )
        return "park_browser_unavailable"

    # [wave-22 A5] Named fast-fail: the tester died on its invoke wall clock
    # with no test_report.json on disk (stamped by the node — routing
    # functions receive state, not a way to compute it). The no-report ladder
    # below cannot rescue this: every rung re-burns a full window against the
    # same wall. Terminal cleanup with the named detail (recoverable via
    # re-drive), in BOTH skip_approvals modes.
    # [wave-40 T1 guard 5] Declaring fast_fail_detail turned this arm live for
    # the first time; it stays behind SCRAPER_FAST_FAIL (default off) so no
    # unreviewed behavior change rides a declaration into prod.
    if state.get("fast_fail_detail") and _fast_fail_escalation_enabled():
        _ff_detail = str(state.get("fast_fail_detail"))
        logger.error(
            "route_after_testing: fast-fail → cleanup (%s)", _ff_detail[:160]
        )
        _log_cascade(state, "fast-fail", _ff_detail[:120])
        return "cleanup"

    # Route functions return only a node name (no state update possible), so
    # the exhausted-retries error is recorded by the CALLER (code_tester's
    # exhausted-retry return) — see _invoke_code_tester. This fn only routes.
    # [wave-55 GAP-1a round-7] The no-report rescue arms below are guarded on
    # `_scraper_has_real_items` alone, and they sit ABOVE the `missing_core`
    # computation — hoist the read so the veto reaches them. The artifact
    # branch needs no report (that is its point), and a report-less run whose
    # output is readable is exactly the shape the rescue arm trusts.
    _nr_missing_core = _core_field_zero_coverage(report or {}, state)
    # [wave-71 W1i] Effective veto value for the no-report rescue arms —
    # documented-unavailable columns must not veto rescues either.
    _nr_missing_core_gate = _effective_missing_core(state, _nr_missing_core)
    if not report:
        # [job-81 N-C] Two consecutive code_tester wall-clock deaths and no
        # verdict for the current attempt: the draft is UNJUDGED, not failed
        # — regenerating it (the default no-report ladder below) would
        # discard usable work. Escalate: a human decides re-test vs execute
        # vs cancel; under skip_approvals an auto-approved retry would just
        # burn a third window against the same wall, so it's an honest
        # cleanup instead. The interrupt_* fields are staged by the tester
        # node (routing functions cannot mutate state).
        _twc = int(state.get("tester_wall_clock_timeouts") or 0)
        if _twc >= 2:
            if state.get("skip_approvals", False):
                logger.error(
                    "route_after_testing: code_tester wall-clock ×2 + "
                    "skip_approvals → cleanup (honest failure, draft unjudged)"
                )
                return "cleanup"
            logger.error(
                "route_after_testing: code_tester wall-clock ×2, no verdict "
                "→ human_approval (draft unjudged)"
            )
            return _terminal_after_retest_check(state, "human_approval")
        if is_final_attempt:
            # Output-file rescue: even with no test_report, the scraper may have
            # produced real output during testing. Under skip_approvals,
            # field_confirmation goes straight to run_execution.
            _rescue_min = 1 if (state.get("input_mode") or "") in ("url_list", "list_page") else 3
            # [wave-55 GAP-1a] Real rows whose core column is empty on every
            # one are the 1219 ship, not a rescue.
            if _nr_missing_core_gate and _scraper_has_real_items(
                state, min_count=_rescue_min
            ):
                logger.warning(
                    "route_after_testing: no-report FINAL rescue vetoed — core "
                    "field '%s' is empty on every output row → fix ladder",
                    _nr_missing_core_gate,
                )
                _log_cascade(
                    state, "cascade-no-report-rescue-null-core",
                    f"no test_report (FINAL) but core field "
                    f"'{_nr_missing_core}' is null on every row → not "
                    "field_confirmation",
                )
            elif _scraper_has_real_items(state, min_count=_rescue_min):
                logger.info(
                    "route_after_testing: no test_report (final) but output has real "
                    "items → field_confirmation (rescue)"
                )
                return "field_confirmation"
            logger.error(
                "route_after_testing: FINAL attempt produced no test_report → cleanup"
            )
            return _terminal_after_retest_check(state, "cleanup")
        if retry_count < MAX_TEST_RETRIES:
            # [wave-94 D3] Stage-keyed override: the ONE baseline cycle
            # produced no verdict — the fallback IS the honest destination
            # (D10-gated, one-shot: a post-approval re-entry has
            # baseline_attempts >= 1 and takes today's path).
            if _reuse_baseline_stage(state) and not _reuse_baseline_spent(state):
                logger.warning(
                    "route_after_testing: reuse baseline cycle produced no "
                    "verdict → fallback (stage-keyed, one-shot)"
                )
                _log_cascade(
                    state, "reuse-fallback-no-report",
                    "reuse baseline: no verdict on its one cycle",
                )
                return "reuse_fallback"
            logger.warning(
                "route_after_testing: no test_report, retry %d/%d via scraper_analyzer",
                retry_count + 1,
                MAX_TEST_RETRIES + 1,
            )
            _log_cascade(state, "retry-no-report", f"no test_report (retry {retry_count + 1})")
            return "scraper_analyzer"
        # Retries exhausted with no test_report — check output files before giving up.
        _rescue_min = 1 if (state.get("input_mode") or "") in ("url_list", "list_page") else 3
        # [wave-55 GAP-1a] Same veto as the FINAL arm above — this is literally
        # a "retries exhausted" rescue, so a null core column must not walk out
        # of it.
        if _nr_missing_core_gate and _scraper_has_real_items(
            state, min_count=_rescue_min
        ):
            logger.warning(
                "route_after_testing: no-report exhausted rescue vetoed — core "
                "field '%s' is empty on every output row → fix ladder",
                _nr_missing_core_gate,
            )
            _log_cascade(
                state, "cascade-no-report-rescue-null-core",
                f"no test_report after {retry_count} retries but core field "
                f"'{_nr_missing_core}' is null on every row → not "
                "field_confirmation",
            )
        elif _scraper_has_real_items(state, min_count=_rescue_min):
            logger.info(
                "route_after_testing: no test_report after %d retries but output has "
                "real items → field_confirmation (rescue)",
                retry_count,
            )
            return "field_confirmation"
        logger.error(
            "route_after_testing: no test_report after %d retries → cleanup",
            retry_count,
        )
        return _terminal_after_retest_check(state, "cleanup")

    assessment = report.get("overall_assessment", "FAIL")
    try:
        confidence = float(report.get("confidence_score", 0.0))
    except (ValueError, TypeError):
        confidence = 0.0
    issues = report.get("issues", [])
    high_severity = any(i.get("severity") == "high" for i in issues)

    # [wave-55 M2] DEAD-STORE short-circuit. When the tester itself proved the
    # store is gone (prod 1205: DEAD_STORE_SUNSET after 3 independent access
    # paths) and the output holds nothing real, every arm below burns a fix
    # cycle against content that does not exist — that shape read
    # "PASS 0.8 / ready=true" on an empty output and spent 81 minutes in a
    # code-fix loop before an identical-draft guard killed it. Terminate
    # honestly instead. Routing functions cannot mutate state, so
    # "ready_for_execution=false" is expressed by routing: nothing below this
    # arm can reach execution. The ground-truth check keeps the veto honest —
    # an output that DOES hold real items outranks the dead-store claim (the
    # tester is wrong about the site, not the scraper).
    _dead_status = _dead_store_evidence(report)
    if _dead_status:
        _dead_min = (
            1 if (state.get("input_mode") or "").strip() in ("url_list", "list_page")
            else 3
        )
        if _scraper_has_real_items(state, min_count=_dead_min):
            logger.warning(
                "route_after_testing: tester reports a dead site (%s) but the "
                "output holds real items — ground truth outranks the dead-store "
                "claim", _dead_status,
            )
        else:
            _dead_dest = (
                "cleanup" if state.get("skip_approvals", False) else "human_approval"
            )
            logger.error(
                "route_after_testing: tester verdict is a DEAD site (%s) with no "
                "real items on disk — no fix cycle can create content that does "
                "not exist → %s (honest fail, ready_for_execution=false)",
                _dead_status, _dead_dest,
            )
            _log_cascade(
                state, "dead-store",
                f"tester site_status={_dead_status}, 0 real items → honest fail "
                f"({_dead_dest})",
            )
            # Deliberately NOT _terminal_after_grace_check: granting a writer
            # cycle for a never-attempted remediation on a dead domain is
            # exactly the burn this arm exists to stop.
            return _terminal_after_retest_check(state, _dead_dest)

    # [wave-24 W24-1] Un-proven verdict: the draft changed WHILE the tester
    # ran (leaked writer thread under a live test — prod 395: zombie
    # edit_file 2s into the tester's browser run), so the verdict describes a
    # draft that no longer exists. A PASS here would ship code the tester
    # never judged — spend ONE re-test on what is actually on disk. The
    # allowance counter is consumed by the tester node on re-entry, so a
    # repeating mutation cannot loop this arm. FAIL verdicts keep the normal
    # ladder: the writer fixes the draft currently on disk.
    if (
        assessment == "PASS"
        and state.get("draft_mutated_during_test")
        and int(state.get("mutated_verdict_retests") or 0) < 1
    ):
        # [wave-94 R17 M3] Stage-keyed into the fallback: the verdict
        # describes a draft that no longer exists, and on the reuse lane the
        # on-disk draft is the restored production scraper — a re-test would
        # judge a stale draft, and the fallback's full build subsumes the
        # re-test's purpose while burning no second 27-min window. The D10
        # counter keeps it one-shot. Non-reuse jobs: byte-identical.
        if _reuse_baseline_stage(state) and not _reuse_baseline_spent(state):
            logger.warning(
                "route_after_testing: [LISTING-REUSE] baseline PASS describes "
                "a mutated draft → reuse_fallback (one-shot, no second "
                "tester window)"
            )
            _log_cascade(
                state, "reuse-fallback-mutated-verdict",
                "draft changed during test on the baseline cycle",
            )
            return "reuse_fallback"
        logger.warning(
            "route_after_testing: PASS UNPROVEN — draft mutated while the "
            "tester ran → one re-test on the on-disk draft"
        )
        _log_cascade(state, "mutated-verdict-retest", "draft changed during test")
        return "code_tester"

    # A core field left at ~0% coverage is a field-mapping bug — force a retry
    # so the code-writer remaps it to a populated source.
    # [wave-71 W1i] EXCEPT when the analyzer documented the field as
    # unavailable: ``missing_core_gate`` is None for the 1637 class (every
    # dead column anchor-free + probe-floor evidence — always-on since
    # wave-72) and equals ``missing_core`` otherwise — every veto below
    # reads the gate; the redirect kwargs keep the raw value so terminal
    # logs stay truthful.
    missing_core = _core_field_zero_coverage(report, state)
    missing_core_gate = _effective_missing_core(state, missing_core)
    if missing_core_gate != missing_core:
        _log_cascade(
            state, "field-unavail-exempt",
            f"core '{missing_core}' documented unavailable in content_analysis "
            "→ no severity force, no rescue veto",
        )
    if missing_core_gate and not high_severity:
        high_severity = True
        logger.warning(
            "route_after_testing: core field '%s' at ~0%% coverage — treating as "
            "high severity to force a remap retry",
            missing_core,
        )

    # T2.8 severity half: user-REQUESTED non-core fields at ~0% coverage get a
    # medium targeted remap issue injected into the report (so the writer's
    # next cycle fixes the mapping instead of re-guessing) — they do NOT
    # escalate severity or force a route; the strict gate stays core-only.
    _missing_requested = _requested_field_zero_coverage(report, state)
    if _missing_requested:
        _injected = [
            {
                "severity": "medium",
                "field": f,
                "status": "MISSING",
                "problem": (
                    f"User-requested field '{f}' has ~0% coverage — the scraper "
                    "never populates it"
                ),
                "suggested_fix": (
                    f"Remap '{f}' to a populated source verified on the live page "
                    "(JSON-LD, embedded JSON, or a CSS selector that returns real "
                    "values); do NOT leave it empty and do NOT rewrite the scraper's "
                    "other working parts."
                ),
            }
            for f in _missing_requested
        ]
        _existing_issues = report.get("issues")
        if isinstance(_existing_issues, list):
            _existing_issues.extend(_injected)
        else:
            report["issues"] = _injected
        issues = report.get("issues", [])
        logger.warning(
            "route_after_testing: requested non-core field(s) %s at ~0%% coverage — "
            "injected medium remap issue(s) for code_writer",
            _missing_requested,
        )

    # Count-regression band (job-10 lesson: 3,616 → 68 undetected). Compare
    # the tester's extracted count against the best prior COMPLETED run on
    # this site — scope-matched (skipped when this run narrows: --limit/
    # --sample/scope=firstn) and banded (never a bare percentage), because
    # the tester's own --sample legitimately extracts 5 against a 3,616
    # baseline. Only a full-scope test run extracting a tiny fraction of the
    # prior catalog is a discovery-regression signal.
    _count_regression = None
    try:
        _slug_cr = (state.get("site_slug") or "").strip()
        _scope_cr = (state.get("scope") or "").strip().lower()
        # [C5/job-118] Scope-MATCH, not just scope-flag: a run bounded by an
        # explicit scope OR by its input mode (url_list/list_page extract from
        # the user's own bounded URL set — 20 sample URLs vs a prior 1000-item
        # full-catalogue run is a different scope, not a discovery regression)
        # must not be judged against a prior run's catalogue-sized count.
        _narrowed = (
            _scope_cr in ("firstn", "filter")
            or bool((state.get("scope_value") or "").strip())
            or (state.get("input_mode") or "").strip()
            in ("url_list", "list_page", "search_term")
        )
        if _slug_cr and not _narrowed:
            from scraper.models import ScrapeJob as _SJ

            _prior_n = (
                _SJ.objects.filter(
                    site_folder__contains=_slug_cr, status=_SJ.STATUS_COMPLETED,
                    product_count__gt=0,
                )
                .exclude(pk=state.get("job_id") or 0)
                .order_by("-product_count")
                .values_list("product_count", flat=True)
                .first()
            )
            if _prior_n and _prior_n >= 20:
                _tested_n = int(
                    (report.get("results") or {}).get("successful_extractions") or 0
                )
                # tester --sample caps at 5; only compare when the tester ran
                # beyond sample size (a real mini-run) AND it's far below prior
                if _tested_n > 5 and _tested_n < (_prior_n * 0.10):
                    _count_regression = (
                        f"discovery regression: extracted {_tested_n} vs prior "
                        f"completed run's {_prior_n} on this site (<10%) — "
                        "pagination or category enumeration is likely missing"
                    )
    except Exception:
        pass

    # Discovery-coverage signal: computed once, used to (a) downgrade a
    # field-PASS, (b) bypass the ground-truth override, and (c) exempt the cascade
    # from the anti-bot downgrade. None ⇒ no coverage problem (gate is a no-op).
    # [T1.6] state scopes the ambiguous navigate_error signal (scope-satisfied
    # runs with items become advisory); the zero-URL stops stay unconditional.
    _cov_reason = _discovery_coverage_failure(report, state)

    # T2.1 volume signal (sample-scope-guarded) + T2.2 deterministic output
    # blockers. The blocker shape is narrow by design: a WRONG_VALUE on a
    # value-shaped field WITH a non-empty suggested_fix (emitted only by the
    # deterministic checks — the LLM's unanchored WRONG_VALUEs stay advisory).
    # `src_url=listing` is BY DESIGN in two-phase scrapers and is never
    # flaggable, so src_url is deliberately NOT in the blocker field set.
    _volume_reason = _volume_gap(report, state)
    _det_blockers = [
        i for i in issues
        if str(i.get("issue_type") or "").upper() == "WRONG_VALUE"
        and (i.get("suggested_fix") or "").strip()
        and str(i.get("field") or "").lower()
        in ("url", "price", "previous_price", "original_price",
            "ratings", "rating", "average_rating")
    ]

    # [wave-48 T4] Seventh ground-truth veto: the known-yield-gap stamp (the
    # graph's tester path stamps report["known_yield_gap"] via
    # known_yield_gap_issue; read here from the report).
    _known_yield_gap = bool(
        isinstance(report, dict) and report.get("known_yield_gap")
    )

    # L2 CLI-contract signal (docs/cli-contract-plan.md): static re-check of the
    # DRAFT — a violation means execution would be seed-only. Belt-and-braces
    # alongside the tester-side force-FAIL (the load-bearing closure lives in
    # _invoke_code_tester; this re-derivation makes routing LLM-proof).
    _contract_bad = False
    try:
        _slug_cb = (state.get("site_slug") or "").strip()
        _im_cb = (state.get("input_mode") or "").strip()
        if _slug_cb and _im_cb in ("navigation", "list_page", "search_term"):
            import os as _os

            _root_cb = _os.environ.get("PROJECT_ROOT", "/app")
            _draft_cb = _os.path.join(
                _root_cb, "workspace", _slug_cb, "scraper_draft.py"
            )
            if _os.path.isfile(_draft_cb):
                from ..nodes.run_execution import cli_contract_violation

                _sa_cb = state.get("scraper_analysis")
                _st_cb = (
                    (_sa_cb.get("strategy") or "")
                    if isinstance(_sa_cb, dict)
                    else ""
                )
                _contract_bad = (
                    cli_contract_violation(_draft_cb, _im_cb, _st_cb) is not None
                )
                # [wave-34 F4] The ladder gate is the SAME deterministic
                # force-FAIL lane (wave-19 T1.1) — prod 623: the tester
                # failed the draft on ladder_preservation_violation, but this
                # derivation only knew cli_contract_violation, so the
                # ground-truth override rescued a job run_execution then
                # refused — zero fix cycles. Belt: the tester also stamps
                # report["deterministic_gate"] when it zeroes the report.
                # [wave-48 T4] The read is NARROWED (_gate_is_contract_bad):
                # legacy string stamps + violation_kind dicts stay
                # contract-bad; other annotations riding the key are
                # diagnostic only.
                if not _contract_bad:
                    _report_cb = state.get("test_report")
                    if isinstance(_report_cb, dict) and _gate_is_contract_bad(
                        _report_cb.get("deterministic_gate")
                    ):
                        _contract_bad = True
                if not _contract_bad:
                    from ..draft_safety import (
                        ladder_preservation_violation,
                        uc_probe_signal,
                    )

                    _contract_bad = (
                        ladder_preservation_violation(
                            _draft_cb,
                            _im_cb,
                            _st_cb,
                            # [wave-91] uc exemption rides the kwarg (the gate
                            # functions take no state).
                            probe_method=uc_probe_signal(state),
                        )
                        is not None
                    )
    except Exception as _exc_cb:
        logger.debug("route_after_testing: contract re-check errored: %s", _exc_cb)

    # [wave-94] THE REUSE GUARD — every early arm above (park, fast-fail,
    # wall-clock, FINAL sentinel, no-report override, exhausted rescue,
    # dead-store, mutated-verdict) has already returned; the whole cascade
    # below the PASS arm becomes UNREACHABLE for stage=="baseline" jobs →
    # zero writer cycles on the reused draft, and the exhausted-budget
    # terminals are bypassed by design (one baseline cycle → fallback). The
    # veto list is the SHARED helper (the arm's own conjunction, R19 #9/D3);
    # the guard's ONLY additions are phase-coverage + M7.
    if _reuse_baseline_stage(state) and not _reuse_baseline_spent(state):
        _veto = _certified_pass_veto(
            report, assessment, confidence, retry_count, high_severity,
            _contract_bad, _count_regression, _volume_reason, _det_blockers,
        )
        _m7_bad, _m7_why = _m7_source_regression(report, state)
        _phase_ok = _reuse_phase1_tested(report, state)
        if _veto or _m7_bad or not _phase_ok:
            _why = _veto or _m7_why or "phase1_discovery not tested"
            logger.warning(
                "route_after_testing: [LISTING-REUSE] baseline not a clean "
                "certified PASS (%s) → reuse_fallback", _why,
            )
            _log_cascade(state, "reuse-fallback", _why)
            return "reuse_fallback"

    # [wave-74 task-1/job-1823] Widen the PASS arm to a tester-CERTIFIED PASS:
    # ready_for_execution=true at conf >= MIN_CONFIDENCE_PARTIAL is executable
    # below the 0.85 bar — the tester already certified the run, and the
    # 1823 class died in the strategy ladder because ready_for_execution was
    # read NOWHERE on the PASS path. The widened leg is IN-BUDGET ONLY: at
    # retry exhaustion the wave-71 terminal certified-pass rescue keeps its
    # 0.85 floor (exhaustion demands a higher bar —
    # tests/test_wave71_terminal_pass_rescue.py:169; this arm sits BEFORE the
    # exhausted gate, so without the budget conjunct the widened leg would
    # pre-empt it). The >=0.85 disjunct above stays byte-identical.
    # [wave-94 R19 #9/D3] the conjunction is DERIVED from the shared
    # _certified_pass_veto helper — the arm and the reuse guard share ONE
    # veto list (a 0-row PASS can never be clean for the guard and dirty for
    # the arm); the widened-leg cascade log and internal exits stay here.
    if not _certified_pass_veto(
        report, assessment, confidence, retry_count, high_severity,
        _contract_bad, _count_regression, _volume_reason, _det_blockers,
    ):
        if confidence < MIN_CONFIDENCE_PASS:
            # widened leg only — wave-55 C3 invariant: every sibling arm logs a
            # durable cascade row (:3135-3136). The >=0.85 path stays byte-identical.
            # [wave-74 C1 text] this row fires BEFORE the phase-coverage gate and
            # the field-quality gate — either may still divert the route — so it
            # must not promise execution.
            _log_cascade(state, "certified-pass-below-bar",
                         f"PASS conf={confidence:.2f} < {MIN_CONFIDENCE_PASS} "
                         "but ready_for_execution=true — routing on the "
                         "certified PASS; phase-coverage/field-quality gates "
                         "may still divert it")
        # Phase-coverage gate (deterministic backstop): for two-phase
        # navigation scrapers, a PASS is only valid if Phase 1 discovery was
        # actually exercised. code_tester historically ran `--input
        # input_urls.json` (bypassing discovery) — so pagination,
        # form-submit discovery, and dimension iteration all shipped
        # unvalidated (the locumtenens 25-vs-1000 bug hid here for this
        # reason). The tester reports phases_tested; if Phase 1 wasn't run,
        # downgrade PASS → re-test via scraper_analyzer (which re-runs with
        # discovery). Generic for any two-phase navigation/list_page/search_term job.
        _input_mode = (state.get("input_mode") or "").strip()
        if _input_mode in ("navigation", "list_page", "search_term"):
            _phases = report.get("phases_tested") if isinstance(report, dict) else None
            _phase1 = (
                _phases.get("phase1_discovery")
                if isinstance(_phases, dict)
                else None
            )
            if not _phase1:
                logger.warning(
                    "route_after_testing: PASS rejected — Phase 1 discovery was NOT "
                    "tested (tester used --input, bypassing discovery). Routing to "
                    "scraper_analyzer for a discovery-validating re-test."
                )
                _log_cascade(state, "phase1-untested", "PASS rejected: discovery not tested")
                # [wave-94 belt] stage-keyed: unreachable while the guard is
                # live — pins the semantics if routing ever reaches it.
                return (
                    "reuse_fallback" if _reuse_baseline_stage(state)
                    else "scraper_analyzer"
                )
        if _cov_reason:
            # [wave-94 belt] stage-keyed interception: unreachable while the
            # guard is live — a coverage-downgraded field-PASS is not a clean
            # baseline PASS.
            if _reuse_baseline_stage(state):
                logger.warning(
                    "route_after_testing: [LISTING-REUSE] baseline field-PASS "
                    "downgraded (%s) → reuse_fallback", _cov_reason,
                )
                _log_cascade(state, "reuse-fallback-coverage", _cov_reason)
                return "reuse_fallback"
            # Field quality is fine BUT discovery coverage is insufficient (scraper
            # gave up, or iterated too few dimensions). A field-PASS here would
            # rubber-stamp the locumtenens failure (38 good jobs, 3733 missed).
            # Fall through to the cascade so classify_test_failure routes to a
            # strategy switch (overall_assessment stays "PASS" — graph.py's
            # strategies_tried recording keys off _cov_bad too).
            logger.warning(
                "route_after_testing: field-PASS DOWNGRADED — discovery coverage "
                "insufficient (%s). Falling through to strategy cascade.",
                _cov_reason,
            )
        else:
            logger.info("route_after_testing: PASS (confidence=%.2f)", confidence)
            return "field_confirmation"

    # GROUND-TRUTH OVERRIDE (content-type-aware): if the scraper actually
    # extracted enough real items (title + a core field of the content type —
    # price for products, company/location for jobs), it WORKS — regardless of
    # code_tester's subjective high_severity flags. The output is the truth.
    # BUT: ≥3 real items does NOT mean full coverage (locumtenens had 38 real
    # jobs, 3733 missed) — so a coverage failure overrides ground-truth too.
    # F15: a core field at ~0% coverage ALSO overrides ground-truth (job 337:
    # 36 rows with only `brand` populated, price/availability empty, FAIL/0.35
    # report, shipped COMPLETED).
    # job-71 popsockets: the item-count bar matches _scraper_produced_valid_output
    # (1 for url_list/list_page, 3 for discovery-driven modes) — the old
    # hardcoded 3 meant a url_list job whose every URL extracted (1 rich item)
    # could never clear the override its own pre-check used.
    # [T1.7(b)/wave-13] DETERMINISTIC EMPTY-CORE pre-arm: the deterministic
    # scanner (deterministic_output_issues, merged into report.issues by the
    # tester node) PROVES a core field empty on >80% of output rows — hard
    # evidence the run must not ship via ground-truth override (job-118:
    # price requested, empty on every extracted row). This wraps the override
    # as a pre-arm so the six-veto guard text below stays byte-identical
    # (f15 pin) while the mapping/remap + fix arms stay reachable.
    _det_empty_core_fields: set[str] = set()
    try:
        from src.content_types import get_content_type as _gct_dec

        _pt_dec = (state.get("page_type") or "product").lower()
        _ct_dec = _gct_dec(_pt_dec)
        if _ct_dec and getattr(_ct_dec, "core_fields", None):
            _det_empty_core_fields = {str(f).lower() for f in _ct_dec.core_fields}
    except Exception:
        _det_empty_core_fields = set()
    _cfg_dec = state.get("content_type_config") or {}
    if isinstance(_cfg_dec, dict) and _cfg_dec.get("core_field_names"):
        _det_empty_core_fields = {str(f).lower() for f in _cfg_dec["core_field_names"]}
    _det_empty_core = [
        i for i in issues
        if str(i.get("issue_type") or "").upper() == "MISSING"
        and str(i.get("description") or "").startswith("Deterministic check:")
        and str(i.get("field") or "").lower() in _det_empty_core_fields
    ]
    # [wave-55 C3] CONFIDENT-FAIL VETO: when the tester said FAIL and said so
    # explicitly (ready_for_execution=false) while fix budget remains, ground
    # truth does not overrule it — the audit's 88-job class is exactly this
    # shape executed anyway (1200: FAIL / 0.8 / ready=false → 5 category rows
    # COMPLETED). Retries exhausted (or a FINAL sentinel attempt) keeps the
    # documented escape hatch: the override below may still stand, but it is
    # on the record now. Routing functions cannot mutate state, so the veto
    # is expressed as NOT taking the override: control falls through to the
    # ladder, whose retry arms route into the fix loop.
    _confident_tester_fail = (
        str(assessment).strip().upper() == "FAIL"
        and (report or {}).get("ready_for_execution") is False
        and not is_final_attempt
        and int(retry_count or 0) < MAX_TEST_RETRIES
    )
    if not _det_empty_core:
        _override_min = 1 if (state.get("input_mode") or "").strip() in ("url_list", "list_page") else 3
        # [wave-74 task-2/job-1832] EVIDENCE conjunct: `_scraper_has_real_items`
        # cannot tell seed-extracted rows from discovery-found rows, so for
        # every non-url_list mode the override additionally demands a real
        # phase-1 walk with post-filter yield (1832: one seed row overrode a
        # NEEDS_FIXES verdict; execution's discovery then found 0).
        if (
            not _cov_reason
            and not missing_core_gate
            and not _contract_bad
            and not _count_regression
            and not _volume_reason
            and not _det_blockers
            and _scraper_has_real_items(state, min_count=_override_min)
            and ((state.get("input_mode") or "").strip() == "url_list" or _discovery_evidence_ok(report))
        ):
            if _confident_tester_fail:
                logger.warning(
                    "route_after_testing: ground-truth override VETOED — tester "
                    "verdict is FAIL with ready_for_execution=false and %d/%d "
                    "retries left → fix ladder",
                    retry_count, MAX_TEST_RETRIES,
                )
                _log_cascade(
                    state, "confident-fail-veto",
                    f"tester FAIL + ready_for_execution=false at retry "
                    f"{retry_count}/{MAX_TEST_RETRIES} blocks the ground-truth "
                    "override",
                )
            elif (state.get("triage_lane") or "") == "3_patch":
                # [wave-81 D5, Guardian-ratified; live-caught on job 744] In a
                # lane-3 patch run the tester verdict IS the user's fix
                # instruction (it sees the requirements via the D4 injection).
                # The ≥1-real-items override exists to stop hollow verdicts
                # from destroying WORKING scrapers — it must not skip the very
                # fix cycle the user asked for. Byte-compat: untriaged runs
                # take the override exactly as before.
                logger.warning(
                    "route_after_testing: ground-truth override VETOED — lane-3 "
                    "patch run: the tester verdict carries the user's fix "
                    "instruction → fix ladder"
                )
                _log_cascade(
                    state, "lane3-verdict-veto",
                    "lane 3 patch run: tester verdict stands "
                    f"({assessment}, ready={(report or {}).get('ready_for_execution')})",
                )
            else:
                # [wave-55 C3] this arm used to logger.info only, so the
                # 88-job class left no trace — every sibling arm logs.
                logger.info(
                    "route_after_testing: GROUND-TRUTH PASS — scraper produced ≥%d real "
                    "items (overriding code_tester's high_severity flags)",
                    _override_min,
                )
                _log_cascade(
                    state, "ground-truth-override",
                    f"≥{_override_min} real items override the tester verdict "
                    f"({assessment}, ready="
                    f"{(report or {}).get('ready_for_execution')})",
                )
                return "field_confirmation"

    # [wave-24 W24-3] Access-wall ×2 early terminal: throttling / tier-blocks
    # / render-walls are INFRA failures — no writer cycle can fix them (393:
    # three ~1800s writer turns against our own browser-service 429 and a
    # Radware challenge; ~3h of honest-but-avoidable burn per job). After two
    # counted wall cycles, stop AHEAD of every code_writer bounce below —
    # including the retest-budget-exhausted conversion that turns walls into
    # writer cycles. The tester node counts the cycles (routing functions
    # cannot mutate state); its one-reset escape on a concrete scraper-target
    # diagnosis is what keeps a real late fix (395's Algolia re-tier) from
    # being walled off. Sibling guards wrap the terminal like the exhausted
    # arms; the ground-truth rescue still wins. [wave-34 F4] a deterministic
    # contract violation routes FIRST (bounded contract bounce below) — the
    # 324/623 ladder class tests green by definition, so letting it ride the
    # wall terminal or the rescue would skip the one known fix.
    if (
        int(state.get("access_wall_cycles") or 0) >= 2
        and not _contract_bad
    ):
        _rescue_min_aw = (
            1 if (state.get("input_mode") or "") in ("url_list", "list_page") else 3
        )
        # [wave-74 task-2/job-1832] same evidence conjunct as the override arm:
        # a wall does not make seed-only rows a discovery yield.
        if (
            not _contract_bad
            and not missing_core_gate
            and _scraper_has_real_items(state, min_count=_rescue_min_aw)
            and ((state.get("input_mode") or "").strip() == "url_list" or _discovery_evidence_ok(report))
        ):
            logger.info(
                "route_after_testing: access-wall ×2 but output has real items "
                "→ field_confirmation (ground truth beats the wall)"
            )
            return "field_confirmation"
        if not _contract_bad and missing_core_gate and _scraper_has_real_items(
            state, min_count=_rescue_min_aw
        ):
            logger.warning(
                "route_after_testing: access-wall rescue vetoed — core field "
                "'%s' is empty on every output row → fix ladder",
                missing_core,
            )
            _log_cascade(
                state, "cascade-access-wall-null-core",
                f"access-wall ×2 with real items but core field "
                f"'{missing_core}' is null on every row → not "
                "field_confirmation",
            )
        if bool(state.get("access_wall_all_throttled")):
            # Every counted stop was OUR browser-service 429 — park the job
            # (non-terminal, beat-resumed) instead of an honest-FAIL cleanup.
            _aw_dest = "park_browser_unavailable"
        elif state.get("skip_approvals", False):
            _aw_dest = "cleanup"
        else:
            _aw_dest = "human_approval"
        logger.error(
            "route_after_testing: %d access-wall discovery cycles — writer "
            "cycles cannot fix infra walls → %s",
            int(state.get("access_wall_cycles") or 0), _aw_dest,
        )
        _log_cascade(state, "access-wall", "×2 access-wall discovery cycles")
        return _terminal_after_retest_check(
            state, _terminal_after_grace_check(state, _aw_dest)
        )

    # T2.1 volume-gap bounce (bounded, contract-bounce shape): a big
    # discovered-vs-extracted gap on a beyond-sample run is a precisely-known
    # fix (pagination), not a strategy question.
    if _volume_reason:
        _retry_vg = int(state.get("test_retry_count", 0) or 0)
        if _retry_vg >= MAX_TEST_RETRIES or is_final_attempt:
            logger.error(
                "route_after_testing: %s — retries exhausted, proceeding", _volume_reason
            )
        else:
            logger.warning(
                "route_after_testing: %s — bouncing to code_writer", _volume_reason
            )
            # [A5] go straight to code_writer: scraper_analyzer re-picks the
            # SAME strategy (nothing about it failed) and the writer regenerates
            # from scratch; a pagination gap is a targeted edit.
            _log_cascade(state, "volume-gap", _volume_reason)
            return "code_writer"

    # T2.2 deterministic-defect bounce (same shape): the WRONG_VALUE issues
    # carry a mechanical suggested_fix, so a targeted fix beats shipping.
    if _det_blockers:
        _retry_db = int(state.get("test_retry_count", 0) or 0)
        if _retry_db >= MAX_TEST_RETRIES or is_final_attempt:
            logger.error(
                "route_after_testing: %d deterministic output defects — retries "
                "exhausted, proceeding",
                len(_det_blockers),
            )
        else:
            logger.warning(
                "route_after_testing: %d deterministic output defects (e.g. %s) "
                "— bouncing to code_writer",
                len(_det_blockers),
                _det_blockers[0].get("description", "")[:120],
            )
            # [A5] direct to code_writer — the WRONG_VALUE carries a mechanical
            # suggested_fix; a strategy re-pick regenerates instead of editing.
            _log_cascade(state, "deterministic-defect", _det_blockers[0].get("description", "")[:120])
            return "code_writer"

    # Count-regression bounce (bounded, same shape as the contract bounce):
    # a big discovery drop vs the site's prior run is a precisely-known fix
    # (pagination/categories), not a strategy question.
    if _count_regression:
        _retry_cr = int(state.get("test_retry_count", 0) or 0)
        if _retry_cr >= MAX_TEST_RETRIES or is_final_attempt:
            logger.error(
                "route_after_testing: %s — retries exhausted, proceeding", _count_regression
            )
        else:
            logger.warning("route_after_testing: %s — bouncing to code_writer", _count_regression)
            # [A5] direct to code_writer — missing pagination/categories is a
            # targeted edit to the working draft, not a strategy question.
            _log_cascade(state, "count-regression", _count_regression)
            return "code_writer"

    # L2 CLI-contract bounce (before the strategy cascade — a contract violation
    # is a precisely-known fix, not a strategy question; classify_test_failure
    # would guess). Bounded: the test_retry_count bump in _invoke_code_writer
    # fires on every re-entry with a truthy test_report, so this loops at most
    # MAX_TEST_RETRIES times before the exhausted arms below take over.
    if _contract_bad:
        _retry_now = int(state.get("test_retry_count", 0) or 0)
        if _retry_now >= MAX_TEST_RETRIES or is_final_attempt:
            if state.get("skip_approvals", False):
                logger.error(
                    "route_after_testing: CLI contract violation + retries "
                    "exhausted + skip_approvals → cleanup (honest failure)"
                )
                # [W26-8] terminal exits leave a [CASCADE] trace (prod 410:
                # the silent cleanup arm cost a forensic session)
                _log_cascade(
                    state, "contract-exhausted",
                    "CLI contract violation + retries exhausted + "
                    "skip_approvals → cleanup",
                )
                return _exhausted_cleanup_redirect(
                    state, _terminal_after_retest_check(state, "cleanup"),
                    cov_reason=_cov_reason, missing_core=missing_core,
                    contract_bad=_contract_bad,
                    count_regression=_count_regression,
                    volume_reason=_volume_reason,
                    det_blockers=_det_blockers,
                    known_yield_gap=_known_yield_gap,
                )
            logger.error(
                "route_after_testing: CLI contract violation + retries "
                "exhausted → human_approval"
            )
            _log_cascade(
                state, "contract-exhausted",
                "CLI contract violation + retries exhausted → human_approval",
            )
            return _terminal_after_retest_check(state, "human_approval")
        logger.info(
            "route_after_testing: CLI contract violation → code_writer "
            "(targeted fix, retry %d/%d)",
            _retry_now + 1, MAX_TEST_RETRIES,
        )
        _log_cascade(state, "contract-violation", "CLI contract violation")
        return "code_writer"

    if is_final_attempt:
        # Job 309 (pillowtalk e2e): under skip_approvals the human_approval
        # auto-approve EXECUTED the draft the tester had just marked
        # "Ready for execution: false" → 0-item output → finalize blessed it
        # COMPLETED. Same honest-failure treatment as the contract arm above
        # and the cascade arm below: with no human to break the loop, a final
        # FAIL goes to cleanup — UNLESS real items exist (ground truth beats
        # the tester's verdict, same rescue as the exhausted-cascade arm).
        if state.get("skip_approvals", False):
            _rescue_min = 1 if (state.get("input_mode") or "") in ("url_list", "list_page") else 3
            # [wave-55 GAP-1a round-7] Class closure: the same single-guard
            # hole the intake rescue arm had, on the last rescue arm in the
            # ladder.
            # [wave-74 task-2/job-1832] same evidence conjunct: seed-only rows
            # do not rescue a FINAL attempt either.
            if (
                _scraper_has_real_items(state, min_count=_rescue_min)
                and not missing_core_gate
                and ((state.get("input_mode") or "").strip() == "url_list" or _discovery_evidence_ok(report))
            ):
                logger.info(
                    "route_after_testing: FINAL attempt FAILED but output has real "
                    "items → field_confirmation (rescue, skip_approvals → run_execution)"
                )
                _log_cascade(
                    state, "final-attempt-rescue",
                    f"FINAL attempt FAILED but real items (min_count={_rescue_min}) "
                    "→ field_confirmation",
                )
                return "field_confirmation"
            # [wave-74 task-2 review] the fall-through row must not claim "no
            # real items" — the 1832 shape HAS a real seed row; the rescue was
            # suppressed for lack of phase-1 discovery evidence. No "→
            # cleanup" claim either: the terminal-cleanup invariant below may
            # still convert the destination (its own row amends the record).
            if _scraper_has_real_items(state, min_count=_rescue_min) and (
                (state.get("input_mode") or "").strip() != "url_list"
                and not _discovery_evidence_ok(report)
            ):
                _fa_log = (
                    "real items but no phase-1 discovery evidence — "
                    "override suppressed"
                )
                _fa_why = _fa_log
            elif _scraper_has_real_items(
                state, min_count=_rescue_min
            ) and missing_core_gate:
                # [wave-74 C1 text] the real-items + null-core suppression
                # shape: the seed row IS on the table; the rescue died on the
                # empty core column — say so instead of the false "no real
                # items".
                _fa_log = (
                    f"real items but core field '{missing_core}' is null on "
                    "every row — rescue vetoed"
                )
                _fa_why = _fa_log
            else:
                _fa_log = "no real items → cleanup"
                _fa_why = f"no real items (min_count={_rescue_min}) → cleanup"
            logger.error(
                "route_after_testing: FINAL attempt FAILED (assessment=%s, "
                "confidence=%.2f) + skip_approvals, %s (honest failure, not "
                "auto-approved execution)",
                assessment,
                confidence,
                _fa_log,
            )
            _log_cascade(
                state, "final-attempt-cleanup",
                f"FINAL attempt FAILED (assessment={assessment}, "
                f"confidence={confidence:.2f}) + skip_approvals, {_fa_why}",
            )
            return _exhausted_cleanup_redirect(
                state, _terminal_after_retest_check(state, "cleanup"),
                cov_reason=_cov_reason, missing_core=missing_core,
                contract_bad=_contract_bad,
                count_regression=_count_regression,
                volume_reason=_volume_reason,
                det_blockers=_det_blockers,
                known_yield_gap=_known_yield_gap,
            )
        logger.error(
            "route_after_testing: FINAL attempt FAILED (assessment=%s, confidence=%.2f) "
            "→ human_approval",
            assessment,
            confidence,
        )
        _log_cascade(
            state, "final-attempt",
            f"FINAL attempt FAILED (assessment={assessment}, "
            f"confidence={confidence:.2f}) → human_approval",
        )
        return _terminal_after_retest_check(state, "human_approval")

    # ── Strategy cascade ────────────────────────────────────────────────
    # Classify WHY the test failed: access/strategy-class (switch strategy) vs
    # code bug (fix) vs mapping (remap). Deterministic guards override code_tester
    # so an unambiguous signal (timeout / 0-item http run / traceback) always
    # routes correctly even if the LLM mis-diagnoses. The failed strategy is
    # recorded into state.strategies_tried by _decide_strategy (the router
    # can't update state), so scraper_analyzer picks a DIFFERENT strategy.
    _strategy = (state.get("scraper_analysis") or {}).get("strategy", "")
    # [wave-93 B5-belt] The tester LLM may have dropped the sentinel run_scraper
    # appended — read the persisted workspace output BEFORE classifying so the
    # ban verdict survives regardless of what the tester wrote. The returned
    # banned_abort dict feeds the [F7] pass-with-flag stamp below.
    _ba_preread = _inject_ban_abort_token(report, state)
    _action, _reason = classify_test_failure(report, _strategy, state)
    # [wave-93.4 P1 §2a] Complaint-class WALL LANE: a report whose every
    # issue is wall/infra/harness (nothing the writer can fix), zero items
    # this run, no ban-abort, never re-tests the writer ladder. Bounded
    # same-draft re-tests first (walls DO clear — the retest counter is the
    # existing test_retest_count, same 2-cap and same changed-draft reset as
    # the 429 arm, budget untouched, NO sleep), then the access-wall
    # terminal trio. Override set is ONLY the writer-consuming verdicts
    # ("scraper"/"refine") — classify's own retest/absent/park/pass arms
    # keep their verdicts, and a "strategy" verdict is NEVER intercepted
    # (the deployed wave-93 site-history uc flip rides classify strategy →
    # scraper_analyzer; intercepting it would starve yeti-class COMPLETED
    # conversions). The disk-evidence precondition protects the
    # exhausted-gate intake rescue: a mixed cycle that banked real output
    # rows then hit a wall report keeps today's rescue (ADV-1 B2 / RS D2).
    _lane = _complaint_verdict(report)          # None when unstamped / off
    if (
        _lane is not None
        and assessment != "PASS"                       # PASS routing untouched
        and not _ba_preread                            # ban-abort beats everything
        and not _carries_ban_abort(report, _reason)    # named helper: reads script_checks too
        and BAN_ABORT_SENTINEL not in str(report.get("crash_error") or "")  # belt
        and not _lane.get("has_fixable_issues")
        and bool(_lane.get("classes_present"))
        and set(_lane.get("classes_present") or []) <= {"wall", "infra", "harness"}
        and _extracted_item_count(report) == 0
        and _action in ("scraper", "refine")
        and not _scraper_has_real_items(state, min_count=1)
    ):
        _wl_retests = int(state.get("test_retest_count", 0) or 0)
        if _wl_retests < 2:
            logger.warning(
                "route_after_testing: %s complaint (classes=%s, checkpoint=%s) "
                "is not writer-fixable — re-testing the SAME draft (retest "
                "%d/2, budget untouched)",
                _lane.get("primary_class"), _lane.get("classes_present"),
                _lane.get("checkpoint_urls"), _wl_retests + 1,
            )
            _log_cascade(
                state, "wall-retest",
                f"unfixable {_lane['primary_class']} complaint → same-draft "
                f"re-test {_wl_retests + 1}/2",
            )
            return "code_tester"                # NO sleep (latency: walls clear or they don't)
        if (
            set(_lane.get("classes_present") or []) == {"infra"}
            or bool(state.get("access_wall_all_throttled"))
        ):
            _wl_dest = "park_browser_unavailable"   # our-side outage → beat-resume
        elif state.get("skip_approvals", False):
            _wl_dest = "cleanup"
        else:
            _wl_dest = "human_approval"
        logger.error(
            "route_after_testing: unfixable %s complaint, retests exhausted → %s",
            _lane.get("primary_class"), _wl_dest,
        )
        _log_cascade(
            state, "wall-terminal",
            f"unfixable {_lane['primary_class']} complaint, retests exhausted "
            f"→ {_wl_dest}",
        )
        # wave-26 belt (RS D2), canonical shape: forced-retest wrap first, the
        # terminal-cleanup invariant OUTERMOST. The redirect is LIVE but
        # structurally unreachable today while the disk-evidence precondition
        # (not _scraper_has_real_items) stands on the same state — kept as
        # defense against future precondition drift. No veto kwargs: at the
        # existing call sites cov_reason carries the coverage failure, not a
        # class name — passing one would hard-disable the redirect's vetoes.
        _wl_dest = _terminal_after_retest_check(state, _wl_dest)
        _wl_dest = _exhausted_cleanup_redirect(state, _wl_dest)
        return _wl_dest
    # Anti-bot guard: for anti-bot sites, playwright+cloak is the ONLY viable
    # strategy (http/api are blocked too), so switching away is futile — a 0-item
    # Playwright failure there is a code/cloak bug to FIX, not a strategy to switch.
    # Detect anti_bot from the probe result (same sources as run_execution._needs_cloak).
    _probe = state.get("probe_result") or {}
    _ab = _probe.get("anti_bot") if isinstance(_probe, dict) else None
    _conn = _probe.get("connectivity") if isinstance(_probe, dict) else None
    _meth = (
        (_probe.get("method") if isinstance(_probe, dict) else "")
        or (_conn.get("method_that_worked") if isinstance(_conn, dict) else "")
        or ""
    )
    _anti_bot = bool(
        state.get("anti_bot_detected")
        or (isinstance(_ab, dict) and _ab.get("detected"))
        or str(_meth).startswith(STEALTH_METHOD_PREFIXES)
    )
    if _action == "strategy" and _anti_bot and _strategy in ("playwright", "stealth_browser", "seleniumbase_uc", "http_navigation", "") and not _cov_reason and not _carries_ban_abort(report, _reason):
        # Coverage failures are exempt from the anti-bot downgrade: a coverage gap
        # (gave-up / partial iteration) is a discovery-mechanics problem, not a
        # cloak problem — downgrading to "scraper" would swallow the switch and
        # silently rubber-stamp the under-coverage. (Only non-coverage strategy
        # failures on anti-bot sites get downgraded, as before.)
        # [wave-93 C11] Ban-abort verdicts are exempt too: a measured mid-crawl
        # block on the CURRENT transport is exactly the evidence a strategy
        # ladder needs — a flipped (anti-bot) yeti-class job must not eat the
        # verdict as a code-fix.
        # [W26-8/prod-420] the downgrade must not rewrite the reason to blame
        # the bot wall when the tester's own remediation.target says the draft
        # is at fault — 420/419's cascade rows said "anti-bot site" for what
        # the tester diagnosed as a scraper routing bug, inviting a cloak/
        # proxy detour that could destroy a working draft.
        _rem_down = report.get("remediation") if isinstance(report, dict) else None
        _rem_target_down = (
            str(_rem_down.get("target") or "") if isinstance(_rem_down, dict) else ""
        )
        _action = "scraper"
        if _rem_target_down == "scraper":
            _reason = f"tester remediation target=scraper ({_reason})"
        else:
            _reason = f"anti-bot site: strategy switch downgraded to scraper fix ({_reason})"
    # code_tester's LLM diagnosis can refine an ambiguous "refine" into mapping.
    remediation = report.get("remediation") if isinstance(report, dict) else None
    if _action == "refine" and isinstance(remediation, dict):
        if remediation.get("target") == "mapping" and remediation.get("fields"):
            _action, _reason = "mapping", f"field gap: {remediation.get('fields')}"
        elif remediation.get("target") == "strategy":
            _action, _reason = "strategy", "code_tester: strategy"

    # [wave-93 F6] PASS-with-flag: the classifier said "pass" (ban-abort
    # sentinel + REAL rows banked). Mirror the clean-PASS route exactly —
    # field_confirmation (which under skip_approvals advances to execution) —
    # and stamp the [F7] structured flag on the job row so the partial
    # harvest is visible regardless of how execution later lands. No strategy
    # switch, no code fix, no budget burn.
    if _action == "pass":
        logger.warning(
            "route_after_testing: banned_abort PASS-with-flag — %s → "
            "field_confirmation (no strategy switch)",
            _reason,
        )
        _log_cascade(state, "banned-abort-partial-pass", _reason)
        _stamp_banned_abort_partial(state, report, _ba_preread, _reason)
        return "field_confirmation"

    # [T1.4] ABSENT-DRAFT arm — ABOVE the retry-exhausted gate (absent cycles
    # deliberately never touch test_retry_count, so the exhausted gate can't
    # bound them; this arm's own counter does). The fix for a missing draft is
    # regenerating the draft (code_writer), never a strategy swap and never a
    # scraper_analyzer re-entry (which would bump the fix budget for a
    # filesystem-shaped failure). Counter lives in _invoke_code_tester
    # (reset-on-parse, increment-on-missing); routing functions can't mutate.
    if _action == "absent":
        _absent_n = int(state.get("draft_absent_count") or 0)
        if _absent_n < 3:
            import time as _time_absent

            _absent_backoff = min(10.0 * (_absent_n + 1), 30.0)
            logger.warning(
                "route_after_testing: %s — regenerating draft via code_writer "
                "after %.0fs backoff (absent %d/3, retry budget untouched)",
                _reason, _absent_backoff, _absent_n + 1,
            )
            _time_absent.sleep(_absent_backoff)
            _log_cascade(state, "absent-draft", _reason)
            return "code_writer"
        if state.get("skip_approvals", False):
            logger.error(
                "route_after_testing: draft absent %d cycles in a row + "
                "skip_approvals → cleanup (honest failure: nothing to test)",
                _absent_n,
            )
            return _terminal_after_retest_check(state, "cleanup")
        logger.error(
            "route_after_testing: draft absent %d cycles in a row → "
            "human_approval (writer cannot deliver a draft)",
            _absent_n,
        )
        return _terminal_after_retest_check(state, "human_approval")

    # [wave-16 B3] PARK-UNHEALTHY arm — ABOVE the retry-exhausted gate (an
    # infra verdict must not consume the fix budget, and a downed gateway can
    # coincide with the final attempt). The classifier said the run ended
    # because browser_service itself was down; whether to re-test now or park
    # the job is a LIVE health question, so ask the gateway: healthy again →
    # re-test the SAME draft (no strategy switch, no retry-budget burn); still
    # down → park (non-terminal, beat-resumed on recovery). Deliberately not
    # counted against the retest budget — that budget exists for site-side
    # transients, and a flapping gateway could otherwise exhaust it into a
    # misread code-fix.
    if _action == "park_unhealthy":
        from ..tools.browser_http import browser_service_healthy

        if browser_service_healthy():
            logger.warning(
                "route_after_testing: %s — browser_service healthy again, "
                "re-testing the same draft (no strategy switch)",
                _reason,
            )
            _log_cascade(state, "retest-infra", _reason)
            return "code_tester"
        logger.warning(
            "route_after_testing: %s — browser_service still down, parking "
            "job for auto-resume",
            _reason,
        )
        _log_cascade(state, "park-browser-service", _reason)
        return "park_browser_unavailable"

    # [wave-71 W1iv] TERMINAL CERTIFIED-PASS RESCUE: when the budget is gone,
    # a PASS the tester itself certified (ready_for_execution=true, confidence
    # >= the PASS-arm bar) must not die in the cleanup arm — the in-budget
    # PASS arm (:2543) would have shipped this verdict; only the budget is
    # different. The rescue reads the verdict, not the disk: 712's cycle-4
    # yield (4 priced rows) lived in tester prose, invisible to the
    # disk-reading rescues. Hard vetoes are exactly the mechanical lies a
    # certified PASS cannot carry; everything else already had its fix
    # attempts. (Exhaustion is the only way this point is reached: the
    # access-wall, contract, FINAL, absent-draft and park arms all return
    # earlier — so no is_final_attempt clause.)
    if (
        _terminal_pass_rescue_enabled()
        and retry_count >= MAX_TEST_RETRIES
        and assessment == "PASS"
        and (report or {}).get("ready_for_execution") is True
        and confidence >= MIN_CONFIDENCE_PASS
        and not _contract_bad
        and not missing_core_gate
        and not _det_blockers
    ):
        _resc = (
            "field_confirmation"
            if state.get("skip_approvals", False)
            else "human_approval"
        )
        logger.warning(
            "route_after_testing: exhausted budget but tester CERTIFIED "
            "PASS (%.2f, ready=true) → %s (terminal rescue)", confidence, _resc,
        )
        _log_cascade(
            state, "terminal-pass-rescue",
            f"exhausted + certified PASS {confidence:.2f}/ready=true → "
            f"{_resc} (not cleanup)",
        )
        return _terminal_after_retest_check(
            state, _terminal_after_grace_check(state, _resc)
        )

    # Cap on the strategy/scraper cascade: the early-return branches below
    # previously bypassed MAX_TEST_RETRIES (only the LLM fallback enforced it).
    if retry_count >= MAX_TEST_RETRIES:
        # [wave-74 task-2/job-1832] same evidence conjunct: a partial valid
        # output built from seed rows is not a discovery yield either.
        if (
            confidence >= MIN_CONFIDENCE_PARTIAL
            and _scraper_produced_valid_output(state)
            and ((state.get("input_mode") or "").strip() == "url_list" or _discovery_evidence_ok(report))
        ):
            if missing_core_gate:
                # [wave-55 GAP-1] The null column the arms below veto on
                # (_exhausted_cleanup_redirect) is a veto here too: a "partial
                # valid output" whose core column is empty on every row is the
                # 1219 ship (audit fix #13 clause 2) — it would land COMPLETED
                # with no remap cycle and no record of why.
                logger.warning(
                    "route_after_testing: exhausted partial arm vetoed — core "
                    "field '%s' is empty on every output row → fix ladder",
                    missing_core,
                )
                _log_cascade(
                    state, "cascade-exhausted-partial-null-core",
                    f"partial valid output but core field '{missing_core}' is "
                    "null on every row → not field_confirmation",
                )
            else:
                logger.warning(
                    "route_after_testing: retries exhausted in cascade (count=%d, "
                    "action=%s) → field_confirmation (partial valid output)",
                    retry_count, _action,
                )
                _log_cascade(
                    state, "cascade-exhausted-partial",
                    f"retries exhausted ({_action}) but partial valid output → "
                    "field_confirmation",
                )
                return "field_confirmation"
        # For skip_approvals jobs (intake), human_approval auto-approves and
        # loops back to scraper_analyzer — creating an infinite retry cycle.
        # BUT: if the output files contain real items, route to field_confirmation
        # (which under skip_approvals goes straight to run_execution — NOT a loop).
        if state.get("skip_approvals", False):
            _rescue_min = 1 if (state.get("input_mode") or "") in ("url_list", "list_page") else 3
            # [wave-55 GAP-1a] The rescue arm guards on item count alone, and
            # field_confirmation auto-approves to run_execution under
            # skip_approvals — so the same null column the partial arm above
            # just vetoed came back through this door and shipped to COMPLETED
            # (the intake/1227 blast radius).
            _rescue_items = _scraper_has_real_items(state, min_count=_rescue_min)
            if missing_core_gate and _rescue_items:
                logger.warning(
                    "route_after_testing: exhausted intake rescue vetoed — core "
                    "field '%s' is empty on every output row → fix ladder",
                    missing_core,
                )
                _log_cascade(
                    state, "cascade-exhausted-rescue-null-core",
                    f"real items (min_count={_rescue_min}) but core field "
                    f"'{missing_core}' is null on every row → not "
                    "field_confirmation",
                )
            # [wave-74 task-2/job-1832] same evidence conjunct on the rescue
            # leg only — the null-core veto row above stays exactly as it was,
            # so a suppressed rescue still logs the honest cleanup below.
            elif _rescue_items and (
                (state.get("input_mode") or "").strip() == "url_list"
                or _discovery_evidence_ok(report)
            ):
                logger.info(
                    "route_after_testing: retries exhausted (count=%d, reason=%s) but "
                    "output has real items → field_confirmation (rescue, skip_approvals → run_execution)",
                    retry_count, _reason,
                )
                _log_cascade(
                    state, "cascade-exhausted-rescue",
                    f"retries exhausted ({_reason}) but real items "
                    f"(min_count={_rescue_min}) → field_confirmation",
                )
                return "field_confirmation"
            logger.error(
                "route_after_testing: retries exhausted in cascade (count=%d, "
                "action=%s, reason=%s) → FAIL (skip_approvals job, no human to break the loop)",
                retry_count, _action, _reason,
            )
            # [W26-8/prod-410] this row is the one that was missing — the
            # silent cleanup arm behind the "tested PASS but execution never
            # ran" mystery.
            _log_cascade(
                state, "cascade-exhausted-cleanup",
                f"retries exhausted ({_action}: {_reason})"
                + (f", core '{missing_core}' null on every row" if missing_core else "")
                + f" → cleanup (skip_approvals, rescue floor {_rescue_min})",
            )
            return _exhausted_cleanup_redirect(
                state,
                _terminal_after_retest_check(
                    state, _terminal_after_grace_check(state, "cleanup")
                ),
                cov_reason=_cov_reason, missing_core=missing_core,
                contract_bad=_contract_bad,
                count_regression=_count_regression,
                volume_reason=_volume_reason,
                det_blockers=_det_blockers,
                known_yield_gap=_known_yield_gap,
            )
        logger.warning(
            "route_after_testing: retries exhausted in cascade (count=%d, "
            "action=%s, reason=%s) → human_approval",
            retry_count, _action, _reason,
        )
        _log_cascade(
            state, "cascade-exhausted",
            f"retries exhausted ({_action}: {_reason}) → human_approval",
        )
        return _terminal_after_retest_check(
            state, _terminal_after_grace_check(state, "human_approval")
        )

    # [A1/QW-3] "retest": unproven coverage (429 / browser-service throttle /
    # transient render block). Re-test the SAME draft — code_tester →
    # code_tester — after a backoff. The retest counter is maintained inside
    # _invoke_code_tester (same-draft fingerprint → increment, changed draft →
    # reset) because routing functions cannot mutate state. test_retry_count
    # deliberately does NOT advance: this is not a strategy or code failure,
    # and it must not consume the fix budget or approach FINAL_RETRY_SENTINEL.
    if _action == "retest":
        _retests = int(state.get("test_retest_count", 0) or 0)
        if _retests < 2:
            import time as _time

            _backoff = min(30.0 * (_retests + 1), 60.0)
            logger.warning(
                "route_after_testing: %s — re-testing the same draft after a "
                "%.0fs backoff (retest %d/2, retry budget untouched)",
                _reason, _backoff, _retests + 1,
            )
            _time.sleep(_backoff)
            _log_cascade(state, "retest", _reason)
            return "code_tester"
        logger.warning(
            "route_after_testing: %s — retest budget exhausted (%d)",
            _reason, _retests,
        )
        # [wave-93.4 P1 §2b] Retest-budget-exhausted conversion gate. The
        # legacy conversion turned an UNPROVEN/infra wall into a writer
        # cycle (the leak at the old :4093-4098); with a stamped unfixable
        # complaint the conversion stops here. D3 guards mirror the wall
        # lane: non-PASS only, non-vacuous classes only (an empty-issues
        # crash-only report keeps the legacy conversion).
        _cv_conv = _complaint_verdict(report)
        if (
            _cv_conv is not None
            and assessment != "PASS"                                  # D3b
            and bool(_cv_conv.get("classes_present"))                 # D3a
            and not _cv_conv.get("has_fixable_issues")
            and set(_cv_conv.get("classes_present") or []) <= {"wall", "infra", "harness"}
        ):
            if (
                set(_cv_conv.get("classes_present") or []) == {"infra"}
                or bool(state.get("access_wall_all_throttled"))
            ):
                _cv_dest = "park_browser_unavailable"
            elif state.get("skip_approvals", False):
                _cv_dest = "cleanup"
            else:
                _cv_dest = "human_approval"
            _log_cascade(
                state, "retest-exhausted-unfixable",
                f"{_reason} → {_cv_dest} (no writer cycle)",
            )
            # wave-22 forced-retest wrap kept (base §2b shape). NO
            # _exhausted_cleanup_redirect belt here: the wave-26 wiring pin
            # (test_wave26_terminal_cleanup_invariant:181) hard-counts the
            # THREE exhausted-gate call sites that pass the seven vetoes — a
            # fourth kwarg-passing site breaks it, and a kwargs-less call
            # would run the rescue with every veto default-clean (a stronger
            # posture than the gate itself). The WALL LANE carries the belt;
            # this arm's window (stamped unfixable + retest family) is the
            # lane's residual.
            return _terminal_after_retest_check(state, _cv_dest)
        _action = "scraper"   # legacy byte-identical for fixable/stamped-absent reports

    if (
        _action == "strategy"
        and assessment == "PASS"
        and not _cov_reason
        and state.get("clean_pass_seen")
    ):
        # [wave-67 L2] clean-PASS-only escalation gate: once a PASS-terminal
        # route latched this job (field_confirmation with fix budget remaining
        # = the clean-PASS arm or the ground-truth override shipped), a later
        # strategy-class verdict on a PASS-verdict report downgrades to a
        # targeted code-fix instead of abandoning the strategy that
        # demonstrably produced a passing scraper. 1307 lyko: two post-PASS
        # strategy-switch cascades + 3 writer windows + 3 tester cycles
        # re-derived the IDENTICAL http_navigation artifact — 35.2min of
        # churn. Scope (pass-rate critic): this arm ONLY, BELOW the
        # defective-PASS fall-throughs — the field-PASS coverage downgrade
        # (_cov_reason) keeps today's routing (locumtenens), phase1-untested
        # and the CLI-contract remand route before this arm is reached, and
        # mutated-verdict-retest returns long before it. FAIL verdicts never
        # gate (the ladder stays full for honest failures).
        _action = "scraper"
        _reason = (
            "clean-pass gate: a PASS already shipped this job — the proven "
            f"strategy stays ({_reason})"
        )
    if _action == "strategy":
        logger.info(
            "route_after_testing: STRATEGY switch — '%s' failed (%s) → scraper_analyzer "
            "(retry %d/%d)",
            _strategy or "(none)",
            _reason,
            retry_count + 1,
            MAX_TEST_RETRIES + 1,
        )
        # [wave-24 W24-7] Neutral label: this row logs the DECISION to consult
        # the strategy ladder, not an outcome — scraper_analyzer hasn't picked
        # yet, and the anti-bot authority can force the SAME strategy back
        # (394 logged "strategy-switch" for a cycle that re-picked playwright).
        # The honest resolution row (strategy-switch vs code-fix (strategy
        # rerun)) is logged by _decide_strategy once the pick exists.
        _log_cascade(state, "strategy-ladder", _reason)
        return "scraper_analyzer"
    if _action == "scraper":
        logger.info(
            "route_after_testing: code bug (%s) → code_writer (targeted fix, retry %d/%d)",
            _reason,
            retry_count + 1,
            MAX_TEST_RETRIES + 1,
        )
        _log_cascade(state, "code-fix", _reason)
        return "code_writer"

    if retry_count < MAX_TEST_RETRIES:
        # LLM-decided routing: code_tester's remediation.target says whether the
        # failure is a MAPPING problem (re-run product_analyzer for the field) or
        # a SCRAPER problem (regenerate the scraper, as before). If code_tester
        # didn't emit a remediation, default to the existing scraper_analyzer path.
        remediation = (report.get("remediation") or {}) if isinstance(report, dict) else {}
        remap_count = state.get("remap_count", 0) or 0
        # [wave-32 C2] Evidence-based remap denial: when every named failing
        # field is PROVEN dead on a full render, re-mapping cannot create a
        # source — burn no remap cycle (and no writer window behind it).
        # field_confirmation is the coverage-gap interrupt: it auto-acknowledges
        # under skip_approvals and carries the same approval UX in prod.
        if (
            isinstance(remediation, dict)
            and remediation.get("target") == "mapping"
            and _remap_proven_dead(state, remediation.get("fields") or [])
        ):
            logger.warning(
                "route_after_testing: mapping failure but every named field "
                "%s is PROVEN dead (tested=empty, provenance=full) — "
                "re-mapping cannot create a source → field_confirmation",
                remediation.get("fields"),
            )
            _log_cascade(
                state, "mapping-remap-denied",
                f"proven-dead sources: {remediation.get('fields')}",
            )
            return "field_confirmation"
        if (
            isinstance(remediation, dict)
            and remediation.get("target") == "mapping"
            and remap_count < MAX_REMAPS
            and remediation.get("fields")
        ):
            logger.info(
                "route_after_testing: %s (confidence=%.2f) — mapping failure, re-map %s via "
                "product_analyzer (remap %d/%d, retry %d/%d)",
                assessment,
                confidence,
                remediation.get("fields"),
                remap_count + 1,
                MAX_REMAPS,
                retry_count + 1,
                MAX_TEST_RETRIES + 1,
            )
            _log_cascade(state, "mapping-remap", str(remediation.get("fields")))
            return "product_analyzer"
        # [A5] Default: a refine-class failure (items extracted, quality gaps)
        # is a CODE fix — send it straight to code_writer. Routing through
        # scraper_analyzer re-picks the SAME strategy and the writer
        # regenerates from scratch (job 46: ~25 min of regenerate loops on a
        # draft that was one targeted edit away from passing).
        logger.info(
            "route_after_testing: %s (confidence=%.2f, high_severity=%s), "
            "retry %d/%d via code_writer (targeted fix)",
            assessment,
            confidence,
            high_severity,
            retry_count + 1,
            MAX_TEST_RETRIES + 1,
        )
        _log_cascade(state, "refine-fix", f"{assessment} confidence={confidence:.2f}")
        return "code_writer"

    # [wave-55 GAP-1a] `missing_core` gates the cascade twin of this arm above —
    # the catch-all must not be the door a null core column walks out of.
    if (
        not missing_core
        and confidence >= MIN_CONFIDENCE_PARTIAL
        and _scraper_produced_valid_output(state)
    ):
        logger.warning(
            "route_after_testing: retries exhausted (count=%d, assessment=%s, "
            "confidence=%.2f) → field_confirmation (partial output with valid products)",
            retry_count,
            assessment,
            confidence,
        )
        return "field_confirmation"

    logger.warning(
        "route_after_testing: retries exhausted (count=%d, assessment=%s) "
        "→ human_approval",
        retry_count,
        assessment,
    )
    # [wave-22 B5] the catch-all arm used to be the one route RCAs could
    # never see — log it like every sibling arm.
    _log_cascade(
        state, "exhausted-human-approval",
        f"retries exhausted, assessment={assessment} confidence={confidence:.2f}",
    )

    return _terminal_after_retest_check(
        state, _terminal_after_grace_check(state, "human_approval")
    )
