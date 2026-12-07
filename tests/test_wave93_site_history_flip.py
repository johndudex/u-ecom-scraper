"""[wave-93 item 3] Site-history-aware strategy derivation — the yeti flip.

Plan §3f (docs/plans/wave93-yeti-reversal-plan.md REVISION 3). The evidence
vocabulary is the REAL prod set (ledger W93-5, 5 yeti rows read 2026-12-07):
3 cascade-exhausted rows on www.yeti.com (Class A) + 2 [PROBE-FAILED] rows on
www/au.yeti.com (Class B) — zero successes ever.

Sections:
  * unit (DB-free) — registrable_domain, row_is_block, and the signal guards
    (kill switch, MIN_BLOCK_JOBS, completed guard incl. window rollover,
    netloc suffix filter, .co.nz/.com.au tenant isolation) exercised through
    a sys.modules fake of scraper.models so the ORM is never touched;
  * integration (pytest-django, mirroring the wave-92 S8 harness) — seeded
    ScrapeJob history + a stubbed ladder walk proving _derive_strategy flips
    the yeti shape to http_navigation + uc_residential/residential and that
    every wave-91 downstream consumer lights up on the stamped analysis.

Byte-identity: no-history / env-killed / no-DB derivations must return
today's dict key-for-key (plan §3e).
"""

from __future__ import annotations

import copy
import os
import sys
import types

import pytest

# ── django bootstrap (test_wave92 pattern) ──────────────────────────────────
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django as _django  # noqa: E402

_django.setup()

from agents import graph as dj_graph  # noqa: E402
from agents import site_history  # noqa: E402
from agents.draft_safety import uc_probe_signal  # noqa: E402
from agents.nodes.run_execution import _stealth_browser_flavor  # noqa: E402
from agents.template_selector import select_template_file  # noqa: E402
from agents.tools import probe_tools as dj_pt  # noqa: E402

YETI_URL = "https://www.yeti.com/bags"
YETI_AU_URL = "https://au.yeti.com/collections/dry-goods"

# ── the REAL prod strings (W93-5, verbatim, non-secret) ─────────────────────
CLASS_A_CASCADE = (
    "Pipeline ended before execution (testing cascade exhausted without a "
    "passing run) — latest test verdict: FAIL (confidence=0.35)."
)
CLASS_A_CASCADE_020 = (
    "Pipeline ended before execution (testing cascade exhausted without a "
    "passing run) — latest test verdict: FAIL (confidence=0.20)."
)
CLASS_A_CASCADE_015 = (
    "Pipeline ended before execution (testing cascade exhausted without a "
    "passing run) — latest test verdict: FAIL (confidence=0.15)."
)
CLASS_B_PROBE = (
    "[PROBE-FAILED 0/15 captcha] all probe methods failed (direct_http "
    "error, fingerprint_chrome_none error, ...)"
)
# outage-shaped variant of the same hardcoded literal (job-1643 Nov-17 class)
CLASS_B_OUTAGE = (
    "[PROBE-FAILED 0/15 captcha] all probe methods failed (direct_http "
    "error, fingerprint_chrome_none error, ...) — browser service "
    "unavailable"
)
# bare-token pollution class [C8]: hardcoded "captcha"/"blocked" literals in
# a message that records NO measured crawl block (and _gate_notes text)
BARE_TOKEN_NOISE = (
    "code_writer draft raised ValueError: field 'captcha_protected' is "
    "blocked by robots meta; _gate_notes: coverage bar 3/5 core fields"
)
OUTAGE_TOKENS = (
    "browser service unavailable",
    "workerlost",
    "sigkill",
    "connection refused",
    "timed out",
    "probe timed out",
)

FLIP_ENV = "SCRAPER_SITE_HISTORY_FLIP"

# rows are (url, status, error_message), PRE-ORDERED newest-first (id DESC)
YETI_HISTORY_ROWS = [
    ("https://www.yeti.com/bags", "failed", CLASS_A_CASCADE),
    ("https://www.yeti.com/bags", "failed", CLASS_A_CASCADE_020),
    ("https://www.yeti.com/bags", "failed", CLASS_A_CASCADE_015),
    ("https://au.yeti.com/collections/dry-goods", "failed", CLASS_B_PROBE),
    ("https://www.yeti.com/collections/sea-doo", "failed", CLASS_B_PROBE),
]


