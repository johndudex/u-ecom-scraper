"""[wave-93.3 D1] Probe worker: async rung submit+poll + bounded gateway retry.

RCA (the Dec-2026 gateway cut): an idle browser_service gateway kills any
single HTTP request that outlives ~60s — every 90s/300s probe rung's POST
died with a 504 BEFORE the probe finished, and the ladder read the cut as a
rung failure (wave-96's wedge census showed exactly this shape at scale).
D1 adds two worker-side repairs behind call-time envs (both default-OFF =
byte-identical legacy):

- bounded gateway retry (``SCRAPER_PROBE_GW_RETRY_N``): a sync POST cut by
  502/504 pre-payload is retried N times inside the SAME client deadline;
  uc (300s payload) is excluded — its cut is expected, a retry cannot save
  it; ``httpx.TimeoutException`` is NEVER retried (a client-deadline cut is
  a real measurement of the wall);
- async lane (``SCRAPER_PROBE_ASYNC``): eligible rungs (payload timeout >=
  ``SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S``, default 55) submit
  ``POST /probe-single/async`` (committed 202 + poll_id) and poll
  ``GET /probe-single/poll/{id}`` — short requests, nothing long-lived for
  the gateway to cut. Terminal poll responses REPLAY the original status
  code (B1), so ``raise_for_status() + json()`` — and therefore the
  downstream infra/site classification — is byte-identical to the sync
  path. Submit 404/501 latches the process (``_ASYNC_UNAVAILABLE``) to the
  legacy sync path; 429 re-raises AS-IS so the outer 429-park precedence
  wins unchanged; transport/timeout on the submit NEVER re-POSTs (the
  double-launch guard).

INVARIANTS pinned here: the rung census/methods_tried/infra-streak
accounting stays in _try_single_step's untouched outer code — one census
line, one methods_tried entry, ONE infra bump per rung regardless of
retries or polls; ``probe_single_rung`` stays sync; with
``GW_RETRY_N=0`` there is EXACTLY ONE ``httpx.post`` and zero behavioral
difference; max_steps counts rungs, not HTTP attempts.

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

INFRA_ABORT_ENV = "SCRAPER_PROBE_INFRA_ABORT_N"
ASYNC_ENV = "SCRAPER_PROBE_ASYNC"
ASYNC_MIN_TIMEOUT_ENV = "SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S"
POLL_INTERVAL_ENV = "SCRAPER_PROBE_ASYNC_POLL_INTERVAL_S"
POLL_TOLERANCE_ENV = "SCRAPER_PROBE_ASYNC_POLL_TOLERANCE"
GW_RETRY_ENV = "SCRAPER_PROBE_GW_RETRY_N"
GW_BACKOFF_ENV = "SCRAPER_PROBE_GW_RETRY_BACKOFF_S"
GW_MAX_PAYLOAD_ENV = "SCRAPER_PROBE_GW_RETRY_MAX_PAYLOAD_S"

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
        ASYNC_ENV,
        ASYNC_MIN_TIMEOUT_ENV,
        POLL_INTERVAL_ENV,
        POLL_TOLERANCE_ENV,
        GW_RETRY_ENV,
        GW_BACKOFF_ENV,
        GW_MAX_PAYLOAD_ENV,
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
    def test_async_disabled_is_single_legacy_post(self, d1_env, monkeypatch):
        """SCRAPER_PROBE_ASYNC unset + GW_RETRY_N unset → EXACTLY ONE
        httpx.post to /probe-single, ZERO GETs — the byte-identical legacy
        rung (the wave-96 wedge shape: 504 → one infra bump → abort at N)."""
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.submit_override["direct_http"] = _infra_exc("504")
        lane.sync_override["direct_http"] = _infra_exc("504")

        result = _probe(f"https://{_domain()}/p/x")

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
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")

    def test_async_off_single_bump_via_retry_disabled(self, d1_env, monkeypatch):
        """Explicitly SCRAPER_PROBE_ASYNC=0 + GW_RETRY_N=0 + 504 → exactly
        one POST, one bump (legacy shape — the retry layer inert)."""
        monkeypatch.setenv(ASYNC_ENV, "0")
        monkeypatch.setenv(GW_RETRY_ENV, "0")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.sync_override["direct_http"] = _infra_exc("504")

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert len(lane.posts) == 1
        assert lane.gets == []
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")


# ═══════════════════════════════════════════════════════════════════════════
# The async lane (SCRAPER_PROBE_ASYNC=1)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestAsyncLane:
    def test_gateway_cut_rung_verdict_survives_via_poll(self, d1_env, monkeypatch):
        """THE fix: async on, submit → 202 poll_id, one pending poll, then a
        terminal 200 success → the rung verdict lands, the cache is stamped,
        the census records the SUCCESS line once, zero infra bump."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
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
        bump → the walk aborts at N=1 (byte-identical classification)."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.poll_override["pl-1"] = [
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
            "[PROBE-FAILED 0/1 browser_unavailable]"
        ), "RED: a replayed 504 must classify as INFRA (streak bump → abort)"
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]
        assert len(lane.async_posts()) == 1
        assert len(lane.gets) == 1

    def test_poll_deadline_single_bump(self, d1_env, monkeypatch):
        """Polls pending forever → the poll deadline (client − 15) raises
        ReadTimeout → ONE census line, ONE methods_tried entry, ONE bump
        (abort at N=1 proves the bump is single)."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        clock = _FakeClock()
        monkeypatch.setattr(pt.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(pt.time, "sleep", clock.sleep)
        lane = _Lane().install(monkeypatch)
        lane.poll_override["pl-1"] = [
            _r({"pending": True, "poll_after_s": 3}, 202)
        ] * 500

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")
        assert result["methods_tried"] == ["direct_http"], (
            "RED: the walk burned past the deadline rung — the poll loop "
            "never raised at the deadline"
        )
        assert result["rung_outcomes"] == ["direct_http error"]
        assert len(lane.async_posts()) == 1
        assert len(lane.gets) > 1

    def test_expired_poll_entry_is_infra_class(self, d1_env, monkeypatch):
        """Poll → 404 expired:true → ReadTimeout ("async probe entry expired
        server-side") → the same single-bump infra shape."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.poll_override["pl-1"] = [
            _r({"success": False, "pending": False, "expired": True}, 404)
        ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]
        assert len(lane.gets) == 1

    def test_poll_transport_streak_raises_last(self, d1_env, monkeypatch):
        """POLL_TOLERANCE consecutive poll transport errors → the LAST one
        raises (infra class) — one submit, tolerance GETs, single bump."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.poll_override["pl-1"] = [
            _infra_exc("refused"),
            _infra_exc("refused"),
            _infra_exc("refused"),
        ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]
        assert len(lane.async_posts()) == 1
        assert len(lane.gets) == 3, "two transport polls tolerated, third raised"

    def test_submit_429_parks_and_never_polls(self, d1_env, monkeypatch):
        """Submit 429 re-raises AS-IS → the outer 429-park precedence wins
        unchanged: throttled verdict, ZERO GETs, no census entry, no bump."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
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
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "0")
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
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
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "0")
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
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
# Bounded gateway retry (SCRAPER_PROBE_GW_RETRY_N)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestGatewayRetry:
    def test_retry_504_then_success_stamps_cache_no_infra(
        self, d1_env, monkeypatch
    ):
        """GW_RETRY_N=2, POST1 → 504, POST2 → 200 success → exactly 2 POSTs,
        the success verdict lands, the cache is stamped, NO infra bump, and
        the census line is the SUCCESS path's."""
        monkeypatch.setenv(GW_RETRY_ENV, "2")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        saved = _cache_recorder(monkeypatch)
        lane.sync_override["direct_http"] = [
            _infra_exc("504"),
            _r(dict(SUCCESS_DIRECT)),
        ]

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("success") is True
        assert result.get("method") == "direct_http"
        assert result.get("probe_failed") is not True, "no infra bump"
        # the win stops the direct_http rung after ONE retry; the remaining
        # rungs (403 site-class) never qualify for a retry — 1 POST each.
        direct_posts = [p for p in lane.posts if p[1] == "direct_http"]
        assert len(direct_posts) == 2, f"1 cut + 1 retry (posts={lane.posts})"
        assert direct_posts[0][2] == pt.PROBE_TIMEOUT + 10, (
            "the first attempt keeps the full legacy client timeout"
        )
        fp_posts = [p for p in lane.posts if p[1] == "fingerprint_chrome_none"]
        assert len(fp_posts) == 1, "403 site-class outcomes do not retry"
        assert saved == ["direct_http"], "cache stamped on the post-retry win"
        assert not result.get("rung_outcomes"), (
            "the success primary carries no error census"
        )

    def test_retry_exhaustion_single_bump(self, d1_env, monkeypatch):
        """GW_RETRY_N=2, every attempt 504 → 3 POSTs, ONE census error line,
        ONE infra bump (abort at N=1 proves single)."""
        monkeypatch.setenv(GW_RETRY_ENV, "2")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.sync_override["direct_http"] = _infra_exc("504")

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")
        assert len(lane.posts) == 3, f"1 original + 2 retries (posts={lane.posts})"
        assert result["methods_tried"] == ["direct_http"]
        assert result["rung_outcomes"] == ["direct_http error"]

    def test_client_timeout_never_retried(self, d1_env, monkeypatch):
        """A client-deadline cut (httpx.ReadTimeout) is NEVER retried —
        exactly 1 POST even with retries available."""
        monkeypatch.setenv(GW_RETRY_ENV, "3")
        monkeypatch.setenv(INFRA_ABORT_ENV, "1")
        lane = _Lane().install(monkeypatch)
        lane.sync_override["direct_http"] = _infra_exc("timeout")

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["error"].startswith("[PROBE-FAILED 0/1 browser_unavailable]")
        assert len(lane.posts) == 1, f"RED: posts={lane.posts}"
        assert result["rung_outcomes"] == ["direct_http error"]

    def test_uc_payload_gw504_not_retried(self, d1_env, monkeypatch):
        """The uc rung's 300s payload exceeds GW_RETRY_MAX_PAYLOAD_S (120) —
        its gateway cut is the expected shape: NO retry (exactly ONE uc POST
        even with retries available), while a retry-qualified 90s rung cut
        DOES retry (direct_http: 1 + GW_RETRY_N=3 = 4 POSTs)."""
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setenv(GW_RETRY_ENV, "3")
        monkeypatch.setenv(INFRA_ABORT_ENV, "0")
        lane = _Lane().install(monkeypatch)
        lane.sync_override["direct_http"] = _infra_exc("504")
        lane.sync_override["uc_residential"] = _infra_exc("504")

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        assert result["methods_tried"][-1] == "uc_residential"
        assert result["rung_outcomes"][-1] == "uc_residential error"
        uc_posts = [p for p in lane.posts if p[1] == "uc_residential"]
        direct_posts = [p for p in lane.posts if p[1] == "direct_http"]
        assert len(uc_posts) == 1, (
            f"RED: the uc payload was retried ({len(uc_posts)} POSTs) — "
            "GW_RETRY_MAX_PAYLOAD_S must exclude the 300s payload"
        )
        assert len(direct_posts) == 4, (
            f"the 90s cut DID retry (posts={len(direct_posts)})"
        )
        assert len(lane.posts) == 4 + 14 + 1, (
            f"4 direct_http + 14 uncut rungs + 1 uc (posts={len(lane.posts)})"
        )

    def test_retry_backoff_capped_by_remaining_deadline(self, d1_env, monkeypatch):
        """Direct helper call: backoff AND each retry's own httpx timeout are
        capped by the remaining client deadline — the overall budget never
        grows. Tiny deadline (17s), GW_RETRY_N=2: attempt1 timeout 17 → 504
        → sleep min(15, 17) = 15 → attempt2 timeout 2 → 504 → sleep min(15,
        2) = 2 → budget exhausted (ReadTimeout, infra class)."""
        monkeypatch.setenv(GW_RETRY_ENV, "2")
        clock = _FakeClock()
        monkeypatch.setattr(pt.time, "monotonic", clock.monotonic)
        sleeps: list[float] = []
        monkeypatch.setattr(
            pt.time,
            "sleep",
            lambda seconds: sleeps.append(seconds) or clock.sleep(seconds),
        )
        attempt_timeouts: list = []

        def fake_post(url, json=None, timeout=None):
            attempt_timeouts.append(timeout)
            raise _infra_exc("504")

        monkeypatch.setattr(pt.httpx, "post", fake_post)

        with pytest.raises(httpx.ReadTimeout):
            pt._probe_rung_sync_retrying(
                {"url": "https://x.example/p/1", "method": "direct_http"},
                90,  # payload_timeout (<= GW_RETRY_MAX_PAYLOAD_S)
                17,  # client_timeout — the tiny overall budget
                BS,
                "direct_http",
            )

        assert attempt_timeouts == [17, 2], (
            f"RED: attempt timeouts {attempt_timeouts} — the retry attempt "
            "must shrink with the remaining budget"
        )
        assert sleeps == [15, 2], (
            f"RED: sleeps {sleeps} — backoff must be capped by the "
            "remaining client deadline"
        )


