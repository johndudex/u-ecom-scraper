"""[wave-93 item 2] Fail-fast ban circuit breaker + its cascade transport.

Job 2425/2427 yeti.com class: the probe honestly passes a SMALL burst on a
plain rung, the derived plain scraper hits the PX wall during the real crawl,
and the loop bleeds one ~5s ban per URL until the tester's 300s wall — 0/156
with a verdict the cascade cannot act on. Item 2 aborts the crawl after N
consecutive bans with a PARTIAL artifact + ``metadata.banned_abort`` and a
clean ``sys.exit(2)``, and gives the exit a DETERMINISTIC consumer reachable
from the testing cascade (plan §2a [B5]):

- ``src/ban_guard.py`` — ``classify_ban`` + ``BanBreaker`` (single source of
  truth; marker vocabulary mirrors probe.py ``_classify_uc_block``);
- templates wire the breaker into their phase-2 loops (UC / requests /
  http_navigation);
- ``webapp/agents/constants.py`` — ``BAN_ABORT_SENTINEL`` +
  ``ban_abort_token`` (import-safe by design — constants imports nothing);
- ``shell_tools.run_scraper`` BOTH lanes append the sentinel from the output
  metadata (the tester LLM and the downstream report see it);
- ``route_after_testing`` — deterministic pre-read (report crash_error lacks
  the sentinel → read the persisted workspace output) + a TOP-placed
  ``classify_test_failure`` arm (before launch/selector/429 — any lower
  placement lets ``_BLOCKED_RE`` steal "blocked" out of the sentinel) + the
  anti-bot downgrade exemption;
- ``run_execution`` stamps the sentinel into the persisted execution record
  (production-record honesty).

Run: docker compose exec -T django bash -lc 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave93_ban_breaker.py -q'
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

try:  # RED-tolerant import: every ban_guard test fails with a named reason
    ban_guard = importlib.import_module("src.ban_guard")
except Exception as _exc:  # pragma: no cover - RED phase only
    ban_guard = None
    _BAN_GUARD_IMPORT_ERROR = str(_exc)

rat = importlib.import_module("agents.nodes.route_after_testing")
constants = importlib.import_module("agents.constants")


def _require_ban_guard():
    assert ban_guard is not None, (
        f"src/ban_guard.py missing or unimportable: "
        f"{globals().get('_BAN_GUARD_IMPORT_ERROR', '?')}"
    )


# ── helpers ────────────────────────────────────────────────────────────────


def _literal_from_source(path: str, varname: str):
    """Pull a module-level literal without importing the module (probe.py
    needs fastapi; graph.py drags the whole graph)."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == varname:
                    return ast.literal_eval(node.value)
    return None


def _report(crash="", **over):
    rep = {
        "overall_assessment": "FAIL",
        "confidence_score": 0.35,
        "crash_error": crash,
    }
    rep.update(over)
    return rep


# ── src/ban_guard.py unit matrix (plan §2c RED behavioral) ─────────────────