# ═══════════════════════════════════════════════════════════════════════════
# Unit — registrable_domain (plan §3a [B6])
# ═══════════════════════════════════════════════════════════════════════════


class TestRegistrableDomain:
    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("www.yeti.com", "yeti.com"),
            ("au.yeti.com", "yeti.com"),
            ("yeti.com", "yeti.com"),
            # [B6] public-suffix-ish penultimate label -> THREE labels
            ("www.briscoes.co.nz", "briscoes.co.nz"),
            ("chemistwarehouse.com.au", "chemistwarehouse.com.au"),
            ("shop.garageclothing.co.uk", "garageclothing.co.uk"),
            ("citychic.com.au", "citychic.com.au"),
            # ordinary third-level host -> last two labels
            ("yeti.company.com", "company.com"),
            ("notyeti.com", "notyeti.com"),
            # lowercase + port hygiene
            ("WWW.YETI.COM", "yeti.com"),
            ("www.yeti.com:8080", "yeti.com"),
            ("localhost", "localhost"),
            ("", ""),
        ],
    )
    def test_domain_matrix(self, host, expected):
        assert site_history.registrable_domain(host) == expected

    def test_evidence_does_not_pool_across_unrelated_co_nz_hosts(self):
        """[B6] The naive last-two-labels rule computes `co.nz` and pools
        unrelated tenants' evidence; the suffix filter must keep each
        tenant's rows to itself (round-2 DB-proven on real replica rows)."""
        assert site_history.registrable_domain("www.briscoes.co.nz") == (
            "briscoes.co.nz"
        )
        assert (
            site_history.registrable_domain("shop.otherbrand.co.nz")
            == "otherbrand.co.nz"
        )
        assert (
            site_history.registrable_domain("briscoes.co.nz")
            != site_history.registrable_domain("shop.otherbrand.co.nz")
        )


# ═══════════════════════════════════════════════════════════════════════════
# Unit — row_is_block classifier (evidence-backed vocabulary)
# ═══════════════════════════════════════════════════════════════════════════


class TestRowIsBlock:
    def test_class_a_cascade_exhausted_is_evidence(self):
        assert site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", CLASS_A_CASCADE
        )
        assert site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", CLASS_A_CASCADE_015
        )

    def test_class_b_probe_failed_is_evidence(self):
        assert site_history.row_is_block(
            "https://au.yeti.com/collections/dry-goods", "failed", CLASS_B_PROBE
        )

    @pytest.mark.parametrize("token", OUTAGE_TOKENS)
    def test_class_b_with_outage_tokens_is_not_evidence(self, token):
        msg = CLASS_B_PROBE + f" — {token}"
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", msg
        ), f"outage token {token!r} must not count as a crawl block"

    @pytest.mark.parametrize(
        "status", ["captcha_blocked", "akamai_blocked", "parked"]
    )
    def test_gate_set_statuses_are_evidence(self, status):
        assert site_history.row_is_block("https://www.yeti.com/bags", status, "")

    @pytest.mark.parametrize(
        "status", ["cancelled", "browser_unavailable", "provider_dead", "completed"]
    )
    def test_non_evidence_statuses(self, status):
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", status, CLASS_B_PROBE
        )

    def test_bare_captcha_blocked_substrings_are_not_evidence(self):
        """[C8] The [PROBE-FAILED ... captcha] literal is HARDCODED and
        _gate_notes text carries 'blocked'/'captcha' freely — bare token
        scans must never count."""
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", BARE_TOKEN_NOISE
        )
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", "captcha"
        )
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", "blocked by robots meta"
        )

    def test_gate_notes_coverage_text_is_not_evidence(self):
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags",
            "failed",
            "coverage gate: 3/5 core fields (_gate_notes: price missing, "
            "captcha field absent)",
        )

    def test_plain_failed_without_recognized_class_is_not_evidence(self):
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", "Traceback (most recent "
            "call last): KeyError: 'title'"
        )
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "failed", ""
        )

    def test_unknown_status_is_not_evidence(self):
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "running", CLASS_B_PROBE
        )
        assert not site_history.row_is_block(
            "https://www.yeti.com/bags", "", CLASS_A_CASCADE
        )