# ═══════════════════════════════════════════════════════════════════════════
# The bypass POST + kill-switch parity
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestBypassAndParity:
    def test_bypass_post_goes_async_when_enabled(self, d1_env, monkeypatch):
        """[B5] The Akamai bypass is a browser cloak rung inside the walk —
        its POST (payload 90 >= the async floor) submits to the async lane
        when enabled, and the bypass win still lands via the poll."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(INFRA_ABORT_ENV, "0")
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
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

    def test_uc_transport_zero_async_parity(self, d1_env, monkeypatch):
        """SCRAPER_UC_TRANSPORT=0 + async on → the uc rung is skipped BEFORE
        any POST: no uc method ever reaches the wire (kill-switch rollback
        stays ladder-identical under the async lane)."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
        monkeypatch.setenv(INFRA_ABORT_ENV, "0")
        lane = _Lane().install(monkeypatch)

        result = _probe(f"https://{_domain()}/p/x")

        assert result.get("probe_failed") is True
        submitted = [m for _u, m, _t in lane.async_posts()]
        assert not any(m.startswith("uc_") for m in submitted), (
            f"RED: the uc rung reached the wire under the kill switch "
            f"(submitted={submitted})"
        )
        assert not any(m.startswith("uc_") for m in result.get("methods_tried", []))
        assert len(result.get("methods_tried", [])) == 15


# ═══════════════════════════════════════════════════════════════════════════
# Behavior pins
# ═══════════════════════════════════════════════════════════════════════════


class TestBehaviorPins:
    def test_probe_single_rung_stays_sync(self, d1_env, monkeypatch):
        """probe_single_rung (the wave-67 reverify floor) posts /probe-single
        — NOT the async route — exactly once, even with async enabled, and
        surfaces transport failures as the transport_error dict."""
        monkeypatch.setenv(ASYNC_ENV, "1")
        monkeypatch.setenv(GW_RETRY_ENV, "3")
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
        """max_steps=2 + GW_RETRY_N=2 + persistent 504s → the walk spends
        TWO rungs (the budget counts rungs, not HTTP attempts) while the
        wire carries 2 rungs x (1 original + 2 retries) = 6 POSTs."""
        monkeypatch.setenv(GW_RETRY_ENV, "2")
        monkeypatch.setenv(INFRA_ABORT_ENV, "0")  # abort off: budget stops it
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
        assert len(posts) == 6, (
            f"2 rungs x (1 + GW_RETRY_N=2 retries) POSTs (posts={posts})"
        )
