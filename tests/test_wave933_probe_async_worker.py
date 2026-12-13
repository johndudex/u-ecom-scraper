"""[wave-93.3 D1] Probe worker: the async rung submit+poll lane.

RCA (the Dec-2026 gateway cut): an idle browser_service gateway kills any
single HTTP request that outlives ~60s — every 90s/300s probe rung's POST
died with a 504 BEFORE the probe finished, and the ladder read the cut as a
rung failure (wave-96's wedge census showed exactly this shape at scale).
The async lane is ALWAYS-ON since wave-93.5 (the ``SCRAPER_PROBE_ASYNC``
master and the bounded gateway-retry layer were removed): eligible rungs
(payload timeout >= ``SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S``, default 55)
submit ``POST /probe-single/async`` (committed 202 + poll_id) and poll
``GET /probe-single/poll/{id}`` — short requests, nothing long-lived for
the gateway to cut. Terminal poll responses REPLAY the original status
code (B1), so ``raise_for_status() + json()`` — and therefore the
downstream infra/site classification — is byte-identical to the sync
path. Submit 404 latches the process (``_ASYNC_UNAVAILABLE``) to the
legacy sync path; 429 re-raises AS-IS so the outer 429-park precedence
wins unchanged; transport/timeout on the submit NEVER re-POSTs (the
double-launch guard).

INVARIANTS pinned here: the rung census/methods_tried/infra-streak
accounting stays in _try_single_step's untouched outer code — one census
line, one methods_tried entry, ONE infra bump per rung regardless of
polls; ``probe_single_rung`` stays sync; a rung below the async floor
takes EXACTLY ONE ``httpx.post``; max_steps counts rungs, not HTTP
attempts.

Harness: the wave-96 fake-httpx pattern (monkeypatch ``pt.httpx.post`` /
``pt.httpx.get`` with SimpleNamespace responses — zero live-service
dependency; httpx 0.29 needs BOTH request= and response= kwargs on
HTTPStatusError). Time is faked where the poll deadline matters.

Run (SERIALIZED — never two concurrent pytest runs):
    flock /tmp/wave933_pytest.lock -c "docker compose exec -T -w /app \\
    django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp \\
    PYTEST_TIMEOUT=240 python -m pytest \\
    tests/test_wave933_probe_async_worker.py -q'"
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import httpx  # noqa: E402
import pytest  # noqa: E402
from agents.tools import probe_tools as pt  # noqa: E402

ASYNC_MIN_TIMEOUT_ENV = "SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S"
POLL_INTERVAL_ENV = "SCRAPER_PROBE_ASYNC_POLL_INTERVAL_S"
POLL_TOLERANCE_ENV = "SCRAPER_PROBE_ASYNC_POLL_TOLERANCE"

BS = "http://bs.test:8001"

_counter = [0]


def _domain() -> str:
    _counter[0] += 1
    return f"w933async{_counter[0]}.example.com"


# ── fake http seam (wave-96 pattern) ───────────────────────────────────────


def _r(payload: dict, status: int = 200):
    """A fake httpx response. >=400 statuses raise on raise_for_status()
    with the response attached — the exact shape the sync/async helpers and
    throttle_retry_after read."""
    r = SimpleNamespace(status_code=status, headers={})
    r.json = lambda: payload
    if status >= 400:

        def _raise():
            raise httpx.HTTPStatusError(
                f"{status} (fake)",
                request=SimpleNamespace(url=f"{BS}/probe-single"),
                response=r,
            )

        r.raise_for_status = _raise
    else:
        r.raise_for_status = lambda: None
    return r


def _infra_exc(kind: str = "504") -> Exception:
    if kind == "504":
        return httpx.HTTPStatusError(
            "504 gateway deadline (executor wait_for)",
            request=SimpleNamespace(url=f"{BS}/probe-single"),
            response=SimpleNamespace(status_code=504, headers={}),
        )
    if kind == "refused":
        return httpx.ConnectError("connection refused")
    if kind == "timeout":
        return httpx.ReadTimeout("read timed out")
    raise AssertionError(f"unknown infra kind {kind!r}")


def _throttled_429() -> dict:
    return {"retry_after": 7.0}


SUCCESS_DIRECT = {
    "success": True,
    "method": "direct_http",
    "status_code": 200,
    "title": "Real page",
    "body_length": 9000,
    "jsonld": [],
    "meta": {},
    "selector_results": {},
}
SUCCESS_CLOAK = {
    "success": True,
    "method": "cloak_none",
    "status_code": 200,
    "title": "Cloaked page",
    "body_length": 9000,
    "jsonld": [],
    "meta": {},
    "selector_results": {},
}
FAIL_403 = {"success": False, "status_code": 403}

# the ladder's first four rungs (abort-at-4 arithmetic in the infra tests)
_FIRST_FOUR = [
    "direct_http",
    "fingerprint_chrome_none",
    "fingerprint_safari184_none",
    "direct_http_datacenter",
]
FAIL_AKAMAI = {"success": False, "status_code": 403, "needs_akamai_bypass": True}


class _FakeClock:
    """Deterministic monotonic clock advanced by sleep() — lets a poll loop
    reach its deadline instantly."""

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += float(seconds)


class _Lane:
    """Scripted browser_service for the D1 worker tests.

    Records every POST (url, method, timeout) and GET (url). Per-method
    submit overrides default to a 202 submit (poll lane, poll_id pl-N);
    per-method sync overrides and per-poll_id terminal sequences default to
    a plain 403 site-class fail."""

    def __init__(self):
        self.posts: list[tuple[str, str, object]] = []
        self.gets: list[str] = []
        self.submit_override: dict[str, object] = {}
        self.sync_override: dict[str, object] = {}
        self.poll_override: dict[str, list] = {}
        self._n = 0

    def _next(self, out):
        """A scripted outcome: a list pops in order, an exception raises,
        anything else returns as-is."""
        if isinstance(out, list):
            out = out.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def fake_post(self, url, json=None, timeout=None):
        method = (json or {}).get("method", "?")
        self.posts.append((url, method, timeout))
        if url.endswith("/probe-single/async"):
            self._n += 1
            out = self.submit_override.get(method)
            if out is not None:
                return self._next(out)
            return _r(
                {
                    "pending": True,
                    "poll_id": f"pl-{self._n}",
                    "poll_after_s": 3,
                },
                202,
            )
        out = self.sync_override.get(method)
        if out is not None:
            return self._next(out)
        return _r(dict(FAIL_403))

    def fake_get(self, url, timeout=None):
        self.gets.append(url)
        pid = url.rsplit("/", 1)[-1]
        seq = self.poll_override.get(pid)
        if seq:
            out = seq.pop(0)
            if isinstance(out, Exception):
                raise out
            return out
        return _r(dict(FAIL_403))

    def install(self, monkeypatch) -> _Lane:
        monkeypatch.setattr(pt.httpx, "post", self.fake_post)
        monkeypatch.setattr(pt.httpx, "get", self.fake_get)
        return self

    def async_posts(self):
        return [p for p in self.posts if p[0].endswith("/probe-single/async")]

    def sync_posts(self):
        return [p for p in self.posts if p[0].endswith("/probe-single")]


def _success_body(method: str) -> dict:
    """A win body as it arrives over /probe-single — the method field names
    the rung that produced it (the walk's primary return carries it)."""
    return {
        "success": True,
        "method": method,
        "status_code": 200,
        "title": "Real page",
        "body_length": 9000,
        "jsonld": [],
        "meta": {},
        "selector_results": {},
    }


def _cache_recorder(monkeypatch) -> list:
    saved: list = []
    monkeypatch.setattr(
        pt, "_save_probe_cache", lambda domain, data: saved.append(data.get("method"))
    )
    return saved


# ── the shared D1 env (autouse) ────────────────────────────────────────────


@pytest.fixture()
def d1_env(monkeypatch):
    """Byte-identical legacy baseline: every D1 env off/unset, the async
    latch cleared, browser_service url pinned, captcha auto-clear, no real
    sleeps (poll/retry waits must never stall the suite)."""
    for env in (
        ASYNC_MIN_TIMEOUT_ENV,
        POLL_INTERVAL_ENV,
        POLL_TOLERANCE_ENV,
    ):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(pt, "_ASYNC_UNAVAILABLE", False, raising=False)
    monkeypatch.setattr(pt, "_get_browser_service_url", lambda: BS)
    monkeypatch.setattr(
        pt,
        "_verify_captcha_free",
        lambda data: {"captcha_detected": False, "confidence": 1.0},
    )
    monkeypatch.setattr(pt.time, "sleep", lambda seconds: None)


def _probe(url: str, **kwargs) -> dict:
    return pt.run_probe_with_captcha_check(url, job_id=0, **kwargs)


# ═══════════════════════════════════════════════════════════════════════════
# Legacy byte-identity pins (envs off)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestLegacyByteIdentity:
    def test_non_eligible_rung_takes_single_sync_post(self, d1_env, monkeypatch):
        """A rung BELOW the async floor (the sub-knob raises it past the
        walk's 90s payload) takes EXACTLY ONE sync httpx.post to
        /probe-single, ZERO GETs — the plain sync rung (the wave-96 wedge
        shape: 504 → one infra bump → abort at N)."""
        monkeypatch.setenv(ASYNC_MIN_TIMEOUT_ENV, "120")
        lane = _Lane().install(monkeypatch)
        lane.submit_override["direct_http"] = _infra_exc("504")
        lane.sync_override["direct_http"] = _infra_exc("504")

        result = _probe(f"https://{_domain()}/p/x", max_steps=1)

        assert result.get("probe_failed") is True
        assert len(lane.posts) == 1, f"RED/GREEN pin: posts={lane.posts}"
        url, method, timeout = lane.posts[0]
        assert url == f"{BS}/probe-single"
        assert method == "direct_http"
        assert timeout == pt.PROBE_TIMEOUT + 10, (
            "the legacy client timeout must be byte-identical"
        )
        assert lane.gets == []
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]
        assert result["error"].startswith("[PROBE-FAILED 0/1")

    def test_sub_floor_rung_infra_bump_single_post(self, d1_env, monkeypatch):
        """Same floor arrangement: the sub-floor rung's 504 is ONE infra
        bump and ONE POST (the gateway-retry layer is gone)."""
        monkeypatch.setenv(ASYNC_MIN_TIMEOUT_ENV, "120")
        lane = _Lane().install(monkeypatch)
        lane.sync_override["direct_http"] = _infra_exc("504")

        result = _probe(f"https://{_domain()}/p/x", max_steps=1)

        assert result.get("probe_failed") is True
        assert len(lane.posts) == 1
        assert lane.gets == []
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]
        assert result["error"].startswith("[PROBE-FAILED 0/1")