# ═══════════════════════════════════════════════════════════════════════════
# Unit — site_history_flip_signal guards (fake scraper.models, no ORM)
# ═══════════════════════════════════════════════════════════════════════════


class _FakeQS:
    def __init__(self, rows):
        self._rows = rows

    def order_by(self, *args, **kwargs):  # rows arrive pre-ordered id DESC
        return self

    def values_list(self, *fields, flat=False):
        if flat:
            return [r[0] for r in self._rows]
        return [tuple(r[i] for i in range(len(fields))) for r in self._rows]


class _FakeObjects:
    def __init__(self, rows):
        self._rows = rows
        self.calls: list[dict] = []

    def filter(self, **kw):
        self.calls.append(kw)
        rows = self._rows
        if "url__icontains" in kw:
            rows = [r for r in rows if kw["url__icontains"] in (r[0] or "")]
        if "status" in kw:
            rows = [r for r in rows if r[1] == kw["status"]]
        return _FakeQS(rows)


def _install_fake_models(monkeypatch, rows) -> _FakeObjects:
    """Swap scraper.models for an in-memory stand-in; returns the manager so
    tests can assert whether (and with what) the ORM was queried."""
    mgr = _FakeObjects(list(rows))
    fake_mod = types.ModuleType("scraper.models")
    fake_mod.ScrapeJob = types.SimpleNamespace(objects=mgr)
    monkeypatch.setitem(sys.modules, "scraper.models", fake_mod)
    return mgr


def _yeti_state(url: str = YETI_URL) -> dict:
    return {"url": url, "input_mode": "url_list"}