class TestBanGuardUnitMatrix:
    def test_401_407_429_status_alone_bans(self):
        """[wave-93 B] 401/407/429 stay status-alone bans: the identity was
        refused outright — no body needed."""
        _require_ban_guard()
        for status in (401, 407, 429):
            assert ban_guard.classify_ban(status, "") is True, status
            assert ban_guard.classify_ban(status, None) is True, status
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban(status=429)
        assert br.bans == 1
        assert not br.tripped

    def test_403_bare_body_is_neutral(self):
        """[wave-93 B] DELISTED-PDP class: sites serve delisted products as
        bare 403 — at 30% delisted, ~30% odds of 5 consecutive bare 403s in a
        crawl. A bare 403 (empty/no-marker body) is NEUTRAL, never a ban."""
        _require_ban_guard()
        assert ban_guard.classify_ban(403, "") is False
        assert ban_guard.classify_ban(403, None) is False
        assert (
            ban_guard.classify_ban(403, "<html><body>Product unavailable</body></html>")
            is False
        )

    def test_403_marker_body_bans(self):
        """[wave-93 B] a 403 whose body carries a wall marker IS a ban."""
        _require_ban_guard()
        assert ban_guard.classify_ban(403, "<html>px-captcha</html>") is True
        assert (
            ban_guard.classify_ban(403, "<html>Checking you are human. captcha</html>")
            is True
        )

    def test_delisted_catalog_crawl_shape_never_trips(self):
        """[wave-93 B, refined by N4] the reviewer crawl shape:
        403,403,404,403,403 all bare — a delisted-heavy catalog must never
        trip the breaker. Bare 403s are unproven neutrals (NO reset under N4,
        but they never increment either); the 404 is the benign-reset class."""
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        statuses = (403, 403, 404, 403, 403)
        for status in statuses:
            verdict = (
                "ban"
                if ban_guard.classify_ban(status, "")
                else "neutral"
            )
            if verdict == "ban":
                br.observe_ban(status=status)
            elif status in (404, 410):
                br.observe_neutral_reset()
            else:
                br.observe_neutral_no_reset()
        assert not br.tripped
        assert br.bans == 0  # bare 403s never incremented; the 404 reset

    def test_404_neutral_resets_counter(self):
        """[wave-93 F5 -> N4] reset-on-neutral is now a NAMED class: only a
        genuinely benign response (404/410) resets — ``observe_neutral_
        reset``. Transport-refused/bare-403/5xx neutrals NO LONGER reset
        (see TestNeutralClasses)."""
        _require_ban_guard()
        assert ban_guard.classify_ban(404, "<html>not found</html>") is False
        br = ban_guard.BanBreaker(limit=2)
        br.observe_ban()
        br.observe_neutral_reset()
        assert br.bans == 0 and not br.tripped

    def test_scattered_bans_with_neutrals_never_trip(self):
        """[wave-93 F5 -> N4] scattered shape (ban, 404-reset, ban, 404-reset,
        ...): a dead-link-heavy crawl must NEVER trip; 5 back-to-back bans
        MUST."""
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban()
            br.observe_neutral_reset()
        assert not br.tripped
        assert br.bans == 0
        for _ in range(5):
            br.observe_ban()
        assert br.tripped

    def test_410_and_other_5xx_neutral(self):
        """[wave-93 F4] 5xx INCLUDING 503 is transient/server noise —
        neutral, never a ban."""
        _require_ban_guard()
        for status in (410, 500, 502, 503, 301, 302):
            assert ban_guard.classify_ban(status, "<html>serve noise</html>") is False, status
        assert ban_guard.classify_ban(503, "") is False

    def test_503_is_neutral_transient(self):
        """[wave-93 F4] 503 is the classic transient blip — dropping it from
        the ban set is the fix; a crawl must not die on it."""
        _require_ban_guard()
        assert ban_guard.classify_ban(503, "") is False
        assert ban_guard.classify_ban(503, "<html>Service Unavailable</html>") is False

    def test_content_success_resets(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban()
        br.observe_ban()
        assert br.bans == 2
        br.observe_success()
        assert br.bans == 0
        assert not br.tripped

    def test_five_consecutive_bans_trip(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(4):
            br.observe_ban()
        assert not br.tripped
        br.observe_ban()
        assert br.tripped

    def test_limit_zero_never_trips(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=0)
        for _ in range(50):
            br.observe_ban()
        assert not br.tripped

    def test_limit_reads_env_with_default(self, monkeypatch):
        """[wave-93 F] the adversarial-fix pass RE-ENABLED the default (5):
        the interim default-OFF kill existed only until the corrected
        semantics landed (F1-F6+A+B+C)."""
        _require_ban_guard()
        monkeypatch.delenv("SCRAPER_BAN_ABORT_N", raising=False)
        assert ban_guard.BanBreaker().limit == 5
        assert ban_guard.ban_abort_limit() == 5

    def test_env_zero_disables(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_N", "0")
        br = ban_guard.BanBreaker()
        assert br.limit == 0
        for _ in range(10):
            br.observe_ban()
        assert not br.tripped

    def test_env_malformed_falls_back_to_default(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_N", "five")
        assert ban_guard.BanBreaker().limit == 5

    def test_small_page_generic_marker_bans(self):
        _require_ban_guard()
        body = "<html><body>Checking you are human. captcha verification</body></html>"
        assert len(body) < ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is True

    def test_large_page_prose_captcha_is_not_a_ban(self):
        _require_ban_guard()
        filler = "Real product content. " * 3000  # > 50,000 chars
        body = f"<html><body>{filler} The word captcha appears in prose here.</body></html>"
        assert len(body) > ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is False

    def test_strong_marker_anywhere_is_a_ban_even_large(self):
        """[reviews N2] "press & hold"/"press and hold" are DEMOTED to the
        small-page GENERIC set: they are ordinary appliance-instruction prose
        ("press and hold the POWER button"), and N2 makes the strong set run
        even when a title extracted — a prose token there would ban real PDPs
        again. Large-page strong coverage is carried by the vendor tech
        tokens, pinned below."""
        _require_ban_guard()
        filler = "x" * 60_000
        body = f"<html><body>{filler}press &amp; hold to continue</body></html>".replace(
            "&amp;", "&"
        )
        assert len(body) > ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is False

    def test_strong_tech_tokens_still_ban_on_large_pages(self):
        """[reviews N2/N3] the strong set is vendor/tech vocabulary ONLY and
        stays strong-anywhere — on a LARGE page too."""
        _require_ban_guard()
        filler = "x" * 60_000
        for marker in ("px-captcha", "perimeterx", "cf-chl", "datadome"):
            body = f"<html><body>{filler}{marker}</body></html>"
            assert len(body) > ban_guard.SMALL_PAGE_BYTES
            assert ban_guard.classify_ban(200, body) is True, marker

    def test_strong_px_captcha_marker(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(200, "<html>px-captcha</html>") is True

    def test_px_tech_markers_strong_anywhere_even_large(self):
        """[wave-93 F3] the PX/vendor tech tokens survive as strong-anywhere:
        widget DOM ids, app-id variables, vendor product names, and the PX
        challenge-page title — none of them appear in ordinary product
        prose."""
        _require_ban_guard()
        filler = "Real product content. " * 3000  # > SMALL_PAGE_BYTES
        for marker in (
            "px-captcha",
            "_pxAppId",
            "perimeterx",
            "akamai bot manager",
            "client side authentication",
        ):
            body = f"<html><body>{filler}{marker}</body></html>"
            assert len(body) > ban_guard.SMALL_PAGE_BYTES
            assert ban_guard.classify_ban(200, body) is True, marker

    def test_demoted_prose_markers_large_page_not_a_ban(self):
        """[wave-93 F3] the demoted tokens are ordinary English that appears
        in novel titles, news headlines, legal footers and appliance/radio/toy
        PDP instructions — on a LARGE page they must NOT ban. The small-page
        GENERIC rule still catches them on a tiny interstitial."""
        _require_ban_guard()
        filler = "Real product content. " * 3000  # > SMALL_PAGE_BYTES
        for phrase in (
            "Access Denied",  # novel title / news headline / legal footer
            "Request Blocked",
            "Unusual Traffic",
            "Human Challenge",
            "Are You a Robot",
            "Please Verify You Are a Human",
            "access-denied",
        ):
            body = f"<html><body>{filler}{phrase}</body></html>"
            assert len(body) > ban_guard.SMALL_PAGE_BYTES
            assert ban_guard.classify_ban(200, body) is False, phrase

    def test_demoted_prose_markers_small_page_still_ban(self):
        """[wave-93 F3] demoted tokens survive in the small-page GENERIC set:
        a tiny interstitial saying "Access Denied" is still a wall."""
        _require_ban_guard()
        body = "<html><body>Access Denied</body></html>"
        assert len(body) < ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is True

    def test_appliance_prose_page_extracts_and_never_classifies(self):
        """[reviews N2 — F3 regression pin] the reviewer body: "Press and
        hold the POWER button for 3 seconds to reset." — an appliance PDP
        extracts a title, so it is a SUCCESS. The prose CTA token is demoted
        to the small-page GENERIC set, so BOTH layers stay clean: the title
        suppresses the generic arm, and the strong set carries no prose
        tokens — the protection now lives in the VOCABULARY, not the
        ordering."""
        _require_ban_guard()
        appliance_body = (
            "<html><head><title>Portable Radio — Operating Guide</title></head>"
            "<body><h1>Portable Radio</h1>"
            "<p>Press and hold the POWER button for 3 seconds to reset.</p>"
            + ("Spec sheet line. " * 4000)
            + "</body></html>"
        )
        assert len(appliance_body) > ban_guard.SMALL_PAGE_BYTES
        assert (
            ban_guard.decide_ban_verdict("Portable Radio", 200, appliance_body)
            == "success"
        )
        # [N2] demotion: the classify layer alone no longer calls it either.
        assert ban_guard.classify_ban(200, appliance_body) is False
        # ... and the demoted token still catches a SMALL interstitial.
        assert (
            ban_guard.classify_ban(200, "<html><body>press and hold to continue</body></html>")
            is True
        )

    def test_challenge_page_decision_is_ban(self):
        """[wave-93 F2+F3] a real challenge body extracts nothing — the
        EXTRACT-FIRST decision falls through to classify and bans."""
        _require_ban_guard()
        challenge = (
            "<html><body><div id=\"px-captcha\"></div>"
            "<script>var _pxAppId = 'PX123';</script>"
            "<p>Press and hold to continue</p></body></html>"
        )
        assert ban_guard.decide_ban_verdict("", 200, challenge) == "ban"
        assert ban_guard.decide_ban_verdict(None, 200, challenge) == "ban"

    def test_empty_extraction_clean_page_decision_is_neutral(self):
        _require_ban_guard()
        assert ban_guard.decide_ban_verdict("", 200, "<html>thin page</html>") == "neutral"
        assert ban_guard.decide_ban_verdict("", 404, "<html>not found</html>") == "neutral"
        assert ban_guard.decide_ban_verdict("", 503, "") == "neutral"

    def test_empty_body_clean_status_not_a_ban(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(200, "") is False
        assert ban_guard.classify_ban(None, None) is False
        assert ban_guard.classify_ban(0, "") is False

    def test_block_status_codes_parity(self):
        """[wave-93 F4] DIVERGENCE retarget: the breaker's status set is now
        {401, 407, 429} — 503 dropped (classic transient blip: a crawl must
        not die on it) and 403 deliberately excluded from the status-alone
        set because delisted-PDP catalogs serve bare 403s (B: 403 is
        marker-gated in classify_ban instead). graph.py's and probe.py's sets
        KEEP {401,403,407,429,503} and stay pinned: a probe rung re-measure
        may legitimately advance on a 503, so the probe parity is a separate
        contract, not drift."""
        _require_ban_guard()
        graph_codes = _literal_from_source(
            os.path.join(ROOT, "webapp", "agents", "graph.py"), "_BLOCK_STATUS_CODES"
        )
        probe_codes = _literal_from_source(
            os.path.join(ROOT, "browser_service", "probe.py"),
            "_SUSTAIN_BLOCK_STATUS_CODES",
        )
        assert set(ban_guard.BLOCK_STATUS_CODES) == {401, 407, 429}
        assert 403 not in ban_guard.BLOCK_STATUS_CODES, "403 is marker-gated (B)"
        assert 503 not in ban_guard.BLOCK_STATUS_CODES, "503 is transient noise (F4)"
        assert graph_codes is not None and probe_codes is not None
        assert set(graph_codes) == {401, 403, 407, 429, 503}
        assert set(probe_codes) == {401, 403, 407, 429, 503}


# ── [wave-93 A] tail-wall recheck: cooldown + ONE re-probe, not blind abort ─


class TestBanRecheck:
    def test_recheck_seconds_default_45(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.delenv("SCRAPER_BAN_ABORT_RECHECK_S", raising=False)
        assert ban_guard.ban_recheck_seconds() == 45

    def test_recheck_seconds_zero_disables(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_RECHECK_S", "0")
        assert ban_guard.ban_recheck_seconds() == 0

    def test_recheck_seconds_malformed_defaults_negative_is_off(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_RECHECK_S", "soon")
        assert ban_guard.ban_recheck_seconds() == 45
        monkeypatch.setenv("SCRAPER_BAN_ABORT_RECHECK_S", "-3")
        assert ban_guard.ban_recheck_seconds() == 0

    def test_plan_recheck_reports_cooldown_and_do(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        cooldown, do = br.plan_recheck()
        assert (cooldown, do) == (45, True)
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 0)
        assert br.plan_recheck() == (0, False)

    def test_record_recheck_ok_resets_and_continues(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban()
        assert br.tripped
        assert br.record_recheck(True) is True
        assert br.bans == 0 and not br.tripped
        assert br.recheck_attempted is True and br.recheck_ok is True

    def test_record_recheck_fail_keeps_trip_and_records(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/1", status=429)
        assert br.record_recheck(False) is False
        assert br.tripped
        assert br.recheck_attempted is True and br.recheck_ok is False
        assert br.last_url == "https://yeti.com/p/1"

    def test_attempt_recheck_ok_after_cooldown_continues(self, monkeypatch):
        """[wave-93 A / R-N4a] the tail-wall shape: on trip, sleep the
        cooldown, fetch last_url ONCE; only the CONTENT-BEARING success
        verdict RESETS the breaker so the crawl continues."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/1", status=403)
        sleeps, fetches = [], []

        def _sleep(s):
            sleeps.append(s)

        def _content_fn(url):
            fetches.append(url)
            return "success"  # the wall lifted — the page extracts again

        assert ban_guard.attempt_recheck(br, _content_fn, sleep_fn=_sleep) is True
        assert sleeps == [45]
        assert fetches == ["https://yeti.com/p/1"]
        assert br.bans == 0 and not br.tripped
        assert br.recheck_attempted is True and br.recheck_ok is True

    def test_attempt_recheck_fail_aborts_with_flags(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/2", status=429)
        assert (
            ban_guard.attempt_recheck(br, lambda url: "ban", sleep_fn=lambda s: None)
            is False
        )
        assert br.tripped
        assert br.recheck_attempted is True and br.recheck_ok is False

    def test_attempt_recheck_disabled_is_immediate_abort_no_fetch(self, monkeypatch):
        """SCRAPER_BAN_ABORT_RECHECK_S=0 = off -> immediate abort: no sleep,
        no fetch, no fake recheck_attempted=True."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 0)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="u")
        fetches = []
        assert (
            ban_guard.attempt_recheck(
                br,
                lambda url: fetches.append(url) or "success",
                sleep_fn=lambda s: None,
            )
            is False
        )
        assert fetches == []
        assert br.recheck_attempted is False
        assert br.tripped

    def test_attempt_recheck_swallows_fetch_exception(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="u")

        def _boom(url):
            raise RuntimeError("transport died")

        assert ban_guard.attempt_recheck(br, _boom, sleep_fn=lambda s: None) is False
        assert br.recheck_attempted is True and br.recheck_ok is False


class TestRecheckRound2:
    """[wave-93 round-2 R-N4] the recheck machinery's own audit fixes:

    (a) PASS CRITERION — a recheck lifts the trip on the CONTENT-BEARING
        success verdict only. Today any non-"ban" answer resets and the
        crawl walks straight back into the same wall on a
        transport-refused / 5xx / 404 re-probe;
    (b) CAP — total rechecks per job capped at 2 (hard, no env override):
        a wall that survives two cooldowns + re-probes is the site's
        verdict; each further cooldown only burns wall-clock;
    (c) NAV LANE SLEEP — pinned in TestTemplateRecheckWiring below (source
        pin: the sleep/recheck call sits OUTSIDE the as_completed consumer
        loop, after the queued workers are cancelled and the in-flight
        batch drains).
    """

    # ── (a) pass criterion ────────────────────────────────────────────────

    def test_pass_verdicts_are_content_bearing_success_only(self):
        _require_ban_guard()
        # decide_ban_verdict / decide_fetch_evidence_verdict produce exactly
        # one content-bearing verdict — "success". "neutral_reset" (404/410)
        # is benign-but-empty: NOT a lift.
        assert ban_guard.RECHECK_PASS_VERDICTS == frozenset({"success"})

    def test_recheck_neutral_verdict_does_not_lift(self, monkeypatch):
        """[R-N4a] a neutral re-probe (transport-refused / 5xx / bare-403
        shape) must FAIL the recheck and leave the trip standing — the old
        bool contract accepted any non-"ban" answer as lifted."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/1", status=429)
        probes = []
        assert (
            ban_guard.attempt_recheck(
                br,
                lambda url: probes.append(url) or "neutral",
                sleep_fn=lambda s: None,
            )
            is False
        )
        assert probes == ["https://yeti.com/p/1"], (
            "the recheck must actually re-probe before failing"
        )
        assert br.tripped and br.bans == 5, "a neutral re-probe must NOT reset"
        assert br.recheck_attempted is True and br.recheck_ok is False

    def test_recheck_neutral_reset_404_verdict_does_not_lift(self, monkeypatch):
        """[R-N4a] a 404/410 re-probe (``neutral_reset``) proves the PAGE is
        gone, not that the identity works — the recheck fails and the crawl
        aborts; it must not reset-and-continue over a dead URL."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/2", status=403)
        assert (
            ban_guard.attempt_recheck(
                br, lambda url: "neutral_reset", sleep_fn=lambda s: None
            )
            is False
        )
        assert br.tripped and br.bans == 5
        assert br.recheck_ok is False

    def test_recheck_success_verdict_lifts(self, monkeypatch):
        """[R-N4a] the one content-bearing pass: verdict ``success`` resets
        the breaker and the crawl continues."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/3", status=429)
        assert (
            ban_guard.attempt_recheck(
                br, lambda url: "success", sleep_fn=lambda s: None
            )
            is True
        )
        assert br.bans == 0 and not br.tripped
        assert br.recheck_ok is True

    def test_recheck_bool_true_is_not_a_lift(self, monkeypatch):
        """[R-N4a] the OLD bool contract must not silently satisfy the new
        criterion — a legacy ``True``-shaped answer is not the "success"
        verdict, so it fails the recheck (callers migrated to verdicts)."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="u", status=429)
        assert (
            ban_guard.attempt_recheck(br, lambda url: True, sleep_fn=lambda s: None)
            is False
        )
        assert br.tripped

    # ── (b) hard cap: 2 rechecks per job ──────────────────────────────────

    def test_recheck_cap_is_two_and_hardcoded(self):
        _require_ban_guard()
        assert ban_guard.MAX_BAN_RECHECKS == 2

    def test_recheck_cap_reads_no_env_override(self, monkeypatch):
        """[R-N4b] the cap is HARD — no env knob raises it."""
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_MAX_RECHECKS", "9")
        monkeypatch.setenv("SCRAPER_BAN_ABORT_RECHECKS", "9")
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        assert br.plan_recheck() == (45, True)
        assert ban_guard.MAX_BAN_RECHECKS == 2

    def test_third_trip_aborts_without_probe(self, monkeypatch):
        """[R-N4b] after 2 failed rechecks the NEXT trip aborts WITHOUT
        re-probing (asserted via the probe-call count)."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(5):
            br.observe_ban(url="https://yeti.com/p/4", status=429)
        probes = []

        def _neutral(url):
            probes.append(url)
            return "neutral"

        assert ban_guard.attempt_recheck(br, _neutral, sleep_fn=lambda s: None) is False
        assert ban_guard.attempt_recheck(br, _neutral, sleep_fn=lambda s: None) is False
        assert len(probes) == 2 and br.recheck_count == 2
        # third trip at the cap: abort WITHOUT a probe (verdict would even
        # be a pass — the cap, not the answer, decides)
        assert (
            ban_guard.attempt_recheck(
                br, lambda url: probes.append(url) or "success", sleep_fn=lambda s: None
            )
            is False
        )
        assert len(probes) == 2, "the capped trip must not re-probe"
        assert br.recheck_count == 2 and br.tripped

    def test_recheck_cap_counts_successful_rechecks_too(self, monkeypatch):
        """[R-N4b] the cap bounds TOTAL rechecks per job — successes included.
        Two lifts, then the third trip aborts without a probe."""
        _require_ban_guard()
        monkeypatch.setattr(ban_guard, "ban_recheck_seconds", lambda: 45)
        br = ban_guard.BanBreaker(limit=5)
        probes = []
        for trip in range(3):
            for _ in range(5):
                br.observe_ban(url=f"https://yeti.com/p/{trip}", status=429)
            assert br.tripped
            if trip < 2:
                assert (
                    ban_guard.attempt_recheck(
                        br,
                        lambda url: probes.append(url) or "success",
                        sleep_fn=lambda s: None,
                    )
                    is True
                )
            else:
                assert (
                    ban_guard.attempt_recheck(
                        br,
                        lambda url: probes.append(url) or "success",
                        sleep_fn=lambda s: None,
                    )
                    is False
                )
        assert br.recheck_count == 2
        assert len(probes) == 2, "only the first two trips re-probed"


# ── constants sentinel ─────────────────────────────────────────────────────


class TestBanAbortSentinel:
    def test_sentinel_value(self):
        assert constants.BAN_ABORT_SENTINEL == "BAN-ABORT:"

    def test_token_format(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        assert tok == "BAN-ABORT: blocked after 5 consecutive bans (last=https://yeti.com/p/1)"
        assert constants.BAN_ABORT_SENTINEL in tok

    def test_token_carries_last_status(self):
        """[wave-93 D] 429 trips must be distinguishable downstream: the token
        gains ``last_status`` so the classifier can route the retest/backoff
        verdict instead of burning a strategy switch."""
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1", last_status=429)
        assert tok == (
            "BAN-ABORT: blocked after 5 consecutive bans "
            "(last=https://yeti.com/p/1, last_status=429)"
        )
        assert constants.BAN_ABORT_SENTINEL in tok
        # absent/zero last_status keeps the legacy shape byte-identical
        assert "last_status" not in constants.ban_abort_token(5, "https://yeti.com/p/1")
        assert "last_status" not in constants.ban_abort_token(5, "u", last_status=0)

    def test_token_last_status_vocabulary_safe(self):
        """[C10] the last_status suffix must not add steerable vocabulary."""
        tok = constants.ban_abort_token(3, "https://x/", last_status=429)
        lowered = tok.lower()
        for bad in ("timeout", "exceeded", "launch", "selector", "traceback"):
            assert bad not in lowered, bad

    def test_token_vocabulary_safe(self):
        """[C10] No earlier regex class may steal the sentinel: it must never
        carry timeout / launch / selector / traceback vocabulary."""
        tok = constants.ban_abort_token(3, "https://x/")
        lowered = tok.lower()
        for bad in ("timeout", "exceeded", "launch", "selector", "traceback"):
            assert bad not in lowered, bad

    def test_constants_module_imports_nothing(self):
        """Header constraint: constants.py must NEVER import from other
        agents-package modules (circular-import safety)."""
        src_path = os.path.join(ROOT, "webapp", "agents", "constants.py")
        with open(src_path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("agents", "webapp")), alias.name
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith(("agents", "webapp")), mod
                assert node.level == 0, "relative import in constants.py"


# ── classify_test_failure arm ([B5/C10] TOP placement) ─────────────────────


class TestClassifyBanAbortArm:
    def test_sentinel_zero_items_is_strategy_banned_abort(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        action, reason = rat.classify_test_failure(_report(tok), "http_requests")
        assert action == "strategy"
        assert "banned_abort" in reason

    def test_sentinel_with_items_is_pass_with_flag(self):
        """[wave-93 F6] item-count aware: a sample that extracted REAL rows
        then tripped must NOT be strategy-switched (that burns uc_residential
        where the old rc=0-with-rows shape likely PASSED) — it is a
        PASS-with-flag verdict: action "pass", and no strategy switch."""
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        action, reason = rat.classify_test_failure(
            _report(tok, extracted_items=3), "http_requests"
        )
        assert action == "pass"
        assert "banned_abort" in reason
        assert "strategy" != action

    def test_sentinel_429_routes_retest_regardless_of_count(self):
        """[wave-93 D] a trip whose last ban was a 429 is the wave-71
        launch-retest family: UNPROVEN window, back off and re-test the SAME
        draft — never a strategy switch, regardless of how many rows were
        banked."""
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1", last_status=429)
        action, reason = rat.classify_test_failure(
            _report(tok, extracted_items=3), "http_requests"
        )
        assert action == "retest"
        assert "429" in reason
        # zero rows takes the same retest arm
        action0, reason0 = rat.classify_test_failure(_report(tok), "http_requests")
        assert action0 == "retest"
        assert "429" in reason0

    def test_sentinel_403_keeps_f6_semantics(self):
        """[wave-93 D] a 403-trip token keeps the F6 split: rows banked →
        pass-with-flag; zero rows → strategy."""
        tok403 = constants.ban_abort_token(5, "u", last_status=403)
        a_items, _ = rat.classify_test_failure(
            _report(tok403, extracted_items=7), "http_requests"
        )
        assert a_items == "pass"
        a_zero, _ = rat.classify_test_failure(_report(tok403), "http_requests")
        assert a_zero == "strategy"

    def test_arm_sits_above_launch_and_selector_arms(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        # A sentinel crash that ALSO carries launch/selector vocabulary must
        # still classify as the ban verdict — the arm fires before both.
        for tail in (
            "browserType.launch: Failed to launch chromium",
            "TimeoutError: Timeout waiting for selector '.price'",
        ):
            action, reason = rat.classify_test_failure(
                _report(f"{tok}\n{tail}"), "playwright"
            )
            assert action == "strategy", tail
            assert "banned_abort" in reason, tail

    def test_nested_script_checks_sentinel_fires(self):
        tok = constants.ban_abort_token(4, "https://yeti.com/p/2")
        rep = _report("", script_checks={"crash_error": tok})
        action, reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "strategy"
        assert "banned_abort" in reason

    def test_mapping_shape_byte_identical_without_sentinel(self):
        rep = _report(
            "",
            extracted_items=20,
            remediation={"target": "mapping", "fields": ["price"]},
        )
        action, reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "mapping"
        assert reason.startswith("field gap")

    def test_refine_shape_byte_identical_without_sentinel(self):
        rep = _report("", extracted_items=5)
        action, reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "refine"
        assert reason == "5 items, low quality"

    def test_zero_item_blocked_shape_unchanged_without_sentinel(self):
        rep = _report("Site returned blocked page (403) — could not extract")
        action, _reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "strategy"


# ── router deterministic pre-read ([B5-belt]) ──────────────────────────────


class TestRouterBanPreRead:
    slug = "ban-preread-site"

    def _workspace_output(self, tmp_path: Path, banned_abort=None, raw=None):
        ws = tmp_path / "workspace" / self.slug
        ws.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            (ws / "output_20261207_000000_1.json").write_text(raw, encoding="utf-8")
            return
        payload = {
            "site": {"name": "t"},
            "products": [],
            "metadata": {
                "phase": "extraction",
                **(
                    {"banned_abort": banned_abort}
                    if banned_abort is not None
                    else {}
                ),
            },
        }
        (ws / "output_20261207_000000_1.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def test_injects_sentinel_into_clean_report(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(
            tmp_path,
            banned_abort={
                "consecutive_bans": 5,
                "last_url": "https://yeti.com/p/1",
                "last_status": 403,
            },
        )
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL in report.get("crash_error", "")
        assert "blocked after 5 consecutive bans" in report["crash_error"]

    def test_existing_sentinel_left_untouched(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(
            tmp_path,
            banned_abort={"consecutive_bans": 5, "last_url": "u", "last_status": 403},
        )
        tok = constants.ban_abort_token(5, "u")
        report = _report(f"tester wrote it first\n{tok}")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert report["crash_error"].startswith("tester wrote it first")

    def test_no_output_file_leaves_report_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": "ghost-slug"}, root=str(tmp_path))
        assert report["crash_error"] == ""

    def test_malformed_output_leaves_report_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(tmp_path, raw="{not json")
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert report["crash_error"] == ""

    def test_output_without_banned_abort_leaves_report_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(tmp_path)
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert report["crash_error"] == ""

    def test_injection_precedes_classify_call_in_source(self):
        src_path = os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        inject_at = src.find("_inject_ban_abort_token(report, state)")
        classify_at = src.find("classify_test_failure(report, _strategy, state)")
        assert inject_at != -1, "router pre-read call missing"
        assert classify_at != -1
        assert inject_at < classify_at, "pre-read must run BEFORE the classify call"


# ── anti-bot downgrade exemption ([C11]) ───────────────────────────────────


class TestAntiBotDowngradeExemption:
    def test_carries_ban_abort_helper(self):
        tok = constants.ban_abort_token(5, "u")
        assert rat._carries_ban_abort(_report(tok), "") is True
        assert rat._carries_ban_abort(_report(""), tok) is True
        assert (
            rat._carries_ban_abort(_report("", script_checks={"crash_error": tok}), "")
            is True
        )
        assert rat._carries_ban_abort(_report(""), "") is False
        assert rat._carries_ban_abort(_report("playwright timed out"), "") is False

    def test_sentinel_strategy_verdict_survives_anti_bot_state(self):
        """_anti_bot + strategy verdict + sentinel → the exemption skips the
        downgrade: the router consults the strategy ladder."""
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        state = {
            "job_id": 0,
            "site_slug": "no-such-workspace-ban",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "anti_bot_detected": True,
            "scraper_analysis": {"strategy": "playwright"},
            "test_report": _report(tok),
        }
        assert rat.route_after_testing(state) == "scraper_analyzer"

    def test_without_sentinel_anti_bot_downgrade_still_fires(self):
        """Same shape WITHOUT the sentinel keeps today's routing: the
        strategy verdict is downgraded to a scraper fix → code_writer."""
        state = {
            "job_id": 0,
            "site_slug": "no-such-workspace-ban",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "anti_bot_detected": True,
            "scraper_analysis": {"strategy": "playwright"},
            "test_report": _report("playwright timed out after 300s on page load"),
        }
        assert rat.route_after_testing(state) == "code_writer"

    def test_downgrade_condition_wired_in_source(self):
        src_path = os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        downgrade_at = src.find("strategy switch downgraded to scraper fix")
        assert downgrade_at != -1
        # The exemption clause lives in the downgrade CONDITION (above the arm
        # body that rewrites the reason).
        clause = src[max(0, downgrade_at - 2500) : downgrade_at]
        assert "not _carries_ban_abort(report, _reason)" in clause, (
            "the anti-bot downgrade must exempt the ban-abort sentinel"
        )


# ── shell_tools.run_scraper lane stamps ([B5-primary]) ─────────────────────


def _banned_output_content(consecutive=5, last_url="https://yeti.com/p/1"):
    return json.dumps(
        {
            "site": {"name": "t"},
            "products": [],
            "metadata": {
                "phase": "extraction",
                "banned_abort": {
                    "consecutive_bans": consecutive,
                    "last_url": last_url,
                    "last_status": 403,
                },
            },
        }
    )


class _FakeScrapeResult:
    def __init__(self, data):
        self.ok = True
        self.error = ""
        self.error_class = ""
        self.transient = False
        self.unavailable = False
        self.server_error_class = ""
        self.data = data


@pytest.fixture()
def _tool_state(monkeypatch):
    from agents.tools import context as ctx

    state = {
        "job_id": 0,
        "url": "https://yeti.com/",
        "site_slug": "t",
        "input_mode": "url_list",
    }
    monkeypatch.setattr(ctx, "get_state", lambda: state)
    yield state
    ctx.clear_tool_context()


class TestShellToolsLaneStamps:
    def _run_scraper(self, monkeypatch):
        from agents.tools import shell_tools

        tools = {t.name: t for t in shell_tools.get_shell_tools()}
        return tools["run_scraper"].func

    def test_browser_lane_appends_sentinel(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        ws = tmp_path / "workspace" / "t"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n", encoding="utf-8")
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        monkeypatch.setattr(
            shell_tools,
            "post_scrape_with_retry",
            lambda url, payload, timeout=None, **kw: _FakeScrapeResult(
                {
                    "stdout": "BLOCKED after 5 consecutive bans — aborting crawl honestly",
                    "stderr": "",
                    "returncode": 2,
                    "duration": 3,
                    "output_content": _banned_output_content(),
                    "output_name": "output_1.json",
                }
            ),
        )
        result = self._run_scraper(monkeypatch)(
            scraper_path=str(ws / "scraper_draft.py"), cli_args="", timeout=600,
        )
        assert constants.BAN_ABORT_SENTINEL in result
        assert "blocked after 5 consecutive bans" in result
        assert "[exit code: 2]" in result

    def test_browser_lane_without_banned_abort_unchanged(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        ws = tmp_path / "workspace" / "t"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n", encoding="utf-8")
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        monkeypatch.setattr(
            shell_tools,
            "post_scrape_with_retry",
            lambda url, payload, timeout=None, **kw: _FakeScrapeResult(
                {
                    "stdout": "ok",
                    "stderr": "",
                    "returncode": 0,
                    "duration": 1,
                    "output_content": json.dumps(
                        {"products": [], "metadata": {"phase": "extraction"}}
                    ),
                    "output_name": "output_1.json",
                }
            ),
        )
        result = self._run_scraper(monkeypatch)(
            scraper_path=str(ws / "scraper_draft.py"), cli_args="", timeout=600,
        )
        assert constants.BAN_ABORT_SENTINEL not in result

    def test_browser_lane_malformed_output_content_safe(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        ws = tmp_path / "workspace" / "t"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n", encoding="utf-8")
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        monkeypatch.setattr(
            shell_tools,
            "post_scrape_with_retry",
            lambda url, payload, timeout=None, **kw: _FakeScrapeResult(
                {
                    "stdout": "ok",
                    "stderr": "",
                    "returncode": 0,
                    "duration": 1,
                    "output_content": "{malformed",
                    "output_name": "output_1.json",
                }
            ),
        )
        result = self._run_scraper(monkeypatch)(
            scraper_path=str(ws / "scraper_draft.py"), cli_args="", timeout=600,
        )
        assert "ok" in result
        assert constants.BAN_ABORT_SENTINEL not in result

    def test_http_lane_appends_sentinel(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        run_dir = tmp_path / "http-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "scraper_draft.py").write_text(
            "\n".join(
                [
                    "import json, os, sys",
                    "from datetime import datetime, timezone",
                    "ts = datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S_%f')",
                    "here = os.path.dirname(os.path.abspath(__file__))",
                    "path = os.path.join(here, f'output_{ts}_{os.getpid()}.json')",
                    "json.dump(",
                    "    {'products': [], 'metadata': {'banned_abort': {",
                    "        'consecutive_bans': 5, 'last_url': 'https://yeti.com/p/1',",
                    "        'last_status': 403}}},",
                    "    open(path, 'w'),",
                    ")",
                    "print('BLOCKED after 5 consecutive bans — aborting crawl honestly')",
                    "sys.exit(2)",
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: False)
        tools = {
            t.name: t
            for t in shell_tools.get_shell_tools(project_root=str(run_dir))
        }
        result = tools["run_scraper"].func(
            scraper_path=str(run_dir / "scraper_draft.py"), cli_args="", timeout=120,
        )
        assert "[exit code: 2]" in result
        assert constants.BAN_ABORT_SENTINEL in result
        assert "blocked after 5 consecutive bans" in result

    def test_http_lane_clean_run_without_banned_abort_unchanged(
        self, monkeypatch, tmp_path, _tool_state
    ):
        from agents.tools import shell_tools

        run_dir = tmp_path / "http-run-clean"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "scraper_draft.py").write_text(
            "\n".join(
                [
                    "import json, os, sys, time",
                    "from datetime import datetime, timezone",
                    "time.sleep(0.05)",
                    "ts = datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S_%f')",
                    "here = os.path.dirname(os.path.abspath(__file__))",
                    "path = os.path.join(here, f'output_{ts}_{os.getpid()}.json')",
                    "json.dump({'products': [], 'metadata': {'phase': 'extraction'}}, open(path, 'w'))",
                    "print('done')",
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: False)
        tools = {
            t.name: t
            for t in shell_tools.get_shell_tools(project_root=str(run_dir))
        }
        result = tools["run_scraper"].func(
            scraper_path=str(run_dir / "scraper_draft.py"), cli_args="", timeout=120,
        )
        assert constants.BAN_ABORT_SENTINEL not in result


# ── run_execution production-record stamp ([B4]) ───────────────────────────


class TestRunExecutionStamp:
    def test_stamp_token_from_output_metadata(self, tmp_path):
        from agents.nodes.run_execution import _banned_abort_stamp_token

        out = tmp_path / "output_1.json"
        out.write_text(
            json.dumps(
                {
                    "products": [],
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/1",
                            "last_status": 403,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        tok = _banned_abort_stamp_token(str(out))
        assert constants.BAN_ABORT_SENTINEL in tok
        assert "blocked after 5 consecutive bans" in tok

    def test_stamp_token_absent_or_malformed_is_empty(self, tmp_path):
        from agents.nodes.run_execution import _banned_abort_stamp_token

        clean = tmp_path / "clean.json"
        clean.write_text(json.dumps({"products": [], "metadata": {}}), encoding="utf-8")
        assert _banned_abort_stamp_token(str(clean)) == ""
        bad = tmp_path / "bad.json"
        bad.write_text("{nope", encoding="utf-8")
        assert _banned_abort_stamp_token(str(bad)) == ""
        assert _banned_abort_stamp_token(str(tmp_path / "missing.json")) == ""


# ── [wave-93 C] router pre-read stale-scan poisoning ───────────────────────


class TestRouterBanPreReadFreshness:
    """C: the pre-read must mirror run_execution's F8 mtime-floor precedent
    and scan the WORKSPACE ONLY — once any job trips, a floor-less scan of
    workspace AND scrapers/{slug} would poison every later failure
    classification on that site with the stamped artifact."""

    slug = "ban-preread-fresh-site"

    def _write(self, tmp_path: Path, rel: str, banned_abort, mtime: float | None):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "site": {"name": "t"},
            "products": [],
            "metadata": {
                "phase": "extraction",
                **({"banned_abort": banned_abort} if banned_abort else {}),
            },
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    def _state(self):
        return {
            "job_id": 0,
            "site_slug": self.slug,
            "input_mode": "url_list",
            "last_tested_at": time.time(),
        }

    def test_old_stamped_artifacts_in_both_dirs_not_injected(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        old = time.time() - 3600
        self._write(
            tmp_path, f"workspace/{self.slug}/output_old.json",
            {"consecutive_bans": 5, "last_url": "u", "last_status": 403}, old,
        )
        self._write(
            tmp_path, f"scrapers/{self.slug}/output_old.json",
            {"consecutive_bans": 5, "last_url": "u", "last_status": 403}, old,
        )
        report = _report("")
        rat._inject_ban_abort_token(report, self._state(), root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL not in report.get("crash_error", "")

    def test_fresh_workspace_artifact_injected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._write(
            tmp_path, f"workspace/{self.slug}/output_fresh.json",
            {"consecutive_bans": 5, "last_url": "u", "last_status": 403},
            time.time(),
        )
        report = _report("")
        rat._inject_ban_abort_token(report, self._state(), root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL in report.get("crash_error", "")
        assert "last_status=403" in report["crash_error"]  # [D] passthrough

    def test_fresh_scrapers_artifact_not_injected_by_preread(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._write(
            tmp_path, f"scrapers/{self.slug}/output_fresh.json",
            {"consecutive_bans": 5, "last_url": "u", "last_status": 403},
            time.time(),
        )
        report = _report("")
        rat._inject_ban_abort_token(report, self._state(), root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL not in report.get("crash_error", "")

    # ── [wave-93 round-2 R-N5] the 0.0 fallback re-admits ANY stale artifact ─
    # A state with neither last_tested_at nor a job started_at fell all the
    # way to floor 0.0 — the pre-read then scanned EVERY prior artifact on
    # the site. created_at is ALWAYS present on ScrapeJob (auto_now_add), so
    # the chain ends there, never at 0.0.

    @pytest.mark.django_db
    def test_preread_floor_falls_back_to_created_at(self):
        """Neither last_tested_at nor started_at, but created_at present →
        floor == created_at - epsilon (NOT 0.0)."""
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(url="https://preread-created.example/")
        assert job.created_at is not None
        floor = rat._ban_preread_floor({"job_id": job.id})
        assert floor == pytest.approx(job.created_at.timestamp() - 2.0), (
            "R-N5: the created_at fallback must bound the floor (never 0.0)"
        )

    @pytest.mark.django_db
    def test_stale_artifact_older_than_created_at_not_injected(
        self, tmp_path, monkeypatch
    ):
        """The bug shape: no last_tested_at, job never started (started_at
        NULL) — a stamped artifact from a PRIOR era (mtime before this job's
        created_at) must NOT be injected."""
        from scraper.models import ScrapeJob

        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        job = ScrapeJob.objects.create(url="https://preread-stale.example/")
        assert job.started_at is None
        old = job.created_at.timestamp() - 3600
        self._write(
            tmp_path,
            f"workspace/{self.slug}/output_old.json",
            {"consecutive_bans": 5, "last_url": "u", "last_status": 403},
            old,
        )
        state = {"job_id": job.id, "site_slug": self.slug}  # NO last_tested_at
        report = _report("")
        rat._inject_ban_abort_token(report, state, root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL not in report.get("crash_error", "")

    @pytest.mark.django_db
    def test_artifact_fresher_than_created_at_still_injected(
        self, tmp_path, monkeypatch
    ):
        """The fallback must not blind the pre-read: an artifact written
        AFTER this job's created_at (this run's trip) is still injected."""
        from scraper.models import ScrapeJob

        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        job = ScrapeJob.objects.create(url="https://preread-fresh2.example/")
        self._write(
            tmp_path,
            f"workspace/{self.slug}/output_new.json",
            {"consecutive_bans": 5, "last_url": "u", "last_status": 403},
            time.time(),
        )
        state = {"job_id": job.id, "site_slug": self.slug}  # NO last_tested_at
        report = _report("")
        rat._inject_ban_abort_token(report, state, root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL in report.get("crash_error", "")


# ── [wave-93 F6] router pass-with-flag dispatch + [F7] tester-side stamp ───


class TestRouterPassWithFlag:
    def _state(self, job_id=0):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        return {
            "job_id": job_id,
            "site_slug": "no-such-workspace-pass",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "scraper_analysis": {"strategy": "http_requests"},
            "test_report": _report(tok, extracted_items=3),
        }

    def test_pass_action_routes_field_confirmation_no_strategy_switch(self):
        """[F6] sentinel + rows > 0 → the classifier's PASS verdict shape:
        routes to field_confirmation (the clean-PASS destination) and never
        to the strategy ladder."""
        assert rat.route_after_testing(self._state()) == "field_confirmation"

    def test_pass_source_pin_sits_above_strategy_dispatch(self):
        src_path = os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        pass_at = src.find('if _action == "pass":')
        strat_at = src.find('if _action == "strategy":')
        assert pass_at != -1 and strat_at != -1
        assert pass_at < strat_at, "the pass arm must precede the strategy dispatch"

    @pytest.mark.django_db
    def test_pass_with_flag_stamps_job_row(self):
        """[F7] the tester pass-with-flag path persists the structured dict
        on the job row (wave-72 field_notes idiom — NO migration)."""
        from scraper.models import ScrapeJob

        ScrapeJob.objects.create(url="https://yeti.com/", site_folder="yeti-com")
        job_id = ScrapeJob.objects.latest("id").id
        state = self._state(job_id=job_id)
        assert rat.route_after_testing(state) == "field_confirmation"
        job = ScrapeJob.objects.get(pk=job_id)
        ba = (job.field_notes or {}).get("banned_abort")
        assert isinstance(ba, dict)
        assert ba.get("consecutive_bans") == 5
        assert ba.get("last_url") == "https://yeti.com/p/1"
        assert ba.get("rows_banked") == 3
        assert (job.notes or "").startswith("Partial harvest: blocked after")


# ── [wave-93 F1/F7] finalize ladder arm + structured flag ──────────────────

# Real-``_finalize_job`` harness, same shape as test_wave40_finalize_rescue:
# freeze the checkpoint read, stub the File Master client (the full-suite
# process shadows src.artifacts at collection — reload-and-pin, wave-40
# documents the trap), drive the REAL finalize end to end.


def _execution_step(job, minutes_ago=5):
    from django.utils import timezone
    from scraper.models import Step

    started = timezone.now() - timezone.timedelta(minutes=minutes_ago)
    return Step.objects.create(
        job=job,
        phase="execution",
        status=Step.STATUS_DONE,
        started_at=started,
        completed_at=started,
    )


def _freeze_state(monkeypatch, state):
    from types import SimpleNamespace

    from scraper import tasks

    class _FakeGraph:
        def get_state(self, config):
            return SimpleNamespace(values=state)

    class _FakeService:
        def __init__(self, *a, **kw):
            pass

        def build_graph(self):
            return _FakeGraph()

        @staticmethod
        def get_config(thread_id):
            return {"configurable": {"thread_id": thread_id}}

    monkeypatch.setattr(tasks, "LangGraphService", _FakeService)


def _fm(monkeypatch, keys, payloads):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "src.artifacts", Path(__file__).resolve().parents[1] / "src" / "artifacts.py"
    )
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setitem(sys.modules, "src.artifacts", real)
    import src as _src_pkg

    monkeypatch.setattr(_src_pkg, "artifacts", real, raising=False)
    monkeypatch.setattr(real, "list_keys", lambda prefix="": keys)
    monkeypatch.setattr(real, "read_text", lambda key: payloads.get(key, ""))
    monkeypatch.setattr(real, "exists", lambda key: key in payloads)
    monkeypatch.setattr(
        real, "write", lambda key, data: payloads.update({key: bytes(data)})
    )


class TestFinalizeBanAbortArm:
    """F1: an execution-lane trip must not convert a partial harvest into a
    bare FAILED. rows > 0 → COMPLETED with the structured flag; rows == 0 →
    FAILED with the sentinel in the diagnostic. Cancelled keeps precedence."""

    def _artifact(self, tmp_path: Path, rows: int) -> str:
        path = tmp_path / "output_run.json"
        path.write_text(
            json.dumps(
                {
                    "site": {"name": "t"},
                    "products": [{"title": f"p{i}", "price": "$1"} for i in range(rows)],
                    "metadata": {
                        "phase": "extraction",
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/9",
                            "last_status": 403,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        return str(path)

    def _ladder(self, final_state=None, **kw):
        from scraper.models import ScrapeJob
        from scraper.tasks import _final_status_ladder

        base = dict(
            already_terminal=False,
            was_cancelled=False,
            error_message="",
            output_file="",
            execution_started=True,
        )
        base.update(kw)
        status, diag = _final_status_ladder(final_state or {}, **base)
        # normalize the model's lowercase constants to readable names
        return (
            {
                ScrapeJob.STATUS_COMPLETED: "COMPLETED",
                ScrapeJob.STATUS_FAILED: "FAILED",
                ScrapeJob.STATUS_CANCELLED: "CANCELLED",
            }.get(status, status),
            diag,
        )

    def test_rows_banked_completes(self, tmp_path):
        ba = {"consecutive_bans": 5, "last_url": "u", "last_status": 403,
              "rows_banked": 2}
        status, diag = self._ladder(
            {"execution_status": "FAILED"},
            output_file=self._artifact(tmp_path, 2),
            banned_abort=ba,
        )
        assert status == "COMPLETED"
        assert diag == ""

    def test_zero_rows_fails_with_sentinel_diagnostic(self, tmp_path):
        ba = {"consecutive_bans": 5, "last_url": "u", "last_status": 403,
              "rows_banked": 0}
        status, diag = self._ladder(
            {"execution_status": "FAILED"},
            output_file=self._artifact(tmp_path, 0),
            banned_abort=ba,
        )
        assert status == "FAILED"
        assert constants.BAN_ABORT_SENTINEL in diag

    def test_cancelled_keeps_precedence(self, tmp_path):
        ba = {"consecutive_bans": 5, "last_url": "u", "last_status": 403,
              "rows_banked": 4}
        status, _diag = self._ladder(
            {"execution_status": "FAILED"},
            was_cancelled=True,
            output_file=self._artifact(tmp_path, 4),
            banned_abort=ba,
        )
        assert status == "CANCELLED"

    def test_without_banned_abort_byte_identical(self):
        """No banned_abort kwarg → the ladder is exactly the old ladder."""
        status, diag = self._ladder({"execution_status": "FAILED"})
        assert status == "FAILED" and diag == ""
        status2, diag2 = self._ladder(
            {"execution_status": "FAILED"}, output_file="/nonexistent/out.json"
        )
        assert status2 == "FAILED"

    def test_output_banned_abort_reader(self, tmp_path):
        from scraper.tasks import _output_banned_abort

        ba = _output_banned_abort(self._artifact(tmp_path, 3))
        assert ba is not None and ba["rows_banked"] == 3
        assert ba["consecutive_bans"] == 5
        assert _output_banned_abort(str(tmp_path / "missing.json")) is None
        bad = tmp_path / "bad.json"
        bad.write_text("{nope", encoding="utf-8")
        assert _output_banned_abort(str(bad)) is None
        clean = tmp_path / "clean.json"
        clean.write_text(
            json.dumps({"products": [], "metadata": {"phase": "extraction"}}),
            encoding="utf-8",
        )
        assert _output_banned_abort(str(clean)) is None

    # ── [wave-93 R-N1 P0] rows_banked counts SUBSTANTIVE rows ──────────────
    # The nav template appends _error_item dicts BEFORE the trip check and
    # the trip write is UNFILTERED — a trip artifact can be 100% junk rows.
    # The finalize arm reads rows_banked > 0 → COMPLETED, so a raw dict count
    # converts a zero-real-row trip into a false COMPLETED (the exact
    # false-success class wave-93 exists to prevent). rows_banked must use
    # the row-substantive predicate: a dict row is substantive iff it has a
    # truthy ``title`` — the field all three lanes' real extraction sets
    # carry; error rows carry remarks and no/empty title.

    def _error_item_artifact(self, tmp_path: Path, n: int) -> str:
        """The nav template's ACTUAL ``_error_item`` shape (templates/
        http_navigation_scraper.py:1492) — no ``title`` key at all."""
        path = tmp_path / "output_errors.json"
        path.write_text(
            json.dumps(
                {
                    "site": {"name": "t"},
                    "products": [
                        {
                            "url": f"https://yeti.com/p/{i}",
                            "src_url": "https://yeti.com/",
                            "status_code": 0,
                            "scraped_at": "2026-12-07T00:00:00+00:00",
                            "remarks": "Error: blocked (anti-bot wall)",
                        }
                        for i in range(n)
                    ],
                    "metadata": {
                        "phase": "extraction",
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/9",
                            "last_status": 403,
                            "recheck_attempted": True,
                            "recheck_ok": False,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        return str(path)

    def _uc_no_title_row(self, i: int) -> dict:
        """The UC template's no-title/block row shape (templates/
        undetected_chromedriver_scraper.py:409) — ``title`` present but ""."""
        return {
            "id": i,
            "title": "",
            "price": "",
            "availability": "",
            "original_price": "",
            "currency": "USD",
            "url": f"https://yeti.com/p/{i}",
            "src_url": "https://yeti.com/",
            "location": "",
            "status_code": 403,
            "scraped_at": "2026-12-07T00:00:00+00:00",
            "remarks": "Redirect/block on initial page load",
        }

    def test_pure_error_row_trip_artifact_fails_not_completes(self, tmp_path):
        """A trip artifact of ONLY _error_item rows reads rows_banked == 0
        and the finalize ladder returns FAILED (sentinel diagnostic) — never
        COMPLETED on junk."""
        from scraper.tasks import _output_banned_abort

        artifact = self._error_item_artifact(tmp_path, 5)
        ba = _output_banned_abort(artifact)
        assert ba is not None
        assert ba["rows_banked"] == 0
        status, diag = self._ladder(
            {"execution_status": "FAILED"},
            output_file=artifact,
            banned_abort=ba,
        )
        assert status == "FAILED"
        assert constants.BAN_ABORT_SENTINEL in diag

    def test_mixed_trip_artifact_counts_substantive_rows(self, tmp_path):
        """2 real rows (titles) + 3 nav-template error rows → rows_banked == 2."""
        from scraper.tasks import _output_banned_abort

        path = tmp_path / "output_mixed.json"
        rows: list[dict] = [{"title": f"p{i}", "price": "$1"} for i in range(2)]
        rows += [
            {
                "url": f"https://yeti.com/p/e{i}",
                "src_url": "https://yeti.com/",
                "status_code": 0,
                "scraped_at": "2026-12-07T00:00:00+00:00",
                "remarks": "Error: 404 not found",
            }
            for i in range(3)
        ]
        path.write_text(
            json.dumps(
                {
                    "site": {"name": "t"},
                    "products": rows,
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/9",
                            "last_status": 403,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        ba = _output_banned_abort(str(path))
        assert ba is not None and ba["rows_banked"] == 2

    def test_uc_no_title_block_rows_are_not_substantive(self, tmp_path):
        """UC lane's no-title/block rows (title "") are excluded by the same
        predicate; a trip artifact of only those fails, not completes."""
        from scraper.tasks import _output_banned_abort

        path = tmp_path / "output_uc.json"
        path.write_text(
            json.dumps(
                {
                    "site": {"name": "t"},
                    "products": [self._uc_no_title_row(i) for i in range(4)],
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/9",
                            "last_status": 403,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        ba = _output_banned_abort(str(path))
        assert ba is not None and ba["rows_banked"] == 0
        status, diag = self._ladder(
            {"execution_status": "FAILED"},
            output_file=str(path),
            banned_abort=ba,
        )
        assert status == "FAILED"
        assert constants.BAN_ABORT_SENTINEL in diag

    @pytest.mark.django_db
    def test_apply_flag_writes_notes_and_field_notes(self):
        """[F7] wave-72 flag-channel precedent: the structured dict rides
        field_notes (JSONField) + a leading notes line; idempotent."""
        from scraper.models import ScrapeJob
        from scraper.tasks import _apply_banned_abort_flag

        job = ScrapeJob.objects.create(
            url="https://yeti.com/", site_folder="yeti-com", notes="prior note"
        )
        ba = {"consecutive_bans": 5, "last_url": "https://yeti.com/p/9",
              "last_status": 403, "rows_banked": 7}
        _apply_banned_abort_flag(job, ba)
        job.refresh_from_db()
        assert (job.notes or "").startswith("Partial harvest: blocked after 5")
        assert "prior note" in job.notes
        assert job.field_notes["banned_abort"]["rows_banked"] == 7
        # idempotent: no duplicate leading line
        _apply_banned_abort_flag(job, ba)
        job.refresh_from_db()
        assert job.notes.count("Partial harvest: blocked after") == 1

    # ── [wave-93 round-2 R-N8] the stamp is gated on a status CHANGE ───────
    # tasks.py stamped the flag unconditionally — including when the ladder
    # did NOT change the job's status (already-terminal rows re-touched by a
    # finalize), so a row that did not transition this finalize still grew a
    # partial-harvest flag. The stamp belongs to the TRANSITION.

    def _trip_job(self, tmp_path, status, rows):
        from django.utils import timezone
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://rn8-gate.example/",
            status=status,
            started_at=timezone.now() - timezone.timedelta(minutes=20),
        )
        _execution_step(job)
        path = tmp_path / "output_trip.json"
        path.write_text(
            json.dumps(
                {
                    "site": {"name": "t"},
                    # core-complete rows so the wave-55 disclosure gates stay
                    # quiet and the test reads the stamp gate, not the gates
                    "products": [
                        {
                            "title": f"p{i}",
                            "price": 1,
                            "currency": "USD",
                            "availability": "in stock",
                            "url": f"https://rn8-gate.example/p/{i}",
                            "src_url": "https://rn8-gate.example/",
                        }
                        for i in range(rows)
                    ],
                    "metadata": {
                        "phase": "extraction",
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://rn8-gate.example/p/9",
                            "last_status": 403,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        # the run's output reaches the job via the checkpoint state sync
        # (tasks.py: `job.output_file = final_state.get("output_file", ...)`)
        return job, str(path)

    @pytest.mark.django_db
    def test_no_flag_stamp_when_ladder_keeps_terminal_status(
        self, monkeypatch, tmp_path
    ):
        """Already-terminal (COMPLETED) and the ladder returns COMPLETED
        again → NO notes/field_notes stamp this finalize (nothing
        transitioned)."""
        from django.conf import settings
        from scraper import tasks
        from scraper.models import ScrapeJob

        job, artifact = self._trip_job(tmp_path, ScrapeJob.STATUS_COMPLETED, 3)
        _fm(monkeypatch, [], {})
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        _freeze_state(
            monkeypatch,
            {"execution_status": "FAILED", "output_file": artifact},
        )
        tasks._finalize_job(job)
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_COMPLETED
        assert "Partial harvest: blocked after" not in (job.notes or ""), (
            "R-N8: a finalize that did not change the status must not stamp "
            "the partial-harvest flag"
        )
        assert "banned_abort" not in (job.field_notes or {})

    @pytest.mark.django_db
    def test_flag_stamps_when_status_changes(self, monkeypatch, tmp_path):
        """A status-changing finalize (RUNNING → COMPLETED via the rows>0
        arm) still lands the stamp."""
        from django.conf import settings
        from scraper import tasks
        from scraper.models import ScrapeJob

        job, artifact = self._trip_job(tmp_path, ScrapeJob.STATUS_RUNNING, 3)
        _fm(monkeypatch, [], {})
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        _freeze_state(
            monkeypatch,
            {"execution_status": "FAILED", "output_file": artifact},
        )
        tasks._finalize_job(job)
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_COMPLETED
        assert (job.notes or "").startswith("Partial harvest: blocked after"), (
            "R-N8: a status-changing finalize stamps the partial flag"
        )
        assert "banned_abort" in (job.field_notes or {})


# ── [wave-93 round-2 R-N7] the wave-19 scrub exempts the BAN-ABORT sentinel ─


class TestFinalizeSentinelScrubExempt:
    """The wave-19 COMPLETED-finalize scrub (``job.error_message = ""``)
    erased the BAN-ABORT sentinel the F1 partial-harvest record relies on:
    a trip with rows banked completes, and the sentinel in error_message is
    the durable WHY (ops + any later rerun-triage read it). DECIDED: exempt
    the sentinel — the scrub keeps it. A plain stale note still scrubs."""

    def _finalize(self, monkeypatch, tmp_path, error_message):
        from django.conf import settings
        from django.utils import timezone
        from scraper import tasks
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://sentinel-scrub.example/",
            status=ScrapeJob.STATUS_RUNNING,
            started_at=timezone.now() - timezone.timedelta(minutes=20),
            error_message=error_message,
        )
        _execution_step(job)
        path = tmp_path / "output_trip.json"
        path.write_text(
            json.dumps(
                {
                    "site": {"name": "t"},
                    # core-complete rows so the wave-55 disclosure gates stay
                    # quiet and the test reads the scrub, not the gates
                    "products": [
                        {
                            "title": "p0",
                            "price": 1,
                            "currency": "USD",
                            "availability": "in stock",
                            "url": "https://sentinel-scrub.example/p/0",
                            "src_url": "https://sentinel-scrub.example/",
                        }
                    ],
                    "metadata": {
                        "phase": "extraction",
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://sentinel-scrub.example/p/9",
                            "last_status": 403,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        _fm(monkeypatch, [], {})
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        # NO "error_message" key in the checkpoint: the state sync keeps the
        # job's preset message (tasks.py:4608 `.get(key, default)`).
        _freeze_state(
            monkeypatch,
            {"execution_status": "FAILED", "output_file": str(path)},
        )
        tasks._finalize_job(job)
        job.refresh_from_db()
        return job

    @pytest.mark.django_db
    def test_completed_finalize_keeps_ban_abort_sentinel(self, monkeypatch, tmp_path):
        """THE R-N7 case: COMPLETED finalize with a sentinel error_message →
        the sentinel survives the wave-19 scrub."""
        from scraper.models import ScrapeJob

        tok = constants.ban_abort_token(5, "https://sentinel-scrub.example/p/9")
        job = self._finalize(monkeypatch, tmp_path, tok)
        assert job.status == ScrapeJob.STATUS_COMPLETED
        assert constants.BAN_ABORT_SENTINEL in (job.error_message or ""), (
            "R-N7: the ban-abort sentinel is the durable partial-harvest "
            "diagnostic — the COMPLETED scrub must exempt it"
        )

    @pytest.mark.django_db
    def test_plain_stale_error_still_scrubbed(self, monkeypatch, tmp_path):
        """The wave-19 behavior stands for everything else: a plain stale
        note on a productive finalize is still cleared."""
        from scraper.models import ScrapeJob

        job = self._finalize(monkeypatch, tmp_path, "analysis not found in workspace")
        assert job.status == ScrapeJob.STATUS_COMPLETED
        assert "analysis not found in workspace" not in (job.error_message or ""), (
            "wave-19 stands: the plain stale note is still scrubbed"
        )


# ── [wave-93 E] browser-lane sentinel wiring ───────────────────────────────


class TestBrowserLaneStamp:
    def test_stamp_on_result_appends_token(self, tmp_path):
        from agents.nodes.run_execution import _stamp_banned_abort_on_result

        out = tmp_path / "output_1.json"
        out.write_text(
            json.dumps(
                {
                    "products": [{"title": "p"}],
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/1",
                            "last_status": 429,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = {
            "execution_status": "FAILED",
            "partial_harvest": True,
            "output_file": str(out),
            "error_message": "Scraper exited with code 2. boom",
        }
        stamped = _stamp_banned_abort_on_result(dict(result), str(out))
        assert constants.BAN_ABORT_SENTINEL in stamped["error_message"]
        assert stamped["error_message"].startswith("Scraper exited with code 2")

    def test_stamp_on_result_without_metadata_byte_identical(self, tmp_path):
        from agents.nodes.run_execution import _stamp_banned_abort_on_result

        clean = tmp_path / "clean.json"
        clean.write_text(json.dumps({"products": [], "metadata": {}}), encoding="utf-8")
        result = {"execution_status": "SUCCESS", "output_file": str(clean)}
        before = json.dumps(result, sort_keys=True)
        after = json.dumps(_stamp_banned_abort_on_result(result, str(clean)), sort_keys=True)
        assert before == after

    def test_browser_lane_calls_stamp_in_source(self):
        """[E] the browser lane's result paths call the stamp (salvage + the
        normal-result return)."""
        src_path = os.path.join(ROOT, "webapp", "agents", "nodes", "run_execution.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        assert src.count("return _stamp_banned_abort_on_result(") >= 2, (
            "browser-lane salvage AND normal-result paths must stamp"
        )


# ── [wave-93 D] producers pass last_status through the token ───────────────


class TestLastStatusPassthrough:
    def test_shell_tools_content_token_carries_last_status(self):
        from agents.tools.shell_tools import _ban_abort_token_from_content

        tok = _ban_abort_token_from_content(
            json.dumps(
                {
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/1",
                            "last_status": 429,
                        }
                    }
                }
            )
        )
        assert "last_status=429" in tok
        assert constants.BAN_ABORT_SENTINEL in tok

    def test_run_execution_stamp_token_carries_last_status(self, tmp_path):
        from agents.nodes.run_execution import _banned_abort_stamp_token

        out = tmp_path / "output_1.json"
        out.write_text(
            json.dumps(
                {
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/1",
                            "last_status": 429,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        assert "last_status=429" in _banned_abort_stamp_token(str(out))


# ── template source pins (plan §2c RED anti-drift) ─────────────────────────

TEMPLATES = os.path.join(ROOT, "templates")

FORBIDDEN_UC_TOKENS = ("zipfile", "tempfile", "extension_zip")


def _template_src(name: str) -> str:
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
        return fh.read()


class TestTemplateBanBreakerPins:
    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_imports_ban_guard(self, name):
        src = _template_src(name)
        assert "from src.ban_guard import" in src, name

    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_constructs_breaker_in_phase2(self, name):
        src = _template_src(name)
        assert "BanBreaker(" in src, name

    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_writes_banned_abort_metadata(self, name):
        src = _template_src(name)
        assert "banned_abort" in src, name

    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_aborts_with_clean_exit_two(self, name):
        src = _template_src(name)
        assert "sys.exit(2)" in src, name
        assert "consecutive bans" in src, name

    def test_uc_template_wires_classify_and_block_verdict(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        assert "classify_ban(" in src
        assert "DETECT_BLOCK_JS" in src  # block verdict source survives

    def test_uc_template_dead_threshold_removed(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        assert "BLOCK_RESET_THRESHOLD" not in src, (
            "the dead constant must be removed — the breaker replaces it"
        )

    def test_uc_template_keeps_wave91_forbidden_tokens_out(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        for token in FORBIDDEN_UC_TOKENS:
            assert token not in src, token

    def test_templates_stay_syntactically_valid(self):
        for name in (
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ):
            ast.parse(_template_src(name))

    def test_requests_template_classifies_body_and_status(self):
        src = _template_src("requests_scraper.py")
        assert "classify_ban(" in src

    def test_nav_template_throttled_is_one_ban_event(self):
        """[wave-93 F2] the nav lane classifies through decide_ban_verdict
        now (EXTRACT-FIRST) — the 429-exhaustion-as-one-ban-event wiring
        ("throttled") is unchanged."""
        src = _template_src("http_navigation_scraper.py")
        assert "decide_ban_verdict(" in src
        assert "throttled" in src


# ── [reviews-2/3 N4] explicit neutral classes: reset vs NO-reset ───────────


class TestNeutralClasses:
    """[N4] "None = transport refused" must NOT reset: a benign response is
    what proves the identity is alive, so Phase 4's catch-all
    ``observe_neutral`` reset is split into two explicit methods —
    ``observe_neutral_reset`` (genuine 404/410 / genuine 200-with-content)
    and ``observe_neutral_no_reset`` (transport-refused, bare 403, 5xx).
    ``observe_neutral`` stays as a safe alias for NO-reset."""

    def test_neutral_reset_resets_counter(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=2)
        br.observe_ban()
        br.observe_neutral_reset()
        assert br.bans == 0 and not br.tripped

    def test_neutral_no_reset_keeps_counter(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban()
        br.observe_neutral_no_reset()
        assert br.bans == 1 and not br.tripped

    def test_observe_neutral_alias_is_no_reset(self):
        """The stale-caller alias: ``observe_neutral`` == NO-reset (docstring
        says which) — a wall of unproven neutrals can never launder bans."""
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban()
        br.observe_neutral()
        assert br.bans == 1
        br.observe_neutral()
        assert br.bans == 1

    def test_transport_noise_between_bans_still_trips(self):
        """[N4] THE fix shape: (ban, None-no-reset, ban, None-no-reset,
        ban x5) — transport noise between bans no longer resets, so the
        walled-identity crawl TRIPS within N."""
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban(status=403)
        br.observe_neutral_no_reset()  # transport refused
        br.observe_ban(status=403)
        br.observe_neutral_no_reset()  # transport refused
        for _ in range(5):
            assert not br.tripped or True
            br.observe_ban(status=403)
        assert br.tripped

    def test_404_reset_shape_does_not_trip(self):
        """[N4] (ban, 404-reset, ban x4): the benign 404 still resets, so the
        counter never reaches 5."""
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban(status=403)
        br.observe_neutral_reset()  # genuine 404
        for _ in range(4):
            br.observe_ban(status=403)
        assert not br.tripped
        assert br.bans == 4

    def test_bare_403_is_no_reset_neutral(self):
        """[N4] bare 403 (the delisted class) = neutral-NO-reset: it neither
        increments nor resets."""
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban()
        br.observe_ban()
        br.observe_neutral_no_reset()  # bare 403
        assert br.bans == 2


# ── [reviews-2/3 N1] the requests lane is breaker-blind ────────────────────


class TestFetchEvidenceVerdict:
    """[N1] ``decide_fetch_evidence_verdict`` — the None/SoftBlock ->
    breaker-verdict mapping the requests template calls when fetch_page
    collapses a wall to a falsy return. Verdicts:
    ``"success" | "ban" | "neutral_reset" | "neutral"``."""

    def test_helper_exists_with_documented_verdicts(self):
        _require_ban_guard()
        assert callable(ban_guard.decide_fetch_evidence_verdict)

    def test_genuine_soup_is_success(self):
        _require_ban_guard()
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {"last_status": 200, "ban_detected": False, "soft_block": False},
                soup=object(),
                status=200,
            )
            == "success"
        )

    def test_no_evidence_at_all_is_neutral(self):
        """Stale/adapted draft without the closure attribute: unproven ->
        neutral (no reset), never a ban, never a reset."""
        _require_ban_guard()
        assert ban_guard.decide_fetch_evidence_verdict(None) == "neutral"
        assert ban_guard.decide_fetch_evidence_verdict({}) == "neutral"

    def test_ban_flag_without_body_is_the_wall_signal(self):
        """[N1] the 403-ladder-exhaust shape: evidence
        {last_status: 403, ban_detected: True} and no body — the flag ALONE
        is the wall signal -> "ban"."""
        _require_ban_guard()
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {"last_status": 403, "ban_detected": True, "soft_block": False}
            )
            == "ban"
        )
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {"last_status": 429, "ban_detected": True, "soft_block": False}
            )
            == "ban"
        )

    def test_ban_flag_with_marker_body_bans(self):
        """[N1] a carried body refines through classify_ban: 403 + px marker
        body -> ban (the job-2425 PX-wall shape)."""
        _require_ban_guard()
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {
                    "last_status": 403,
                    "ban_detected": True,
                    "soft_block": False,
                    "body": "<html>px-captcha</html>",
                }
            )
            == "ban"
        )

    def test_ban_flag_with_bare_403_body_is_not_a_ban(self):
        """[N1 x B parity] the delisted-PDP catalog: is_banned fires on bare
        403s under the default ban_status_codes, so the evidence carries a
        MARKER-LESS body — classify_ban(403, bare body) is False -> NOT a
        ban; falls to the status classes -> neutral (no reset)."""
        _require_ban_guard()
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {
                    "last_status": 403,
                    "ban_detected": True,
                    "soft_block": False,
                    "body": "<html><body>Product unavailable</body></html>",
                }
            )
            == "neutral"
        )

    def test_soft_block_with_markers_bans(self):
        _require_ban_guard()
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {"last_status": 200, "ban_detected": True, "soft_block": True}
            )
            == "ban"
        )

    def test_soft_block_without_markers_is_unproven_neutral(self):
        """A 200 whose body was structurally challenge-shaped but carried no
        marker (under_min_bytes / json stub): NOT proven benign — never
        resets."""
        _require_ban_guard()
        assert (
            ban_guard.decide_fetch_evidence_verdict(
                {"last_status": 200, "ban_detected": False, "soft_block": True}
            )
            == "neutral"
        )

    def test_404_and_410_are_benign_reset(self):
        """[N4] None-return whose last completed attempt answered 404/410 ->
        benign-neutral (RESET)."""
        _require_ban_guard()
        for status in (404, 410):
            assert (
                ban_guard.decide_fetch_evidence_verdict(
                    {"last_status": status, "ban_detected": False, "soft_block": False}
                )
                == "neutral_reset"
            ), status

    def test_transport_noise_and_5xx_are_no_reset_neutral(self):
        """[N4] None/transport-refused, bare 403-without-flag, 5xx ->
        neutral (NO reset)."""
        _require_ban_guard()
        for evidence in (
            {"last_status": None, "ban_detected": False, "soft_block": False},
            {"last_status": 0, "ban_detected": False, "soft_block": False},
            {"last_status": 403, "ban_detected": False, "soft_block": False},
            {"last_status": 503, "ban_detected": False, "soft_block": False},
            {"last_status": 500, "ban_detected": False, "soft_block": False},
        ):
            assert (
                ban_guard.decide_fetch_evidence_verdict(evidence) == "neutral"
            ), evidence

    def test_behavioral_403_ladder_exhaust_sequence_trips(self):
        """[N1] THE job-2425 shape, constructed: a fetch SEQUENCE whose
        closure evidence carries ban_detected=True + last_status=403 (the
        403 ladder exhausted) feeds the breaker and TRIPS within N. In the
        pre-N1 lane every one of these fetches returned None and reset."""
        _require_ban_guard()

        def _fake_fetch_page(url, min_tier=0):
            # the stub mirrors the post-fix closure contract
            _fake_fetch_page.last_fetch_evidence = {
                "last_status": 403,
                "ban_detected": True,
                "soft_block": False,
            }
            return None  # the ladder exhausted -> falsy, exactly like prod

        _fake_fetch_page.last_fetch_evidence = None
        breaker = ban_guard.BanBreaker(limit=5)
        for i in range(5):
            result = _fake_fetch_page(f"https://yeti.com/p/{i}")
            verdict = ban_guard.decide_fetch_evidence_verdict(
                getattr(_fake_fetch_page, "last_fetch_evidence", None), result, 0
            )
            if verdict == "ban":
                breaker.observe_ban(status=403)
            elif verdict == "neutral_reset":
                breaker.observe_neutral_reset()
            else:
                breaker.observe_neutral_no_reset()
        assert breaker.tripped, (
            "a 403-ladder-exhausted fetch sequence must trip the breaker "
            "within N=5 (the job-2425 PX-wall shape is now detectable in "
            "the exact lane it ran)"
        )
        assert breaker.bans == 5

    def test_behavioral_interleaved_transport_noise_still_trips(self):
        """[N1 x N4] bans observed through evidence interleaved with
        transport-noise Nones (no reset) STILL trip within N."""
        _require_ban_guard()
        breaker = ban_guard.BanBreaker(limit=5)
        sequence = [
            {"last_status": 403, "ban_detected": True, "soft_block": False},
            {"last_status": None, "ban_detected": False, "soft_block": False},
            {"last_status": 403, "ban_detected": True, "soft_block": False},
            {"last_status": None, "ban_detected": False, "soft_block": False},
            {"last_status": 403, "ban_detected": True, "soft_block": False},
            {"last_status": 403, "ban_detected": True, "soft_block": False},
            {"last_status": 403, "ban_detected": True, "soft_block": False},
        ]
        for evidence in sequence:
            verdict = ban_guard.decide_fetch_evidence_verdict(evidence, None, 0)
            if verdict == "ban":
                breaker.observe_ban(status=evidence.get("last_status") or 0)
            elif verdict == "neutral_reset":
                breaker.observe_neutral_reset()
            else:
                breaker.observe_neutral_no_reset()
        assert breaker.tripped

    def test_behavioral_genuine_sequence_never_trips(self):
        """The healthy crawl: content pages and benign 404s — never trips."""
        _require_ban_guard()
        breaker = ban_guard.BanBreaker(limit=5)
        for i in range(12):
            if i % 4 == 3:
                evidence = {"last_status": 404, "ban_detected": False, "soft_block": False}
                result = None
            else:
                evidence = {"last_status": 200, "ban_detected": False, "soft_block": False}
                result = object()  # a soup
            verdict = ban_guard.decide_fetch_evidence_verdict(
                evidence, result, evidence["last_status"]
            )
            if verdict == "success":
                breaker.observe_success()
            elif verdict == "neutral_reset":
                breaker.observe_neutral_reset()
            else:
                breaker.observe_neutral_no_reset()
        assert not breaker.tripped


class TestRequestsEvidenceWiring:
    """[N1] the requests template must read the closure's evidence attribute
    and feed the breaker through ``decide_fetch_evidence_verdict`` — the
    wiring pin (behavior covered by the helper tests above)."""

    def test_requests_template_reads_evidence_attribute(self):
        src = _template_src("requests_scraper.py")
        assert 'getattr(fetch_page, "last_fetch_evidence"' in src, (
            "the requests lane must read fetch_page.last_fetch_evidence "
            "whenever the fetch returns None/SoftBlock"
        )

    def test_requests_template_calls_the_verdict_helper(self):
        src = _template_src("requests_scraper.py")
        assert "decide_fetch_evidence_verdict(" in src
        assert "from src.ban_guard import" in src
        # the helper must be imported from src.ban_guard (the import statement
        # may be parenthesized/multi-line — scan its block)
        import_block = src.split("from src.ban_guard import", 1)[1].split(")", 1)[0]
        assert "decide_fetch_evidence_verdict" in import_block, (
            "the helper must be imported from src.ban_guard"
        )

    def test_requests_template_feeds_both_neutral_classes(self):
        src = _template_src("requests_scraper.py")
        assert "observe_neutral_reset(" in src
        assert "observe_neutral_no_reset(" in src

    def test_nav_template_feeds_both_neutral_classes(self):
        src = _template_src("http_navigation_scraper.py")
        assert "observe_neutral_reset(" in src
        assert "observe_neutral_no_reset(" in src
        assert "neutral_reset" in src, "the 404 branch must stamp the reset class"

    def test_uc_template_feeds_both_neutral_classes(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        assert "observe_neutral_reset(" in src
        assert "observe_neutral_no_reset(" in src


# ── [reviews-2/3 N2] H1-carrying walls read as success (UC lane) ───────────


def _fixture_probe_page() -> str:
    """The repo's OWN Akamai wall fixture (497B, <h1>Access Denied</h1>),
    copied from the repo-root probe_page.html into tests/fixtures/wave93/."""
    path = os.path.join(ROOT, "tests", "fixtures", "wave93", "probe_page.html")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class TestChallengeTitleArm:
    """[N2] UC title = JSON-LD OR first <h1> — an Akamai page whose
    ``<h1>Access Denied</h1>`` becomes the extracted title read as SUCCESS
    (breaker RESET) because extraction success suppressed every arm. The
    strong-marker arm now runs even when a title extracted, and a NEW title-
    vocabulary arm catches exactly the h1-fallback walls. Extraction success
    suppresses ONLY the generic small-page arm."""

    def test_challenge_titles_set_exists_and_is_tight(self):
        _require_ban_guard()
        titles = set(ban_guard.CHALLENGE_TITLES)
        assert titles == {
            "access denied",
            "just a moment",
            "please wait",
            "checking your browser",
            "attention required",
        }

    def test_title_vocabulary_matches_after_strip_and_case(self):
        _require_ban_guard()
        assert ban_guard.title_is_challenge_vocabulary("Access Denied") is True
        assert ban_guard.title_is_challenge_vocabulary("  access denied  ") is True
        assert ban_guard.title_is_challenge_vocabulary("Just a moment...") is True
        assert ban_guard.title_is_challenge_vocabulary("Please Wait") is True
        assert ban_guard.title_is_challenge_vocabulary("Checking Your Browser") is True
        assert ban_guard.title_is_challenge_vocabulary("ATTENTION REQUIRED") is True
        # empty / real titles / compound titles are NOT vocabulary
        assert ban_guard.title_is_challenge_vocabulary("") is False
        assert ban_guard.title_is_challenge_vocabulary(None) is False
        assert (
            ban_guard.title_is_challenge_vocabulary("Yeti Camino 35 Carryall")
            is False
        )
        assert (
            ban_guard.title_is_challenge_vocabulary("Access Denied | Privacy Policy")
            is False
        ), "compound titles stay outside the tight set"
        assert (
            ban_guard.title_is_challenge_vocabulary("Denied Access to Members")
            is False
        )

    def test_h1_fallback_wall_is_a_ban_despite_the_title(self):
        """THE N2 shape on the repo's own fixture: the Akamai 497B page
        extracts "Access Denied" through the h1 fallback — the decision must
        be BAN, not the success it reads as today."""
        _require_ban_guard()
        body = _fixture_probe_page()
        assert "<h1>Access Denied</h1>" in body
        assert ban_guard.decide_ban_verdict("Access Denied", 200, body) == "ban"
        # the UC lane's loop-side guard catches it from the title alone
        assert ban_guard.title_is_challenge_vocabulary("Access Denied") is True

    def test_strong_marker_in_body_bans_even_with_a_title(self):
        """[N2] decision arm 1: a strong (vendor/tech) marker ANYWHERE in the
        body bans even when a title extracted."""
        _require_ban_guard()
        body = (
            "<html><head><title>Shop</title></head>"
            "<body><h1>Shop</h1><div id=\"px-captcha\"></div></body></html>"
        )
        assert ban_guard.decide_ban_verdict("Shop", 200, body) == "ban"
        assert ban_guard.decide_ban_verdict("Yeti Camino 35", 200, body) == "ban"

    def test_generic_arm_suppressed_when_title_extracted(self):
        """[N2] extraction success suppresses ONLY the generic small-page
        arm: a title-bearing page carrying 'captcha' in prose is a SUCCESS."""
        _require_ban_guard()
        body = "<html><body><h1>Radio</h1><p>Do not use the word captcha as a password.</p></body></html>"
        assert ban_guard.decide_ban_verdict("Radio", 200, body) == "success"
        # the SAME body without a title is the small-page wall shape
        assert ban_guard.decide_ban_verdict("", 200, body) == "ban"

    def test_real_product_page_with_press_hold_prose_is_success(self):
        """[N2] F3 regression pin, the exact acceptance shape: a real
        product page (title "Yeti Camino 35 Carryall") whose instructions
        carry "press and hold" prose is NOT a ban — the strong set has no
        prose tokens and the generic arm is suppressed by content."""
        _require_ban_guard()
        body = (
            "<html><head><title>Camino 35 Carryall</title></head>"
            "<body><h1>Yeti Camino 35 Carryall</h1>"
            "<p>To close the latches, press and hold both buttons for 2 seconds.</p>"
            "<p>Care instructions: do not use the word captcha-labeled cleaner.</p>"
            + ("Product spec line. " * 3000)
            + "</body></html>"
        )
        assert (
            ban_guard.decide_ban_verdict(
                "Yeti Camino 35 Carryall", 200, body
            )
            == "success"
        )

    def test_empty_title_classification_unchanged(self):
        """[N2] with no title the decision falls through to classify_ban as
        before — the small interstitial is still a ban."""
        _require_ban_guard()
        assert ban_guard.decide_ban_verdict("", 200, "<html><body>Access Denied</body></html>") == "ban"
        assert ban_guard.decide_ban_verdict("", 404, "<html>not found</html>") == "neutral"
        assert ban_guard.decide_ban_verdict("", 503, "") == "neutral"

    def test_uc_template_routes_titles_through_the_decision(self):
        """[N2] the UC lane must classify title-bearing pages too: the
        in-session extractor routes the verdict through decide_ban_verdict,
        and the main loop guards the success arm with the title vocabulary."""
        src = _template_src("undetected_chromedriver_scraper.py")
        assert "decide_ban_verdict(" in src
        assert "title_is_challenge_vocabulary(" in src
        body = _top_level_function_src(src, "scrape_product_per_session")
        assert "decide_ban_verdict(" in body, (
            "the UC in-session extractor must run the ban decision for "
            "title-bearing pages (the h1-fallback wall shape)"
        )


# ── [reviews-2/3 N3] non-PX vendor walls in the strong set ─────────────────


class TestVendorMarkers:
    """[N3] vendor/tech tokens added to the strong (anywhere) set: cf-chl,
    cf-browser-verification, "just a moment", "checking your browser",
    datadome, kasada."""

    @pytest.mark.parametrize(
        "marker",
        [
            "cf-chl",
            "cf-browser-verification",
            "just a moment",
            "checking your browser",
            "datadome",
            "kasada",
        ],
    )
    def test_vendor_marker_bans_on_a_large_cloudflare_shell(self, marker):
        """A Cloudflare-class 150KB shell carrying the token is a wall — the
        strong arm runs anywhere, whatever the page size."""
        _require_ban_guard()
        filler = "window.__CF$cv$=" + "x" * 150_000
        body = f"<html><head><script>{filler}</script></head><body>{marker}</body></html>"
        assert len(body) > ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is True, marker
        assert ban_guard.decide_ban_verdict("", 200, body) == "ban"

    def test_datadome_interstitial_is_a_ban(self):
        _require_ban_guard()
        body = (
            "<html><head><title>DataDome CAPTCHA</title></head>"
            "<body>Checking your browser before accessing. datadome</body></html>"
        )
        assert ban_guard.classify_ban(200, body) is True
        assert ban_guard.decide_ban_verdict("", 200, body) == "ban"

    def test_prose_demotion_pins_stay_green_alongside_vendors(self):
        """[N3 x F3] the demoted prose phrases remain NOT-a-ban on large
        pages even with the vendor additions."""
        _require_ban_guard()
        filler = "Real product content. " * 3000
        for phrase in ("Access Denied", "Unusual Traffic", "Are You a Robot"):
            body = f"<html><body>{filler}{phrase}</body></html>"
            assert len(body) > ban_guard.SMALL_PAGE_BYTES
            assert ban_guard.classify_ban(200, body) is False, phrase


# ── [wave-93 F2/A] template order + recheck wiring pins ────────────────────


def _top_level_function_src(src: str, name: str) -> str:
    """Source text of a top-level function (ast-scoped so the order
    assertions below cannot be satisfied by a comment elsewhere)."""
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            start = node.lineno - 1
            end = node.end_lineno
            return "".join(lines[start:end])
    raise AssertionError(f"top-level function {name} not found")


class TestTemplateExtractFirstOrder:
    """[wave-93 F2] EXTRACT-FIRST: classify must run only AFTER extraction
    came up empty — a 200 content page that extracts a perfect row is a
    SUCCESS (breaker reset) even if the body carries a prose marker."""

    def test_nav_extract_item_extraction_precedes_classify(self):
        src = _template_src("http_navigation_scraper.py")
        body = _top_level_function_src(src, "_extract_item")
        assert "decide_ban_verdict(" in body, (
            "the nav lane must route the verdict through ban_guard's "
            "EXTRACT-FIRST decision helper"
        )
        extract_at = body.find('item: dict = {')
        decide_at = body.find("decide_ban_verdict(")
        assert extract_at != -1 and decide_at != -1
        assert extract_at < decide_at, (
            "F2: _extract_item must build/extract the item BEFORE the "
            "ban classification runs"
        )
        # the decision helper owns the classify call — no direct classify_ban
        # call left in the nav extraction path (no pre-extraction verdict)
        assert "classify_ban(" not in body, (
            "F2: classify_ban must be owned by decide_ban_verdict in the nav lane"
        )

    def test_nav_content_bearing_is_success_regardless_of_markers(self):
        src = _template_src("http_navigation_scraper.py")
        body = _top_level_function_src(src, "_extract_item")
        assert '"success" if item.get("title")' in body or (
            'item.get("title")' in body and '"success"' in body
        ), "a title-bearing extraction must map to the success verdict"

    def test_uc_session_extraction_precedes_block_classify(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        body = _top_level_function_src(src, "scrape_product_per_session")
        extract_at = body.find("EXTRACT_PRODUCT_JS")
        block_at = body.find("DETECT_BLOCK_JS")
        classify_at = body.find("classify_ban(")
        assert extract_at != -1 and block_at != -1 and classify_at != -1
        assert extract_at < block_at, (
            "F2: the UC lane must extract BEFORE the DETECT_BLOCK_JS verdict"
        )
        assert block_at < classify_at or classify_at == -1 or block_at < extract_at
        assert extract_at < classify_at, (
            "F2: the UC lane must extract BEFORE classify_ban runs"
        )
        # block classification only reachable from the no-title branch
        notitle_at = body.find("if not product.title:")
        assert notitle_at != -1 and notitle_at < block_at, (
            "F2: the block/classify verdict must sit inside the extraction-"
            "empty (no title) branch"
        )

    def test_requests_lane_stays_extract_first(self):
        """[wave-93 F2] the requests template is the CORRECT pattern — pin it
        so no refactor regresses the ordering (classify on title-miss only).
        Scoped to the loop's feed arm (``elif classify_ban(``) so the recheck
        closure's own classify call cannot satisfy the pin."""
        src = _template_src("requests_scraper.py")
        title_at = src.find('if product.get("title"):')
        classify_at = src.find("elif classify_ban(")
        assert title_at != -1 and classify_at != -1
        assert title_at < classify_at, (
            "requests must observe_success on title BEFORE classify_ban"
        )


class TestTemplateRecheckWiring:
    """[wave-93 A] trip point: cooldown + ONE re-fetch, reset-on-success,
    abort-on-fail — wired in ALL THREE lanes."""

    @pytest.mark.parametrize(
        "name,fetch_hint",
        [
            ("undetected_chromedriver_scraper.py", "scrape_product_per_session"),
            ("requests_scraper.py", "fetch_page"),
            ("http_navigation_scraper.py", "_extract_item_safe"),
        ],
    )
    def test_recheck_wired_at_trip_point(self, name, fetch_hint):
        src = _template_src(name)
        # the UC template writes em-dashes as — escapes in main() —
        # normalize so the message pin is encoding-style agnostic
        src = src.replace("\\u2014", "—")
        assert "attempt_recheck(" in src, f"{name}: recheck call missing"
        assert "ban breaker: recheck OK after cooldown — continuing" in src, name
        # the lane recheck closure re-fetches with the lane's own fetch
        closure_at = src.find("def _ban_recheck_content(")
        assert closure_at != -1, f"{name}: recheck closure missing"
        assert fetch_hint in src[closure_at : closure_at + 1200], (
            f"{name}: recheck closure must use the lane's fetch path"
        )
        # abort metadata records the recheck outcome
        assert "recheck_attempted" in src and "recheck_ok" in src, name
        # single re-fetch: exactly one attempt_recheck call site
        assert src.count("attempt_recheck(") == 1, name

    def test_nav_lane_recheck_sleep_outside_consumer_loop(self):
        """[wave-93 round-2 R-N4c] the nav lane's cooldown recheck must NOT
        run inside the as_completed consumer loop: while the 45s sleep ran
        in-loop, the pool kept STARTING queued workers behind the sleeping
        consumer and each banked another ban the recheck-continue path then
        walked into. The cooldown belongs AFTER the trip batch drains — the
        wave-63 deadline-arm shape (cancel queued, break, drain, then
        sleep+re-probe outside the loop)."""
        src = _template_src("http_navigation_scraper.py")
        tree = ast.parse(src)
        loops = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.For)
            and isinstance(n.iter, ast.Call)
            and "as_completed" in ast.dump(n.iter.func)
        ]
        assert loops, "as_completed consumer loop not found in nav template"
        for loop in loops:
            offenders = [
                n
                for n in ast.walk(loop)
                if isinstance(n, ast.Call)
                and (
                    (
                        isinstance(n.func, ast.Name)
                        and n.func.id == "attempt_recheck"
                    )
                    or (
                        isinstance(n.func, ast.Attribute)
                        and n.func.attr == "sleep"
                    )
                )
            ]
            assert not offenders, (
                "R-N4c: the recheck/cooldown sleep must sit OUTSIDE the "
                f"as_completed consumer loop (loop at line {loop.lineno}, "
                f"offenders at {[getattr(o, 'lineno', '?') for o in offenders]})"
            )
        # the wiring itself survives: one attempt_recheck call remains,
        # fed by the lane's sleep
        assert src.count("attempt_recheck(") == 1
        assert "time.sleep" in src

    def test_templates_stay_syntactically_valid_after_recheck(self):
        for name in (
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ):
            ast.parse(_template_src(name))