# ═══════════════════════════════════════════════════════════════════════════
# The async lane (SCRAPER_PROBE_ASYNC=1)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestAsyncLane:
    def test_gateway_cut_rung_verdict_survives_via_poll(self, d1_env, monkeypatch):
        """THE fix: async on, submit → 202 poll_id, one pending poll, then a
        terminal 200 success → the rung verdict lands, the cache is stamped,
        the census records the SUCCESS line once, zero infra bump."""
        lane = _Lane().install(monkeypatch)
        saved = _cache_recorder(monkeypatch)
        lane.poll_override["pl-1"] = [
            _r({"pending": True, "poll_after_s": 3}, 202),
            _r(dict(SUCCESS_DIRECT)),
        ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("success") is True
        assert result.get("method") == "direct_http"
        assert result.get("http_method") == "direct_http"
        assert result.get("probe_failed") is not True, "zero infra bump"
        submits = lane.async_posts()
        assert submits, "RED: the rung never submitted to the async lane"
        assert submits[0][1] == "direct_http"
        assert lane.gets[0].endswith("/probe-single/poll/pl-1")
        assert len(lane.gets) == len(submits) + 1, (
            f"one pending poll + one terminal per lane (gets={len(lane.gets)}, "
            f"submits={len(submits)})"
        )
        assert saved == ["direct_http"], "the wave-32 cache write must survive"
        # the success primary carries no failing census (that is the tail's
        # field) — census-once is pinned by the failing-tail tests below.
        assert "rung_outcomes" not in result or not result["rung_outcomes"]

    def test_poll_replayed_504_is_infra_bump(self, d1_env, monkeypatch):
        """[B1] The terminal poll REPLAYS the original status: a 504 deadline
        body raises HTTPStatusError exactly like the sync path → ONE infra
        bump PER RUNG → four consecutive bumps abort the walk at the
        INFRA_ABORT_N=4 constant (byte-identical classification)."""
        lane = _Lane().install(monkeypatch)
        for n in range(1, 5):
            lane.poll_override[f"pl-{n}"] = [
                _r(
                    {
                        "success": False,
                        "error": "Probe deadline exceeded",
                    },
                    504,
                )
            ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith(
            "[PROBE-FAILED 0/4 browser_unavailable]"
        ), "RED: a replayed 504 must classify as INFRA (streak bump → abort)"
        assert result["methods_tried"] == [
            "direct_http",
            "fingerprint_chrome_none",
            "fingerprint_safari184_none",
            "direct_http_datacenter",
        ]
        assert result["rung_outcomes"] == [f"{m} error" for m in _FIRST_FOUR]
        assert len(lane.async_posts()) == 4
        assert len(lane.gets) == 4

    def test_poll_deadline_single_bump(self, d1_env, monkeypatch):
        """Polls pending forever → the poll deadline (client − 15) raises
        ReadTimeout → ONE census line, ONE methods_tried entry, ONE bump
        PER RUNG (four consecutive bumps abort at INFRA_ABORT_N=4)."""
        clock = _FakeClock()
        monkeypatch.setattr(pt.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(pt.time, "sleep", clock.sleep)
        lane = _Lane().install(monkeypatch)
        for n in range(1, 5):
            lane.poll_override[f"pl-{n}"] = [
                _r({"pending": True, "poll_after_s": 3}, 202)
            ] * 500

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/4 browser_unavailable]")
        assert result["methods_tried"] == [
            "direct_http",
            "fingerprint_chrome_none",
            "fingerprint_safari184_none",
            "direct_http_datacenter",
        ], (
            "RED: the walk burned past the deadline rung — the poll loop "
            "never raised at the deadline"
        )
        assert result["rung_outcomes"] == [f"{m} error" for m in _FIRST_FOUR]
        assert len(lane.async_posts()) == 4
        assert len(lane.gets) > 4

    def test_expired_poll_entry_is_infra_class(self, d1_env, monkeypatch):
        """Poll → 404 expired:true → ReadTimeout ("async probe entry expired
        server-side") → the same per-rung infra bump (abort at 4)."""
        lane = _Lane().install(monkeypatch)
        for n in range(1, 5):
            lane.poll_override[f"pl-{n}"] = [
                _r({"success": False, "pending": False, "expired": True}, 404)
            ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/4 browser_unavailable]")
        assert result["methods_tried"] == _FIRST_FOUR
        assert result["rung_outcomes"] == [f"{m} error" for m in _FIRST_FOUR]
        assert len(lane.gets) == 4

    def test_poll_transport_streak_raises_last(self, d1_env, monkeypatch):
        """POLL_TOLERANCE consecutive poll transport errors → the LAST one
        raises (infra class) — one submit, tolerance GETs, one bump per
        rung (four consecutive bumps abort at INFRA_ABORT_N=4)."""
        lane = _Lane().install(monkeypatch)
        for n in range(1, 5):
            lane.poll_override[f"pl-{n}"] = [
                _infra_exc("refused"),
                _infra_exc("refused"),
                _infra_exc("refused"),
            ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/4 browser_unavailable]")
        assert result["methods_tried"] == _FIRST_FOUR
        assert result["rung_outcomes"] == [f"{m} error" for m in _FIRST_FOUR]
        assert len(lane.async_posts()) == 4
        assert len(lane.gets) == 12, "per rung: two tolerated, third raised"

    def test_submit_429_parks_and_never_polls(self, d1_env, monkeypatch):
        """Submit 429 re-raises AS-IS → the outer 429-park precedence wins
        unchanged: throttled verdict, ZERO GETs, no census entry, no bump."""
        lane = _Lane().install(monkeypatch)
        lane.submit_override["direct_http"] = _r(_throttled_429(), 429)

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("throttled") is True, (
            "RED: the async submit 429 did not ride the park path"
        )
        assert result.get("probe_failed") is not True
        assert result.get("status_code") == 429
        assert lane.gets == [], "RED: the 429 submit was followed by polls"
        assert not result.get("rung_outcomes"), "no census entry on a park"
        assert result["methods_tried"] == ["direct_http"]

    def test_submit_404_falls_back_to_legacy_sync(self, d1_env, monkeypatch):
        """Submit 404 → the process latch sets AND this rung takes the
        legacy sync POST (the submit never committed server-side — safe)."""
        lane = _Lane().install(monkeypatch)
        saved = _cache_recorder(monkeypatch)
        lane.submit_override["direct_http"] = _r(
            {"success": False, "error": "not found"}, 404
        )
        lane.sync_override["direct_http"] = _r(dict(SUCCESS_DIRECT))

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("success") is True
        assert result.get("method") == "direct_http"
        assert len(lane.async_posts()) == 1, "exactly one submit (the 404)"
        syncs = lane.sync_posts()
        assert syncs[0][1] == "direct_http", "THIS rung continued via legacy sync"
        assert lane.gets == [], "RED: a 404 submit must never reach the poll lane"
        assert pt._ASYNC_UNAVAILABLE is True, "the process latch must set"
        assert saved == ["direct_http"]

    def test_latch_persists_for_next_rung(self, d1_env, monkeypatch):
        """After a submit 404 the NEXT rung goes straight to the sync POST —
        no second /probe-single/async submit in the process."""
        lane = _Lane().install(monkeypatch)
        lane.submit_override["direct_http"] = _r(
            {"success": False, "error": "not found"}, 404
        )
        lane.sync_override["direct_http"] = _r(dict(FAIL_403))
        lane.sync_override["fingerprint_chrome_none"] = _r(
            _success_body("fingerprint_chrome_none")
        )

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("success") is True
        assert result.get("method") == "fingerprint_chrome_none"
        assert len(lane.async_posts()) == 1, (
            f"RED: the second rung re-submitted to the async lane "
            f"(async posts={lane.async_posts()}) — the latch must persist"
        )
        assert pt._ASYNC_UNAVAILABLE is True
        methods_synced = [m for _u, m, _t in lane.sync_posts()]
        assert "fingerprint_chrome_none" in methods_synced


# ═══════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════
# The bypass POST + kill-switch parity
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestBypassAndParity:
    def test_bypass_post_goes_async_when_enabled(self, d1_env, monkeypatch):
        """[B5] The Akamai bypass is a browser cloak rung inside the walk —
        its POST (payload 90 >= the async floor) submits to the async lane
        when enabled, and the bypass win still lands via the poll."""
        lane = _Lane().install(monkeypatch)
        saved = _cache_recorder(monkeypatch)
        # direct_http: submit 202, terminal poll returns the akamai block;
        # its bypass (cloak_none) submits on its own poll lane and wins.
        lane.poll_override["pl-1"] = [
            _r({"pending": True, "poll_after_s": 3}, 202),
            _r(dict(FAIL_AKAMAI)),
        ]
        lane.poll_override["pl-2"] = [
            _r({"pending": True, "poll_after_s": 3}, 202),
            _r(dict(SUCCESS_CLOAK)),
        ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("success") is True
        assert result.get("method") == "cloak_none"
        assert saved == ["cloak_none"]
        bypass_submits = [
            p for p in lane.async_posts() if p[1] == "cloak_none"
        ]
        assert bypass_submits, (
            f"RED: the bypass POST never hit /probe-single/async "
            f"(posts={lane.posts})"
        )
        assert "cloak_none error" not in result.get("rung_outcomes", [])

    def test_uc_rung_always_sent_full_census(self, d1_env, monkeypatch):
        """[wave-93.5] The uc switch is gone — the uc rung is ALWAYS sent:
        the full all-fail walk burns all 16 rungs INCLUDING uc_residential,
        every one via the async lane."""
        lane = _Lane().install(monkeypatch)

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        submitted = [m for _u, m, _t in lane.async_posts()]
        assert "uc_residential" in submitted, (
            f"RED: the uc rung never reached the wire (submitted={submitted})"
        )
        assert result.get("methods_tried")[-1] == "uc_residential"
        assert len(result.get("methods_tried", [])) == 16


# ═══════════════════════════════════════════════════════════════════════════
# Behavior pins
# ═══════════════════════════════════════════════════════════════════════════


class TestBehaviorPins:
    def test_probe_single_rung_stays_sync(self, d1_env, monkeypatch):
        """probe_single_rung (the wave-67 reverify floor) posts /probe-single
        — NOT the async route — exactly once, even with async enabled, and
        surfaces transport failures as the transport_error dict."""
        posts: list[str] = []

        def fake_post(url, json=None, timeout=None):
            posts.append(url)
            raise _infra_exc("504")

        def fake_get(url, timeout=None):
            raise AssertionError("probe_single_rung must never poll")

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt.httpx, "get", fake_get)

        res = pt.probe_single_rung(
            "https://pin.example/p/1", "fingerprint_chrome_none"
        )

        assert posts == [f"{BS}/probe-single"], f"RED/pin: posts={posts}"
        assert res.get("success") is False
        assert "transport_error" in res
        assert "504" in res["transport_error"]

    def test_max_steps_budget_counts_rungs_not_attempts(
        self, d1_env, monkeypatch
    ):
        """max_steps=2 + persistent 504s → the walk spends TWO rungs and
        the wire carries EXACTLY TWO POSTs (one per rung — no retry layer,
        the budget counts rungs and each rung is one exchange)."""
        posts: list = []

        def fake_post(url, json=None, timeout=None):
            posts.append((url, (json or {}).get("method")))
            raise _infra_exc("504")

        monkeypatch.setattr(pt.httpx, "post", fake_post)

        result = _probe(f"https://{_domain()}/p/x", max_steps=2)

        assert result.get("probe_failed") is True
        assert result["methods_tried"] == [
            "direct_http",
            "fingerprint_chrome_none",
        ], (
            f"RED: the budget spent {result.get('methods_tried')} — retries "
            "must not consume rung slots"
        )
        assert result["rung_outcomes"] == [
            "direct_http error",
            "fingerprint_chrome_none error",
        ]
        assert len(posts) == 2, f"one POST per rung (posts={posts})"