class TestFlipSignalUnit:
    def test_kill_switch_returns_none_without_orm(self, monkeypatch):
        # control: kill switch unset (default ON) -> the stub IS consulted
        mgr = _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        verdict = site_history.site_history_flip_signal(_yeti_state())
        assert verdict is not None
        assert mgr.calls, "wiring control: the stub was queried at all"
        # kill: SCRAPER_SITE_HISTORY_FLIP=0 -> None and ZERO further queries
        mgr2 = _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        monkeypatch.setenv(FLIP_ENV, "0")
        assert site_history.site_history_flip_signal(_yeti_state()) is None
        assert mgr2.calls == [], "kill switch must return None WITHOUT the ORM"
        monkeypatch.setenv(FLIP_ENV, "false")
        assert site_history.site_history_flip_signal(_yeti_state()) is None
        monkeypatch.setenv(FLIP_ENV, "no")
        assert site_history.site_history_flip_signal(_yeti_state()) is None

    def test_verdict_shape_and_threshold(self, monkeypatch):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        # one block row -> below MIN_BLOCK_JOBS
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS[:1])
        assert site_history.site_history_flip_signal(_yeti_state()) is None
        # two block rows -> verdict
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS[:2])
        verdict = site_history.site_history_flip_signal(_yeti_state())
        assert verdict == {
            "block_jobs": 2,
            "sample_errors": [
                CLASS_A_CASCADE,
                CLASS_A_CASCADE_020,
            ],
            "source": "site_history",
        }
        assert set(verdict) == {"block_jobs", "sample_errors", "source"}

    def test_full_yeti_shape_counts_five_rows(self, monkeypatch):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        verdict = site_history.site_history_flip_signal(_yeti_state())
        assert verdict is not None
        assert verdict["block_jobs"] == 5
        assert verdict["source"] == "site_history"
        assert len(verdict["sample_errors"]) <= 3

    def test_completed_job_on_host_suppresses_signal(self, monkeypatch):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        rows = list(YETI_HISTORY_ROWS) + [
            ("https://www.yeti.com/bags", "completed", ""),
        ]
        _install_fake_models(monkeypatch, rows)
        assert site_history.site_history_flip_signal(_yeti_state()) is None

    def test_completed_guard_survives_window_rollover(self, monkeypatch):
        """[N11] A high-traffic domain whose recent-80 candidate window is
        all failures must not weaken the COMPLETED guard — the second
        bounded completed-check query finds the old success."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        failures = [
            (f"https://www.yeti.com/bags?page={i}", "failed", CLASS_A_CASCADE)
            for i in range(81, 0, -1)  # ids 100..20 newest-first
        ]
        completed = [("https://www.yeti.com/bags", "completed", "")]
        _install_fake_models(monkeypatch, failures + completed)
        assert site_history.site_history_flip_signal(_yeti_state()) is None
        # and the completed check was a SEPARATE bounded query
        mgr = _install_fake_models(monkeypatch, failures + completed)
        site_history.site_history_flip_signal(_yeti_state())
        assert any(kw.get("status") == "completed" for kw in mgr.calls)

    def test_suffix_filter_rejects_foreign_netlocs(self, monkeypatch):
        """icontains('yeti.com') matches rows whose URL merely CONTAINS the
        domain — the python-side netloc suffix filter must reject them."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        rows = [
            # netloc yeti.company.com: contains yeti.com, host does NOT match
            ("https://yeti.company.com/bags", "failed", CLASS_A_CASCADE),
            ("https://yeti.company.com/x", "failed", CLASS_A_CASCADE_020),
            # notyeti.com: same trick
            ("https://notyeti.com/bags", "failed", CLASS_A_CASCADE_015),
            # yeti.com only in the PATH (foreign host)
            ("https://www.google.com/search?q=yeti.com", "failed", CLASS_B_PROBE),
            ("https://news.example.com/story/about-yeti.com", "failed", CLASS_B_PROBE),
        ]
        _install_fake_models(monkeypatch, rows)
        assert site_history.site_history_flip_signal(_yeti_state()) is None

    def test_suffix_filter_accepts_subdomains(self, monkeypatch):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        rows = [
            ("https://www.yeti.com/bags", "failed", CLASS_A_CASCADE),
            ("https://au.yeti.com/collections/dry-goods", "failed", CLASS_B_PROBE),
        ]
        _install_fake_models(monkeypatch, rows)
        verdict = site_history.site_history_flip_signal(_yeti_state())
        assert verdict is not None
        assert verdict["block_jobs"] == 2

    def test_co_nz_evidence_does_not_pool(self, monkeypatch):
        """Two unrelated .co.nz tenants: briscoes' derivation must not read
        otherbrand's block rows (the [B6] pooling bug)."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        rows = [
            # otherbrand.co.nz: two measured block rows (would flip a naive
            # co.nz-pooled domain)
            ("https://shop.otherbrand.co.nz/p/1", "failed", CLASS_A_CASCADE),
            ("https://shop.otherbrand.co.nz/p/2", "failed", CLASS_B_PROBE),
            # briscoes: one NON-block row (a plain code-bug failure)
            (
                "https://www.briscoes.co.nz/product/123",
                "failed",
                "Traceback: KeyError 'title'",
            ),
        ]
        _install_fake_models(monkeypatch, rows)
        assert site_history.site_history_flip_signal(
            _yeti_state("https://www.briscoes.co.nz/product/123")
        ) is None

    @pytest.mark.parametrize("url", ["", "not-a-url", "mailto:x@y.z"])
    def test_empty_or_hostless_url_is_none(self, monkeypatch, url):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        assert site_history.site_history_flip_signal(_yeti_state(url)) is None

    def test_no_state_at_all_is_none(self, monkeypatch):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        assert site_history.site_history_flip_signal(None) is None
        assert site_history.site_history_flip_signal({}) is None


# ═══════════════════════════════════════════════════════════════════════════
# Integration — the flip in _derive_strategy (wave-92 S8 harness shape)
# ═══════════════════════════════════════════════════════════════════════════

# the small-burst win the probe honestly reports (the yeti bimodality fact:
# 3/3x200 on plain rungs) — the LYING shape item 3 exists to correct
D_SUSTAINED_OK_DIRECT = {
    "success": True,
    "method": "direct_http",
    "proxy_tier": "none",
    "status_code": 200,
    "blocked": False,
    "body_length": 9000,
    "title": "Shop",
    "needs_browser": False,
    "sustained_verify": True,
    "sustained_ok": True,
    "sustained_fail_reason": "",
    "sustained_fetches": 3,
    "sustained_status_codes": [200, 200, 200],
    "sustained_fetch_elapsed_s": [0.3, 0.3, 0.3],
}
_D_FAIL = {"success": False, "status_code": 403, "blocked": True}


@pytest.fixture()
def d_ladder_env(monkeypatch):
    """Unit-pure django ladder (mirror of the wave-92 fixture): captcha check
    auto-clears, no cache read."""
    monkeypatch.setattr(
        dj_pt,
        "_verify_captcha_free",
        lambda data: {"captcha_detected": False, "confidence": 1.0},
    )
    monkeypatch.setattr(dj_pt, "_get_cached_method", lambda domain: None)
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)


def _d_resp(payload: dict, status: int = 200):
    from types import SimpleNamespace

    r = SimpleNamespace(status_code=status)
    r.json = lambda: payload
    r.raise_for_status = lambda: None
    return r


def _d_fake_post(monkeypatch, responses: dict) -> list:
    calls: list[str] = []

    def fake_post(url, json=None, timeout=None):
        method = (json or {}).get("method", "?")
        calls.append(method)
        payload = responses.get(method)
        if payload is None:
            return _d_resp(dict(_D_FAIL))
        return _d_resp(dict(payload))

    monkeypatch.setattr(dj_pt.httpx, "post", fake_post)
    return calls


def _walk_direct_http_win(monkeypatch, url: str = YETI_URL) -> dict:
    """Walk the real ladder with the probe lying a small direct_http
    sustained win (the yeti bimodality shape) and return probe_result."""
    monkeypatch.setattr(dj_graph, "_persist_probe_summary", lambda *a, **k: None)
    _d_fake_post(monkeypatch, {"direct_http": D_SUSTAINED_OK_DIRECT})
    state = {"job_id": 0, "url": url, "input_mode": "url_list"}
    cmd = dj_graph.check_accessibility(state, None)
    return cmd.update["probe_result"]


def _seed_rows(rows) -> None:
    from scraper.models import ScrapeJob

    for url, status, err in rows:
        ScrapeJob.objects.create(url=url, status=status, error_message=err)


def _base_derive_state() -> dict:
    """Synthetic plain-transport derivation state (no walk needed)."""
    return {
        "url": YETI_URL,
        "input_mode": "url_list",
        "probe_result": {
            "connectivity": {
                "method_that_worked": "direct_http",
                "proxy_tier": "none",
                "needs_browser": False,
            },
            "anti_bot": {"detected": False},
        },
    }


@pytest.mark.django_db
class TestYetiFlipIntegration:
    def test_yeti_shape_flips_to_uc_residential(self, d_ladder_env, monkeypatch):
        """THE item-3 proof: 5 real-shaped rows + a small-burst direct_http
        probe win -> http_navigation + residential BOTH tiers + stealth uc +
        strategy_source site_history."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        probe_result = _walk_direct_http_win(monkeypatch)
        assert probe_result["connectivity"]["method_that_worked"] == (
            "direct_http"
        ), "the walk itself stays honest (the lie is corrected downstream)"
        analysis = dj_graph._derive_strategy(
            {
                "probe_result": probe_result,
                "url": YETI_URL,
                "input_mode": "url_list",
            }
        )
        assert analysis["strategy"] == "http_navigation"
        assert analysis["scraping_mechanism"] == "http_navigation"
        assert analysis["scraping_method"] == "http_navigation"
        assert analysis["recommended_strategy"] == "http_navigation"
        assert analysis["proxy_tier"] == "residential"
        recipe = analysis["access_recipe"]
        assert recipe["stealth"] == "uc"
        assert recipe["proxy_tier"] == "residential"
        # [C4] phase-1 discovery rides UC too
        assert recipe["discovery_proxy_tier"] == "residential"
        assert recipe["needs_browser"] is True
        assert analysis["anti_bot"]["detected"] is True
        assert analysis["strategy_source"] == "site_history"
        assert analysis["history_block_jobs"] == 5
        # [C4] the ANALYSIS carries the effective identity; the probe record
        # inside state stays honest (only the analysis is stamped)
        assert analysis["method_that_worked"] == "uc_residential"
        assert analysis["connectivity"]["method_that_worked"] == "uc_residential"
        assert probe_result["connectivity"]["method_that_worked"] == "direct_http"
        # justification names the domain, the count and the flip
        just = analysis["strategy_justification"]
        assert "yeti.com" in just
        assert "5" in just
        assert "site-history" in just

    def test_history_flip_selects_uc_template_and_stages_uc(
        self, d_ladder_env, monkeypatch
    ):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        probe_result = _walk_direct_http_win(monkeypatch)
        state = {
            "probe_result": probe_result,
            "url": YETI_URL,
            "input_mode": "url_list",
        }
        analysis = dj_graph._derive_strategy(state)
        consumer_state = {
            "url": YETI_URL,
            "input_mode": "url_list",
            "probe_result": probe_result,  # HONEST direct_http
            "scraper_analysis": analysis,  # flipped
        }
        assert select_template_file(consumer_state) == (
            "undetected_chromedriver_scraper.py"
        )
        assert _stealth_browser_flavor(consumer_state) == "uc"
        assert uc_probe_signal(consumer_state) == "uc"

    def test_history_flip_suppresses_reassessment_override(
        self, d_ladder_env, monkeypatch
    ):
        """History suppression: a product-analyzer 'recommend playwright'
        verdict must not trample the flip — and the wording must not carry
        the mechanism_reassessment token (T1.10) nor claim stealth-proven."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        state = _base_derive_state()
        state["product_analysis"] = {
            "mechanism_reassessment": {"recommended": "playwright"}
        }
        analysis = dj_graph._derive_strategy(state)
        assert analysis["strategy"] == "http_navigation"
        assert analysis["proxy_tier"] == "residential"
        assert analysis["strategy_source"] == "site_history"
        just = analysis["strategy_justification"]
        assert "mechanism_reassessment" not in just
        assert "ignored" in just
        assert "site-history" in just
        # and NOT the stealth-proven claim (the method was never stealth)
        assert "stealth-proven" not in just

    def test_completed_job_on_host_disables_flip(self, monkeypatch):
        """[decided] Any COMPLETED job on the domain forbids the flip — and
        the derivation is byte-identical to a no-history derivation."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        from scraper.models import ScrapeJob

        _seed_rows(YETI_HISTORY_ROWS)
        ScrapeJob.objects.create(
            url="https://www.yeti.com/bags", status="completed", error_message=""
        )
        with_history = dj_graph._derive_strategy(_base_derive_state())
        ScrapeJob.objects.all().delete()
        baseline = dj_graph._derive_strategy(_base_derive_state())
        assert with_history == baseline
        assert "strategy_source" not in baseline
        assert baseline["strategy"] == "http_requests"
        assert baseline["proxy_tier"] == "none"

    def test_fp_residential_shape_flips(self, monkeypatch):
        """[B2] fingerprint_chrome_residential (the documented 2425/2427
        shape) + prior scraper_analysis tier residential: measured crawl-
        failure history outranks the prior tier — flip fires anyway."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        state = _base_derive_state()
        state["probe_result"]["connectivity"]["method_that_worked"] = (
            "fingerprint_chrome_residential"
        )
        state["probe_result"]["connectivity"]["proxy_tier"] = "residential"
        state["scraper_analysis"] = {"proxy_tier": "residential"}
        analysis = dj_graph._derive_strategy(state)
        assert analysis["strategy"] == "http_navigation"
        assert analysis["proxy_tier"] == "residential"
        assert analysis["method_that_worked"] == "uc_residential"
        assert analysis["access_recipe"]["stealth"] == "uc"
        assert analysis["strategy_source"] == "site_history"

    def test_empty_method_resume_shape_flips(self, monkeypatch):
        """[C6] Sparse resume: no probe_result, no site_analysis — method ''
        needs no live measurement for history evidence."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        state = {"url": YETI_URL, "input_mode": "url_list"}
        analysis = dj_graph._derive_strategy(state)
        assert analysis["strategy"] == "http_navigation"
        assert analysis["proxy_tier"] == "residential"
        assert analysis["access_recipe"]["stealth"] == "uc"
        assert analysis["access_recipe"]["discovery_proxy_tier"] == "residential"
        assert analysis["method_that_worked"] == "uc_residential"
        assert analysis["connectivity"]["method_that_worked"] == "uc_residential"
        assert analysis["strategy_source"] == "site_history"

    def test_internal_api_pick_never_flips(self, monkeypatch):
        """[decided] The count-proven internal_api pick is NEVER flipped."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        state = _base_derive_state()
        state["navigation_analysis"] = {
            "data_source": "api",
            "api_endpoint": {
                "url": "https://www.yeti.com/api/products.json",
                "items_per_page": 24,
                "count": 120,
            },
        }
        analysis = dj_graph._derive_strategy(state)
        assert analysis["strategy"] == "internal_api"
        assert "strategy_source" not in analysis
        assert analysis["proxy_tier"] == "none", (
            "purity unchanged: no residential stamp leaked onto the API pick"
        )


class TestFlipContracts:
    def test_reverify_arms_uc_rung_for_flipped_pick(self):
        """The flip's inherited contract (wave-91 pin): a flipped pick's
        connectivity method uc_residential re-measures ITSELF."""
        rung = dj_graph._reverify_probe_rung(
            {"strategy": "http_navigation", "proxy_tier": "residential"},
            "uc_residential",
        )
        assert rung == "uc_residential"

    def test_playwright_measured_host_stays_outside_the_gate(self, monkeypatch):
        """[N12 scope] playwright_* methods are deliberately OUTSIDE the
        positive gate — no flip even with qualifying rows."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        state = _base_derive_state()
        state["probe_result"]["connectivity"]["method_that_worked"] = (
            "playwright_chrome"
        )
        analysis = dj_graph._derive_strategy(state)
        assert analysis["strategy"] == "http_navigation"
        assert "strategy_source" not in analysis

    def test_stealth_measured_host_stays_outside_the_gate(self, monkeypatch):
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _install_fake_models(monkeypatch, YETI_HISTORY_ROWS)
        state = _base_derive_state()
        state["probe_result"]["connectivity"]["method_that_worked"] = (
            "cloak_residential"
        )
        analysis = dj_graph._derive_strategy(state)
        assert analysis["strategy"] == "http_navigation"
        assert analysis["proxy_tier"] == "residential"
        assert "strategy_source" not in analysis


@pytest.mark.django_db
class TestByteIdentity:
    def test_kill_switch_and_no_rows_byte_identical(self, monkeypatch):
        """Env-kill AND no-rows both return today's dict, key-for-key."""
        from scraper.models import ScrapeJob

        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        monkeypatch.setenv(FLIP_ENV, "0")
        killed = dj_graph._derive_strategy(_base_derive_state())
        monkeypatch.delenv(FLIP_ENV, raising=False)
        ScrapeJob.objects.all().delete()
        baseline = dj_graph._derive_strategy(_base_derive_state())
        assert killed == baseline
        assert "strategy_source" not in killed
        assert baseline["strategy"] == "http_requests"
        assert baseline["proxy_tier"] == "none"
        assert baseline["method_that_worked"] == "direct_http"
        assert baseline["access_recipe"]["stealth"] == "none"
        assert baseline["access_recipe"]["proxy_tier"] == "none"

    def test_history_rows_change_the_dict(self, monkeypatch):
        """The negative control for the byte-identity pair above: the SAME
        state WITH qualifying rows must differ (the flip fired)."""
        monkeypatch.delenv(FLIP_ENV, raising=False)
        _seed_rows(YETI_HISTORY_ROWS)
        flipped = dj_graph._derive_strategy(_base_derive_state())
        from scraper.models import ScrapeJob

        ScrapeJob.objects.all().delete()
        baseline = dj_graph._derive_strategy(_base_derive_state())
        assert flipped != baseline
        assert flipped["strategy_source"] == "site_history"


class TestNoDbRuntimeErrorSwallowed:
    """[N3] WITHOUT django_db, pytest-django's DB guard raises RuntimeError
    inside the helper — it must be swallowed so non-DB callers get today's
    dict (the plan's byte-identity hardening)."""

    def test_no_db_derivation_is_byte_identical(self, monkeypatch):
        state_a = copy.deepcopy(_base_derive_state())
        monkeypatch.delenv(FLIP_ENV, raising=False)
        a = dj_graph._derive_strategy(state_a)
        monkeypatch.setenv(FLIP_ENV, "0")
        b = dj_graph._derive_strategy(copy.deepcopy(_base_derive_state()))
        assert a == b
        assert a["strategy"] == "http_requests"
        assert "strategy_source" not in a
        assert a["proxy_tier"] == "none"


class TestProdAddendum2Acceptance:
    """[wave-93 addendum 2] The coordinator reported prod job 2481 (yeti
    /bags, ran 13:44-17:17Z Dec-07) derived http_requests and exhausted the
    cascade WITHOUT the flip engaging. ROOT CAUSE (evidence, not conjecture):
    prod /api/version/ returned git_sha c1a7a735... = the WAVE-92 tree — the
    wave-93 flip code was never pushed (the orchestrator's constraint is
    NOTHING pushed; the EB two-push is the coordinator's step), so prod has
    no site_history.py at all. The full-length prod error_messages (re-read
    after the addendum, no truncation) match this file's Class A/B fixtures
    EXACTLY — there is no vocabulary gap to fix: 2425/2427/2481 job-level
    error_message is the canonical cascade text (128 chars, confidence
    0.35/0.20/0.15, NO px-captcha/perimeterx tokens anywhere in the field),
    and 1959/2332 are the PROBE-FAILED class (503 chars). The
    "PerimeterX px-captcha" strings the reviewer cited live in tester/
    SessionLog detail lines, NOT the ScrapeJob.error_message field this
    classifier reads. These pins lock the owner's acceptance test (next
    yeti job must derive uc_residential) against the verbatim prod text."""

    JOB_2481_ERROR = (
        "Pipeline ended before execution (testing cascade exhausted without "
        "a passing run) — latest test verdict: FAIL (confidence=0.15)."
    )

    def test_2481_verbatim_error_text_is_class_a_evidence(self):
        from agents.site_history import row_is_block

        assert row_is_block(
            "https://www.yeti.com/bags", "failed", self.JOB_2481_ERROR
        ), "2481's verbatim prod error_message must classify as block evidence"

    def test_prod_four_row_set_flips_via_signal(self, monkeypatch):
        """The verbatim four-row prod set (2481/2425/2427 Class A + 2332
        Class B) satisfies MIN_BLOCK_JOBS with zero completions -> the flip
        signal fires — the exact evidence the next deployed yeti job will
        present to _derive_strategy."""
        rows = [
            ("https://www.yeti.com/bags", "failed", self.JOB_2481_ERROR),
            (
                "https://www.yeti.com/bags",
                "failed",
                "Pipeline ended before execution (testing cascade exhausted "
                "without a passing run) — latest test verdict: FAIL "
                "(confidence=0.35).",
            ),
            (
                "https://www.yeti.com/bags",
                "failed",
                "Pipeline ended before execution (testing cascade exhausted "
                "without a passing run) — latest test verdict: FAIL "
                "(confidence=0.20).",
            ),
            (
                "https://au.yeti.com/collections/bags/products/"
                "camino-35-carryall-tote-bag",
                "failed",
                "[PROBE-FAILED 0/15 captcha] all probe methods failed "
                "(direct_http error, fingerprint_chrome_none error)",
            ),
        ]

        _install_fake_models(monkeypatch, rows)
        signal = site_history.site_history_flip_signal(_yeti_state())
        assert signal is not None, "the verbatim prod set must fire the flip"
        assert signal["block_jobs"] >= 4
        assert signal["source"] == "site_history"
