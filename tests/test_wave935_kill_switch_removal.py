"""[wave-93.5 PHASE A] Dead-switch tests for the kill-switch removal sweep.

Contract (build brief §TDD): for every removed revert-only toggle, set the
OLD env to its old kill value and assert the behavior EQUALS the default.
These tests are RED on the pre-removal tree (the switch still flips the
behavior away from the default) and GREEN after the removal lands.

Plus the R5 retention wiring pins (RETENTION_DAYS_TEAMS_DELIVERY_LOG:
settings default-equal + override positive).

Run (verified channel):
    docker compose exec -T django bash -c 'cd /app && PYTHONPATH=/app/webapp
    python -m pytest tests/test_wave935_kill_switch_removal.py -q'
"""

from __future__ import annotations

import json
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

# ═════════════════════════════════════════════════════════════════════════
# A2 — SCRAPER_PROBE_ASYNC: the async lane is ALWAYS-ON (Q1 intentional
# flip). Old kill value "0" must leave eligible rungs on the async lane.
# ═════════════════════════════════════════════════════════════════════════


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}
        self.headers = {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"{self.status_code}",
                request=SimpleNamespace(url="http://svc"),
                response=SimpleNamespace(status_code=self.status_code),
            )


class TestProbeAsyncDeadSwitch:
    def test_env_zero_eligible_rung_still_submits_async(self, monkeypatch):
        """SCRAPER_PROBE_ASYNC=0 (the old off) must NOT demote an eligible
        rung (payload timeout >= floor) to the sync POST — the lane is
        always-on post-removal."""
        from agents.tools import probe_tools as pt

        monkeypatch.setenv("SCRAPER_PROBE_ASYNC", "0")
        posts: list[str] = []
        gets: list[str] = []

        def fake_post(url, json=None, timeout=None):
            posts.append(url)
            if url.endswith("/probe-single/async"):
                return _Resp(202, {"poll_id": "abc", "poll_after_s": 1})
            return _Resp(200, {"success": True, "status_code": 200})

        def fake_get(url, timeout=None):
            gets.append(url)
            return _Resp(200, {"success": True, "status_code": 200, "title": "t"})

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt.httpx, "get", fake_get)
        monkeypatch.setattr(pt.time, "sleep", lambda s: None)

        out = pt._probe_exchange(
            {"url": "https://x.example/", "method": "uc_residential"},
            payload_timeout=300.0,  # eligible: >= the 55s floor
            client_timeout=360.0,
            service_url="http://svc",
            step_name="uc_residential",
        )
        assert posts and posts[0].endswith("/probe-single/async"), (
            f"async lane must own the eligible rung (posts={posts})"
        )
        assert out.get("success") is True
        assert gets, "the poll GET must run"

    def test_sub_floor_rung_still_takes_sync(self, monkeypatch):
        """Under the async floor the sync POST stays (unchanged default)."""
        from agents.tools import probe_tools as pt

        posts: list[str] = []

        def fake_post(url, json=None, timeout=None):
            posts.append(url)
            return _Resp(200, {"success": True})

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt.time, "sleep", lambda s: None)
        out = pt._probe_exchange(
            {"url": "https://x.example/", "method": "direct_http"},
            payload_timeout=10.0,
            client_timeout=30.0,
            service_url="http://svc",
            step_name="direct_http",
        )
        assert posts == ["http://svc/probe-single"]
        assert out.get("success") is True


# ═════════════════════════════════════════════════════════════════════════
# A3 — SCRAPER_PROBE_GW_RETRY_N: the retry loop is deleted. With the old
# non-default value the 502-cut sync rung POST must fire EXACTLY ONCE.
# ═════════════════════════════════════════════════════════════════════════


def _status_exc(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"{status} cut",
        request=SimpleNamespace(url="http://svc/probe-single"),
        response=SimpleNamespace(status_code=status, headers={}),
    )


class TestGatewayRetryDeadSwitch:
    def test_gw_retry_env_two_still_single_post_on_502(self, monkeypatch):
        from agents.tools import probe_tools as pt

        monkeypatch.setenv("SCRAPER_PROBE_GW_RETRY_N", "2")
        posts: list[str] = []

        def fake_post(url, json=None, timeout=None):
            posts.append(url)
            raise _status_exc(502)

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt.time, "sleep", lambda s: None)

        with pytest.raises(httpx.HTTPStatusError):
            pt._probe_exchange(
                {"url": "https://x.example/", "method": "direct_http"},
                payload_timeout=10.0,
                client_timeout=60.0,
                service_url="http://svc",
                step_name="direct_http",
            )
        assert len(posts) == 1, (
            f"the gateway-cut retry loop is gone — ONE post expected, "
            f"got {len(posts)}"
        )

    def test_transport_error_never_retried(self, monkeypatch):
        from agents.tools import probe_tools as pt

        monkeypatch.setenv("SCRAPER_PROBE_GW_RETRY_N", "3")
        posts: list[str] = []

        def fake_post(url, json=None, timeout=None):
            posts.append(url)
            raise httpx.ConnectError("refused")

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        with pytest.raises(httpx.ConnectError):
            pt._probe_exchange(
                {"url": "https://x.example/", "method": "direct_http"},
                payload_timeout=10.0,
                client_timeout=60.0,
                service_url="http://svc",
                step_name="direct_http",
            )
        assert len(posts) == 1


# ═════════════════════════════════════════════════════════════════════════
# A4 — SCRAPER_PROBE_INFRA_ABORT_N: the 0-disables read dies; the abort
# itself stays at the default 4. Old kill value "0" must still abort at 4.
# ═════════════════════════════════════════════════════════════════════════


def _no_captcha(data):
    return {
        "captcha_detected": False,
        "captcha_type": "",
        "confidence": 0.0,
        "reasoning": "stub",
    }


def _infra_504() -> Exception:
    return httpx.HTTPStatusError(
        "504 gateway deadline (executor wait_for)",
        request=SimpleNamespace(url="http://bs/probe-single"),
        response=SimpleNamespace(status_code=504, headers={}),
    )


def _exc_post(exc: Exception):
    def fake_post(url, json=None, timeout=None):
        raise exc

    return fake_post


@pytest.mark.django_db
class TestInfraAbortDeadSwitch:
    def test_env_zero_still_aborts_at_default_four(self, monkeypatch):
        from agents.tools import probe_tools as pt

        monkeypatch.setenv("SCRAPER_PROBE_INFRA_ABORT_N", "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_504()))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(
            "https://w935infra.example.com/p/x", job_id=0
        )
        assert result.get("probe_failed") is True
        assert len(result.get("methods_tried", [])) == 4, (
            "the 0-disables path is gone — the abort fires at the default 4 "
            f"(methods_tried={result.get('methods_tried')})"
        )


# ═════════════════════════════════════════════════════════════════════════
# A6 — BROWSER_SERVICE_HEALTH_URL: the override read dies; the URL is
# always DERIVED (fast-lane port swap on the resolved BROWSER_SERVICE_URL).
# ═════════════════════════════════════════════════════════════════════════


class TestHealthUrlDeadSwitch:
    def test_env_override_still_derived(self, monkeypatch):
        from agents.tools import browser_http as bh

        monkeypatch.setenv(
            "BROWSER_SERVICE_HEALTH_URL", "http://legacy.example:8001/health"
        )
        monkeypatch.setattr(
            bh,
            "_dj_settings",
            SimpleNamespace(
                BROWSER_SERVICE_HEALTH_URL="http://legacy.example:8001/health"
            ),
            raising=False,
        )
        expected = bh._swap_url_port(
            f"{bh.BROWSER_SERVICE_URL}/health", bh.FAST_HEALTH_PORT
        )
        assert bh._health_url() == expected, (
            "the explicit override must be gone — the URL is derived"
        )

    def test_setting_override_still_derived(self, monkeypatch):
        from agents.tools import browser_http as bh

        monkeypatch.delenv("BROWSER_SERVICE_HEALTH_URL", raising=False)
        monkeypatch.setattr(
            bh,
            "_dj_settings",
            SimpleNamespace(BROWSER_SERVICE_HEALTH_URL="http://pin.example/health"),
            raising=False,
        )
        expected = bh._swap_url_port(
            f"{bh.BROWSER_SERVICE_URL}/health", bh.FAST_HEALTH_PORT
        )
        assert bh._health_url() == expected


# ═════════════════════════════════════════════════════════════════════════
# A14 — HEALTH_STRICT: the strict gate dies (the bs echo died in PHASE B).
# Old kill value "1" must keep degraded+browsable healthy.
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.real_health_gates
class TestHealthStrictDeadSwitch:
    def test_strict_env_degraded_browsable_still_healthy(self, monkeypatch):
        from agents.tools import browser_http as bh

        monkeypatch.setenv("HEALTH_STRICT", "1")
        # HEALTH_STRICT was read at IMPORT time — simulate today's resolved
        # value so the pre-removal tree exercises its strict branch. raising
        # =False keeps the test valid once the constant is deleted.
        if hasattr(bh, "HEALTH_STRICT"):
            monkeypatch.setattr(bh, "HEALTH_STRICT", True)

        def fake_get(url, timeout=None):
            return _Resp(200, {"status": "degraded", "browsable": True})

        monkeypatch.setattr(bh.httpx, "get", fake_get)
        assert bh.browser_service_healthy() is True, (
            "HEALTH_STRICT=1 must not demote degraded+browsable anymore"
        )


# ═════════════════════════════════════════════════════════════════════════
# A7 — WORKER_LOST_RESCUE master: the off-path dies (the MAX poison cap
# stays). Old kill value "0" must still rescue WITH the tokens.
# ═════════════════════════════════════════════════════════════════════════


try:
    from billiard.exceptions import WorkerLostError as _BilliardWorkerLost
except ImportError:  # pragma: no cover
    _BilliardWorkerLost = None

_RUN_SENDER = "scraper.tasks.run_scrape_task"


def _make_running_job(**kw):
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(
        url=kw.pop("url", "https://w935rescue.example.com/p/1"),
        status=ScrapeJob.STATUS_RUNNING,
        **kw,
    )


def _fire_death(job, exc, sender=_RUN_SENDER):
    import scraper.tasks as wt

    wt._on_task_process_death(
        sender=SimpleNamespace(name=sender),
        task_id="dead-beef-w935",
        args=[job.id],
        exception=exc,
    )


@pytest.mark.django_db
class TestWorkerLostRescueDeadSwitch:
    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr("django.db.close_old_connections", lambda: None)

    def test_env_zero_still_rescues_with_tokens(self, monkeypatch):
        if _BilliardWorkerLost is None:  # pragma: no cover
            pytest.skip("billiard unavailable")
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("WORKER_LOST_RESCUE", "0")
        dispatched = []
        monkeypatch.setattr(
            wt, "dispatch_scrape_job", lambda jid, **kw: dispatched.append(jid)
        )

        job = _make_running_job()
        _fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING, (
            "WORKER_LOST_RESCUE=0 no longer disables the rescue"
        )
        assert job.redispatch_count == 1
        assert "[WORKER-LOST-OOM]" in (job.error_message or "")
        assert dispatched == [job.id]


# ═════════════════════════════════════════════════════════════════════════
# A8 — BROWSER_PREFLIGHT_AT_CLAIM: the off-path dies. Old kill value "0"
# must still park the row at claim when /health is definitively unhealthy.
# ═════════════════════════════════════════════════════════════════════════

_PREFLIGHT_JOB_URL = "https://w935preflight.example.com/p/1"


class _RecordingLock:
    def __init__(self):
        self.acquires: list[tuple[int, str]] = []
        self.releases: list[tuple[int, str]] = []

    def acquire(self, job_id, owner):
        self.acquires.append((job_id, owner))
        return True

    def release(self, job_id, owner):
        self.releases.append((job_id, owner))

    def renew(self, job_id, owner):
        return True

    def is_held(self, job_id):
        return bool(self.acquires) and not self.releases


@pytest.fixture(autouse=True)
def _quiet_finalize_w935(monkeypatch):
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)


@pytest.mark.django_db
class TestPreflightDeadSwitch:
    def test_env_zero_still_parks_at_claim(self, monkeypatch):
        import scraper.tasks as wt
        from agents.tools import browser_http as bh
        from scraper.models import ScrapeJob

        monkeypatch.setenv("BROWSER_PREFLIGHT_AT_CLAIM", "0")

        park_calls: list[tuple[int, str]] = []
        lock = _RecordingLock()
        real_park = bh.park_job_for_browser_service

        def recording_park(job_id, reason):
            park_calls.append((job_id, reason))
            return real_park(job_id, reason)

        monkeypatch.setattr(wt, "JobExecutionLock", lambda *a, **k: lock)
        monkeypatch.setattr(wt, "_admission_gate", lambda job, rescrape=False: False)
        monkeypatch.setattr(
            wt, "_route_job_lane", lambda job, **kw: (_ for _ in ()).throw(
                AssertionError("the graph must never start on a parked claim")
            )
        )
        monkeypatch.setattr(wt, "_exec_heartbeat_loop", lambda *a, **k: None)
        monkeypatch.setattr(wt, "_worker_alive_loop", lambda *a, **k: None)
        monkeypatch.setattr(bh, "browser_service_healthy", lambda: False)
        monkeypatch.setattr(bh, "park_job_for_browser_service", recording_park)

        job = ScrapeJob.objects.create(url=_PREFLIGHT_JOB_URL)
        wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_BROWSER_UNAVAILABLE, (
            "BROWSER_PREFLIGHT_AT_CLAIM=0 no longer skips the claim preflight"
        )
        assert len(park_calls) == 1 and park_calls[0][0] == job.id
        owner = lock.acquires[0][1]
        assert lock.releases == [(job.id, owner)]


# ═════════════════════════════════════════════════════════════════════════
# A9 — SCRAPER_SITE_HISTORY_FLIP: the off-path dies. Old kill value "0"
# must still derive the flip signal (DB-free fake ORM).
# ═════════════════════════════════════════════════════════════════════════


class _FakeQS:
    # rows are variable-length tuples ordered newest-first (id DESC):
    #   (url, status, error_message[, created_at[, scraping_method]])
    _FIELD_INDEX = {
        "url": 0,
        "status": 1,
        "error_message": 2,
        "created_at": 3,
        "scraping_method": 4,
    }

    def __init__(self, rows):
        self._rows = rows

    def order_by(self, *args, **kwargs):  # rows arrive pre-ordered id DESC
        return self

    def values_list(self, *fields, flat=False):
        if flat:
            return [r[0] for r in self._rows]
        idxs = [self._FIELD_INDEX[f] for f in fields]
        return [
            tuple(r[i] if i < len(r) else None for i in idxs)
            for r in self._rows
        ]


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


def _install_fake_models(monkeypatch, rows):
    fake_mod = __import__("types").ModuleType("scraper.models")
    fake_mod.ScrapeJob = SimpleNamespace(objects=_FakeObjects(list(rows)))
    monkeypatch.setitem(sys.modules, "scraper.models", fake_mod)


# rows are (url, status, error_message), PRE-ORDERED newest-first (id DESC)
# — the REAL prod evidence vocabulary (wave-93 yeti rows, non-secret).
_FLIP_CLASS_A = (
    "Pipeline ended before execution (testing cascade exhausted without a "
    "passing run) — latest test verdict: FAIL (confidence=0.35)."
)
_FLIP_CLASS_A_2 = (
    "Pipeline ended before execution (testing cascade exhausted without a "
    "passing run) — latest test verdict: FAIL (confidence=0.20)."
)
_FLIP_CLASS_B = (
    "[PROBE-FAILED 0/15 captcha] all probe methods failed (direct_http "
    "error, fingerprint_chrome_none error, ...)"
)
_FLIP_ROWS = [
    ("https://www.w935flip.example.com/bags", "failed", _FLIP_CLASS_A),
    ("https://www.w935flip.example.com/bags", "failed", _FLIP_CLASS_A_2),
    ("https://au.w935flip.example.com/dry", "failed", _FLIP_CLASS_B),
    ("https://www.w935flip.example.com/sea", "failed", _FLIP_CLASS_B),
]


class TestSiteHistoryFlipDeadSwitch:
    def test_env_zero_still_derives_flip_signal(self, monkeypatch):
        from agents import site_history as sh

        _install_fake_models(monkeypatch, _FLIP_ROWS)
        monkeypatch.setenv("SCRAPER_SITE_HISTORY_FLIP", "0")
        verdict = sh.site_history_flip_signal({
            "url": "https://www.w935flip.example.com/bags",
            "input_mode": "url_list",
        })
        assert isinstance(verdict, dict), (
            "SCRAPER_SITE_HISTORY_FLIP=0 no longer kills the signal"
        )
        assert verdict.get("source") == "site_history"
        assert verdict.get("block_jobs", 0) >= sh.MIN_BLOCK_JOBS


# ═════════════════════════════════════════════════════════════════════════
# A10 — RERUN_TRIAGE: permanently on; observe dies. Old kill values
# "off"/"observe" must behave exactly like the default "on".
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestRerunTriageDeadSwitch:
    def test_env_observe_still_stamps(self, monkeypatch, tmp_path):
        from django.conf import settings
        from scraper import triage as triage_mod
        from scraper.models import ScrapeJob

        monkeypatch.setenv("RERUN_TRIAGE", "observe")
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))

        class _Boom:
            def invoke(self, prompt):
                raise RuntimeError("llm down")

        import agents.llm as llm_mod

        monkeypatch.setattr(llm_mod, "get_small_llm", lambda **kw: _Boom())
        monkeypatch.setattr(
            triage_mod, "build_layer1_context", lambda job, prior: {}
        )

        job = ScrapeJob.objects.create(
            url="https://w935observe.example.com/p/1", status=ScrapeJob.STATUS_FAILED
        )
        lane = triage_mod.run_layer1_triage(job)
        job.refresh_from_db()
        assert lane == triage_mod.LANE_SELECTIVE, (
            "observe no longer suppresses the stamp"
        )
        assert job.triage_lane == triage_mod.LANE_SELECTIVE

    def test_env_off_lane_still_routed(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("RERUN_TRIAGE", "off")
        job = ScrapeJob.objects.create(
            url="https://w935route.example.com/p/1",
            status=ScrapeJob.STATUS_PENDING,
            triage_lane=ScrapeJob.LANE_PROJECT,
        )
        calls: list[str] = []
        monkeypatch.setattr(
            wt, "_run_graph_job", lambda job, **kw: calls.append("graph")
        )
        monkeypatch.setattr(
            wt, "_run_project_only_job", lambda job: calls.append("project")
        )
        wt._route_job_lane(job)
        assert calls == ["project"], (
            f"RERUN_TRIAGE=off no longer forces the graph path ({calls})"
        )


# ═════════════════════════════════════════════════════════════════════════
# A11 — WRITER_REPAIR_POLICY: always-on. Old kill value "off" must still
# derive "patch" on the full fix shape.
# ═════════════════════════════════════════════════════════════════════════


class TestRepairPolicyDeadSwitch:
    def test_env_off_full_shape_still_patch(self, monkeypatch):
        from agents import graph as dj_graph

        monkeypatch.setenv("WRITER_REPAIR_POLICY", "off")
        policy = dj_graph._derive_repair_policy(
            w24_fix=True,
            eow_active=True,
            remediation={"target": "mapping"},
            triage_patch=False,
            feedback_for_writer="",
        )
        assert policy == "patch", "WRITER_REPAIR_POLICY=off no longer forces legacy"

    def test_env_off_triage_patch_still_patch(self, monkeypatch):
        from agents import graph as dj_graph

        monkeypatch.setenv("WRITER_REPAIR_POLICY", "off")
        policy = dj_graph._derive_repair_policy(
            w24_fix=False,
            eow_active=False,
            remediation=None,
            triage_patch=True,
            feedback_for_writer="fix the price selector",
        )
        assert policy == "patch"


# ═════════════════════════════════════════════════════════════════════════
# A12 — SCRAPER_UC_TRANSPORT (django side): the gate dies in get_relay()
# and the walk. Old kill value "0" must still start the relay.
# ═════════════════════════════════════════════════════════════════════════


class TestUcTransportDeadSwitch:
    def test_env_zero_relay_still_starts(self, monkeypatch):
        import src.uc_relay as uc_relay

        started = []

        class _FakeRelay:
            def __init__(self, host, port, user, pw):
                self.port = 47001
                self.started = False

            def start(self):
                self.started = True
                started.append(self)

            def stop(self):
                pass

        monkeypatch.setattr(uc_relay, "ResidentialAuthRelay", _FakeRelay)
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        uc_relay.stop_relay()
        uc_relay.set_credential_loader(
            lambda: ("resid.example", 22225, "u", "p")
        )
        try:
            monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
            relay = uc_relay.get_relay()
            assert relay is not None, (
                "SCRAPER_UC_TRANSPORT=0 no longer disables the relay"
            )
            assert started, "the relay start must have run"
            assert uc_relay.get_relay_port() == relay.port
        finally:
            uc_relay.stop_relay()
            uc_relay.set_credential_loader(None)


# ═════════════════════════════════════════════════════════════════════════
# A13 — SCRAPER_TRANSPORT_REVERIFY: the off-path dies. Old kill value "0"
# must still re-verify the re-entry pick's transport (S1 harness).
# ═════════════════════════════════════════════════════════════════════════

_S1_SLUG = "w935-reverify-example-com"
_S1_SAMPLE_URL = "https://w935-reverify.example.com/p/sample-1"
_S1_BLOCK = {"success": False, "status_code": 403, "blocked": True}
_S1_CLEAN = {"success": True, "status_code": 200, "title": "Sample Product"}


def _s1_reentry_state(**over):
    st = {
        "job_id": 431,
        "site_slug": _S1_SLUG,
        "skip_approvals": True,
        "url": _S1_SAMPLE_URL,
        "scraper_analysis": {"strategy": "http_requests", "proxy_tier": "none"},
        "test_report": {
            "overall_assessment": "FAIL",
            "crash_error": "403 Forbidden on rung 1 (plain requests)",
        },
        "probe_result": {
            "connectivity": {
                "method_that_worked": "fingerprint_chrome_residential"
            }
        },
        "strategies_tried": [],
    }
    st.update(over)
    return st


@pytest.fixture()
def _s1_env(tmp_path, monkeypatch):
    from datetime import timedelta

    from agents.tools import probe_tools as pt

    graph = pytest.importorskip("agents.graph")
    ws = tmp_path / "workspace" / _S1_SLUG
    ws.mkdir(parents=True)
    monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
    monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: None)
    monkeypatch.setattr(
        graph,
        "_enforce_anti_bot_strategy",
        lambda analysis, slug, filename: analysis,
    )
    monkeypatch.setattr(
        graph, "_apply_listing_seed_strategy", lambda analysis, state: analysis
    )

    def fake_derive(state):
        return {
            "strategy": "http_navigation",
            "proxy_tier": "residential",
            "connectivity": {
                "method_that_worked": "fingerprint_chrome_residential"
            },
            "strategy_justification": "test fixture pick",
        }

    monkeypatch.setattr(graph, "_derive_strategy", fake_derive)

    class FakeProbe:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls: list[tuple[str, str]] = []

        def __call__(self, url, method, job_id=0, timeout_s=90):
            self.calls.append((method, url))
            if self.responses:
                return dict(self.responses.pop(0))
            return dict(_S1_CLEAN)

    probe = FakeProbe([])
    monkeypatch.setattr(pt, "probe_single_rung", probe)
    return {
        "probe": probe,
        "ws": ws,
        "graph": graph,
        "cfg": {
            "configurable": {
                "task_deadline": __import__("django.utils.timezone", fromlist=[
                    "timezone"
                ]).now() + timedelta(seconds=20000)
            }
        },
    }


class TestTransportReverifyDeadSwitch:
    def test_env_zero_still_reverifies(self, _s1_env, monkeypatch):
        graph = _s1_env["graph"]
        monkeypatch.setenv("SCRAPER_TRANSPORT_REVERIFY", "0")
        _s1_env["probe"].responses = [dict(_S1_BLOCK), dict(_S1_CLEAN)]
        out = graph._decide_strategy(_s1_reentry_state())
        assert _s1_env["probe"].calls, (
            "SCRAPER_TRANSPORT_REVERIFY=0 no longer skips the re-verify probe"
        )
        assert getattr(out, "goto", None) == "code_writer"


# ═════════════════════════════════════════════════════════════════════════
# B10 — SCRAPER_PROBE_LADDER_RESTART: the off-path dies. Old kill value "0"
# must still re-walk the cache-skipped cheap prefix (wave-71 harness).
# ═════════════════════════════════════════════════════════════════════════


class TestLadderRestartDeadSwitch:
    def test_env_zero_still_restarts_to_direct_http(self, monkeypatch):
        from agents.tools import probe_tools as pt

        URL = "https://w935storm.example.com/"
        CACHED = "playwright_residential"
        monkeypatch.setattr(
            pt, "_save_probe_cache", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            pt,
            "_verify_captcha_free",
            lambda data: {"captcha_detected": False, "confidence": 1.0},
        )
        monkeypatch.setattr(
            pt,
            "_get_cached_method",
            lambda domain: {"method": CACHED, "needs_akamai_bypass": False},
        )
        monkeypatch.setenv("SCRAPER_PROBE_LADDER_RESTART", "0")
        calls: list[str] = []

        def _resp(payload, status=200):
            r = SimpleNamespace(status_code=status)
            r.json = lambda: payload
            r.raise_for_status = lambda: None
            return r

        def fake_post(url, json=None, timeout=None):
            method = (json or {}).get("method", "?")
            calls.append(method)
            if method == "direct_http":
                return _resp({
                    "success": True,
                    "status_code": 200,
                    "blocked": False,
                    "body_length": 9000,
                    "title": "Shop",
                })
            return _resp({"success": False, "status_code": 403, "blocked": True})

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        result = pt.run_probe_with_captcha_check(URL, job_id=0)
        assert calls[0] == CACHED
        assert "direct_http" in calls, (
            "SCRAPER_PROBE_LADDER_RESTART=0 no longer suppresses the restart"
        )
        assert result.get("success") is True


# ═════════════════════════════════════════════════════════════════════════
# B1/B2 — ADMISSION_*: the off-paths die. Old kill value "0" must still
# judge at the gate and still promote parked rows in the resumer.
# ═════════════════════════════════════════════════════════════════════════


def _admission_probe() -> dict:
    return {
        "success": False,
        "probe_failed": True,
        "rung_outcomes": [
            "direct_http http=403 akamai",
            "fingerprint_chrome_none http=403",
            "playwright_none captcha",
        ],
    }


@pytest.mark.django_db
class TestAdmissionDeadSwitch:
    def test_probe_enabled_zero_still_judges(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("ADMISSION_PROBE_ENABLED", "0")
        probe_calls: list[str] = []
        monkeypatch.setattr(
            wt,
            "_admission_conviction_probe",
            lambda url, job_id=0: (probe_calls.append(url) or _admission_probe()),
        )
        monkeypatch.setattr(
            wt, "_publish_job_status", lambda jid, status: None
        )
        job = ScrapeJob.objects.create(
            url="https://w935admit.example.com/shop",
            status=ScrapeJob.STATUS_PENDING,
        )
        assert wt._admission_gate(job, rescrape=False) is True, (
            "ADMISSION_PROBE_ENABLED=0 no longer skips the gate"
        )
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PARKED
        assert probe_calls, "the conviction probe must have run"

    def test_resume_enabled_zero_still_promotes(self, monkeypatch):
        import time as _time

        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("ADMISSION_RESUME_ENABLED", "0")
        monkeypatch.setattr(
            wt, "dispatch_scrape_job", lambda jid, **kw: None
        )
        monkeypatch.setattr(
            "agents.tools.browser_http.cancel_scrape",
            lambda job_id: {"requested": True, "flagged": []},
            raising=False,
        )
        monkeypatch.setattr(
            wt,
            "_parked_site_probe",
            lambda url, job_id=0, full=False: {
                "success": True,
                "method": "direct_http",
            },
        )
        job = ScrapeJob.objects.create(
            url="https://w935resume.example.com/shop",
            status=ScrapeJob.STATUS_PARKED,
            error_message="[admission] walled",
        )
        ScrapeJob.objects.filter(pk=job.pk).update(
            last_parked_at=_time.time() - 0.1 * 3600
        )
        job.refresh_from_db()
        wt.resume_parked_jobs.__wrapped__()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING, (
            "ADMISSION_RESUME_ENABLED=0 no longer skips the resumer"
        )


# ═════════════════════════════════════════════════════════════════════════
# B7 — LANE1_CODE_PATCH: the off-path dies. Old kill value "0" must still
# run the lane-1 patch cycle (wave-85 harness, tester stubbed).
# ═════════════════════════════════════════════════════════════════════════

_L1_URL = "https://w935-lane1.example/products"
_L1_SLUG = "w935-lane1-example"
_L1_PROD_KEY = f"scrapers/{_L1_SLUG}/scraper.py"
_L1_PRIOR_KEY = f"scrapers/{_L1_SLUG}/output_2026-11-01_000000.json"
_L1_PRIOR_ROWS = {
    "products": [
        {"title": "A", "price": 1.0, "legacy_extra": "x"},
        {"title": "B", "price": 2.0, "legacy_extra": "y"},
    ]
}
_L1_FRESH_ROWS = {
    "products": [
        {"title": "A", "price": 1.0},
        {"title": "B", "price": 2.0},
    ]
}
_L1_SCRAPER_SOURCE = '''\
import json

OUTPUT_KEY = "products"
output = {"products": [
    {"title": "A", "price": 1.0, "legacy_extra": "x"},
    {"title": "B", "price": 2.0, "legacy_extra": "y"},
]}

f = open("output_example.json", "w")
json.dump(output, f, indent=2)
'''


class _FakeFM:
    def __init__(self, initial=None):
        self.files = {
            k: (v if isinstance(v, str) else json.dumps(v))
            for k, v in (initial or {}).items()
        }
        self.writes: list[str] = []

    def install(self, monkeypatch):
        import src.artifacts as artifacts

        for name in (
            "write", "write_text", "write_json", "read", "read_text",
            "read_json", "exists", "list_keys", "latest_output_key", "delete",
        ):
            monkeypatch.setattr(artifacts, name, getattr(self, f"_{name}"))

    def _write(self, key, data, timeout=None):
        text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
        self.files[key] = text
        self.writes.append(key)
        return len(text)

    def _write_text(self, key, text, timeout=None):
        return self._write(key, text)

    def _write_json(self, key, obj, timeout=None):
        return self._write(key, json.dumps(obj, indent=2, ensure_ascii=False))

    def _read(self, key, timeout=None):
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key].encode("utf-8")

    def _read_text(self, key, timeout=None):
        return self._read(key, timeout=timeout).decode("utf-8")

    def _read_json(self, key, timeout=None):
        return json.loads(self._read_text(key, timeout=timeout))

    def _exists(self, key, timeout=None):
        return key in self.files

    def _list_keys(self, prefix=""):
        return sorted(k for k in self.files if k.startswith(prefix))

    def _latest_output_key(self, slug):
        keys = [
            k
            for k in self._list_keys(f"scrapers/{slug}/")
            if k.split("/")[-1].startswith("output_") and k.endswith(".json")
        ]
        return sorted(keys)[-1] if keys else None

    def _delete(self, key, timeout=None):
        return self.files.pop(key, None) is not None


@pytest.mark.django_db
class TestLane1DeadSwitch:
    def test_env_zero_patch_cycle_still_runs(self, monkeypatch, tmp_path):
        from datetime import datetime
        from datetime import timezone as dt_tz

        from scraper import models
        from scraper import tasks as wt

        monkeypatch.setenv("LANE1_CODE_PATCH", "0")
        models.Site.objects.create(
            url=_L1_URL,
            slug=_L1_SLUG,
            status="complete",
            has_scraper=True,
            default_scraper_path=_L1_PROD_KEY,
            scraping_method="playwright",
        )
        prior = models.ScrapeJob.objects.create(
            url=_L1_URL,
            status=models.ScrapeJob.STATUS_COMPLETED,
            input_mode="list_page",
            page_type="product",
            target_fields=["title", "price", "legacy_extra"],
            output_file=_L1_PRIOR_KEY,
            product_count=2,
            completed_at=datetime(2026, 11, 1, tzinfo=dt_tz.utc),
        )
        fm = _FakeFM({_L1_PRIOR_KEY: _L1_PRIOR_ROWS})
        fm.files[_L1_PROD_KEY] = _L1_SCRAPER_SOURCE
        fm.install(monkeypatch)
        job = models.ScrapeJob.objects.create(
            url=_L1_URL,
            status=models.ScrapeJob.STATUS_RUNNING,
            input_mode="list_page",
            page_type="product",
            target_fields=["title", "price"],
            parent_job=prior,
            triage_lane="1_project",
            fields_unavailable=[],
            notes="",
        )

        import scraper.scraper_exec as se

        calls: list[dict] = []

        def _stub(site, scraper_key=None, timeout_seconds=None, cli_args=None):
            calls.append({"scraper_key": scraper_key})
            return (_L1_FRESH_ROWS, 2, None)

        monkeypatch.setattr(se, "run_existing_scraper", _stub)
        from unittest.mock import patch as _mock_patch

        with _mock_patch.object(wt, "dispatch_scrape_job"):
            from django.test.utils import override_settings

            with override_settings(PROJECT_ROOT=str(tmp_path)):
                wt._run_project_only_job(job)
        job.refresh_from_db()
        assert calls, "the tester must run on the patched candidate"
        assert job.status == models.ScrapeJob.STATUS_COMPLETED, job.error_message
        decision = json.loads(
            fm.files[f"scrapers/{_L1_SLUG}/analysis/triage_decision.json"]
        )
        block = decision.get("wave85_patch") or {}
        assert block.get("attempted") is True, (
            "LANE1_CODE_PATCH=0 no longer suppresses the patch cycle"
        )


# ═════════════════════════════════════════════════════════════════════════
# B5 — FINALIZE_REARM_ENABLED: the off-path dies. Old kill value "0" must
# still re-arm once and adopt (wave-74 flagship harness).
# ═════════════════════════════════════════════════════════════════════════

_REARM_SLUG = "w935-spot-example"
_REARM_URL = "https://w935spot.example/"


def _rearm_good_rows(n=3):

    return [
        {
            "title": f"Spot Hoodie {i}",
            "price": 19.99 + i,
            "currency": "USD",
            "url": f"https://w935spot.example/p/{i}",
        }
        for i in range(1, n + 1)
    ]


def _rearm_degraded_rows(n=5):
    colours = ["Navy", "Black", "Red"]
    return [
        {
            "colour": colours[i % 3],
            "price": 29.99 + i,
            "size": "M",
            "url": f"https://w935spot.example/p/{i}",
        }
        for i in range(1, n + 1)
    ]


def _rearm_fname(when, micro, pid=7):
    from datetime import timezone as dt_tz

    utc = when.astimezone(dt_tz.utc)
    return f"output_{utc.strftime('%Y-%m-%d_%H%M%S')}_{micro:06d}_{pid}.json"


@pytest.mark.django_db
class TestRearmDeadSwitch:
    def test_env_zero_still_rearms_and_adopts(self, monkeypatch, tmp_path):
        from datetime import timedelta

        from django.conf import settings
        from django.utils import timezone as tz
        from scraper import tasks as wt
        from scraper.models import ScrapeJob, Step

        monkeypatch.setenv("FINALIZE_REARM_ENABLED", "0")
        now = tz.now()
        tl = {
            "started": now - timedelta(minutes=12),
            "tester1": now - timedelta(minutes=9),
            "tester2": now - timedelta(minutes=8),
            "exec": now - timedelta(minutes=5),
            "final": now - timedelta(minutes=1),
            "rerun": now - timedelta(seconds=30),
        }
        final_key = f"scrapers/{_REARM_SLUG}/{_rearm_fname(tl['final'], 1)}"
        t1 = f"scrapers/{_REARM_SLUG}/{_rearm_fname(tl['tester1'], 1)}"
        t2 = f"scrapers/{_REARM_SLUG}/{_rearm_fname(tl['tester2'], 2)}"
        payloads = {
            final_key: json.dumps({"products": _rearm_degraded_rows(5)}),
            t1: json.dumps({"products": _rearm_good_rows(3)}),
            t2: json.dumps({"products": _rearm_good_rows(2)}),
        }
        keys = list(payloads)
        blobs = dict(payloads)
        writes: dict = {}
        _stub_fm(monkeypatch, tmp_path, keys, blobs, writes=writes)
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        job = ScrapeJob.objects.create(
            url=_REARM_URL,
            page_type="product",
            started_at=tl["started"],
            output_file=final_key,
        )
        Step.objects.create(
            job=job,
            phase="execution",
            status=Step.STATUS_DONE,
            started_at=tl["exec"],
        )
        state = {
            "site_slug": _REARM_SLUG,
            "input_mode": "list_page",
            "execution_status": "SUCCESS",
            "product_count": 5,
            "output_file": final_key,
            "test_report": {},
        }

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

        monkeypatch.setattr(wt, "LangGraphService", _FakeService)

        calls: list = []

        def fake_run(state2, config=None):
            calls.append({"state": dict(state2), "config": config})
            from pathlib import Path as _P

            out = (
                _P(tmp_path) / "workspace" / _REARM_SLUG
                / _rearm_fname(tl["rerun"], 1)
            )
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                json.dumps({"products": _rearm_good_rows(4)}), encoding="utf-8"
            )
            return {
                "execution_status": "SUCCESS",
                "output_file": str(out),
                "product_count": 4,
                "error_message": "",
            }

        import importlib

        rx = importlib.import_module("agents.nodes.run_execution")
        monkeypatch.setattr(rx, "run_execution", fake_run)
        monkeypatch.setattr(rx, "_ensure_draft_or_restore", lambda *a, **kw: None)

        wt._finalize_job(job)
        job.refresh_from_db()
        assert len(calls) == 1, "FINALIZE_REARM_ENABLED=0 no longer skips the rearm"
        assert job.status == ScrapeJob.STATUS_COMPLETED, job.error_message
        assert "[REARM]" in (job.error_message or "")


# ═════════════════════════════════════════════════════════════════════════
# B12 — SCRAPER_DRAFT_CALL_GATE: the disarm path dies.
# ═════════════════════════════════════════════════════════════════════════

_FETCHER_BAD = (
    "from src.http_fetch import create_fetch_json\n"
    "fetch_json = create_fetch_json()\n"
    "rows = fetch_json('https://x.example/api', post={'q': 1})\n"
)


class TestDraftCallGateDeadSwitch:
    def test_env_zero_violation_still_rejected(self, tmp_path, monkeypatch):
        from agents.tools import filesystem_tools as ft

        monkeypatch.setenv("SCRAPER_DRAFT_CALL_GATE", "0")
        tools = {
            t.name: t.func
            for t in ft.get_filesystem_tools(
                project_root=str(tmp_path), syntax_gate=True
            )
        }
        out = tools["write_file"](
            path="workspace/w935gate/scraper_draft.py", content=_FETCHER_BAD
        )
        assert "HELPER CALL SIGNATURE VIOLATION" in str(out), (
            "SCRAPER_DRAFT_CALL_GATE=0 no longer disarms the call gate"
        )
        assert not (
            tmp_path / "workspace" / "w935gate" / "scraper_draft.py"
        ).exists()


# ═════════════════════════════════════════════════════════════════════════
# B13 — SCRAPER_DRAFT_SYNTAX_GATE: the disarm path dies.
# ═════════════════════════════════════════════════════════════════════════


class TestDraftSyntaxGateDeadSwitch:
    def test_env_zero_syntax_error_still_rejected(self, monkeypatch):
        from agents.tools import filesystem_tools as ft

        monkeypatch.setenv("SCRAPER_DRAFT_SYNTAX_GATE", "0")
        out = ft._syntax_gate_rejection("def broken(:\n    pass\n")
        assert "REJECTED" in str(out) and "SYNTAX ERROR" in str(out), (
            "SCRAPER_DRAFT_SYNTAX_GATE=0 no longer disarms the syntax gate"
        )


# ═════════════════════════════════════════════════════════════════════════
# B14 — WRITER_WINDOW_GATE master: the disarm path dies (knobs stay). Old
# kill value "0" must still run the burst canary.
# ═════════════════════════════════════════════════════════════════════════


class TestWindowGateDeadSwitch:
    def test_env_zero_canary_still_runs(self, monkeypatch):
        from unittest import mock

        from agents import graph as dj_graph

        monkeypatch.setenv("WRITER_WINDOW_GATE", "0")
        calls: list[int] = []

        def canary(payload):
            calls.append(1)
            return 999.0  # permanently red

        with mock.patch.object(
            dj_graph, "_writer_canary_ttfb", canary
        ), mock.patch.object(dj_graph.time, "sleep", mock.MagicMock()):
            dj_graph._writer_window_gate(999)
        assert calls, "WRITER_WINDOW_GATE=0 no longer disarms the canary"


# ═════════════════════════════════════════════════════════════════════════
# B8 — REAL_ITEMS_RESCUE_ENABLED: the off-path dies. Old kill value "0"
# must still read the evidence sources (762 shape).
# ═════════════════════════════════════════════════════════════════════════


def _stub_fm(monkeypatch, tmp_path, keys, payloads, *, writes=None):
    """Pin a fresh src.artifacts (the collection-time sys.modules stub trap)
    then stub the read/write surface. ``writes`` (optional dict) records
    ``write`` payloads (bytes → decoded into payloads)."""
    import importlib.util

    import src as _src_pkg

    spec = importlib.util.spec_from_file_location(
        "src.artifacts",
        os.path.join(ROOT, "src", "artifacts.py"),
    )
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setitem(sys.modules, "src.artifacts", real)
    monkeypatch.setattr(_src_pkg, "artifacts", real, raising=False)
    monkeypatch.setattr(real, "list_keys", lambda prefix="": keys)
    monkeypatch.setattr(real, "read_text", lambda key: payloads.get(key, ""))
    monkeypatch.setattr(real, "exists", lambda key: key in payloads)
    monkeypatch.setattr(
        real, "read_json",
        lambda key: json.loads(payloads[key]) if key in payloads else None,
    )
    monkeypatch.setattr(real, "delete", lambda key: True)

    def _write(key, data):
        if writes is not None:
            writes[key] = bytes(data)
        payloads[key] = bytes(data).decode("utf-8")
        return len(data)

    monkeypatch.setattr(real, "write", _write)


class TestRealItemsDeadSwitch:
    def test_env_zero_still_reads_sources(self, tmp_path, monkeypatch):
        from django.conf import settings
        from django.utils import timezone
        from scraper import tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("REAL_ITEMS_RESCUE_ENABLED", "0")
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        started = timezone.now() - timezone.timedelta(hours=3)
        ws = tmp_path / "workspace" / "w935rescue"
        ws.mkdir(parents=True)
        for i in range(4):
            f = ws / f"output_2026-09-20_0{i}0000_000001_1.json"
            f.write_text(json.dumps({"products": [
                {"title": f"p{i}", "price": "$1", "url": f"https://x/p/{i}"}
            ]}))
        (ws / "scraper_draft.py").write_text("# current attempt draft")
        _stub_fm(monkeypatch, tmp_path, [], {})

        job = ScrapeJob(url="https://w935rescue.example.com/", started_at=started)
        n, loc = wt._real_items_evidence(
            "w935rescue", job, final_state={"last_tested_draft_fp": "fp"}
        )
        assert n >= 1, "REAL_ITEMS_RESCUE_ENABLED=0 no longer zeroes the evidence"
        assert loc.endswith(".json")


# ═════════════════════════════════════════════════════════════════════════
# B6 — FINALIZE_WORKSPACE_DELETE: the tombstone-everywhere path dies. Old
# kill value "0" must still DELETE the unblocked workspace.
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestWorkspaceDeleteDeadSwitch:
    def test_env_zero_still_deletes(self, tmp_path, monkeypatch):
        from django.conf import settings
        from scraper import tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("FINALIZE_WORKSPACE_DELETE", "0")
        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        job = ScrapeJob.objects.create(
            url="https://w935wsdel.example.com/p/1", status=ScrapeJob.STATUS_FAILED
        )
        slug = wt._generate_slug(job.url)
        ws = tmp_path / "workspace" / slug
        ws.mkdir(parents=True)
        (ws / "keep.txt").write_text("x")

        result = wt._maybe_delete_workspace(job, ws)
        assert result == "deleted", (
            f"FINALIZE_WORKSPACE_DELETE=0 no longer forces the tombstone "
            f"(got {result!r})"
        )
        assert not ws.exists()


# ═════════════════════════════════════════════════════════════════════════
# B4 — FIELD_MAPPING_ENABLED: the off-path dies. Old kill value "0" must
# still run the LLM resolution leg.
# ═════════════════════════════════════════════════════════════════════════


class TestFieldMappingDeadSwitch:
    @pytest.mark.django_db
    def test_env_zero_still_resolves_via_llm(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("FIELD_MAPPING_ENABLED", "0")
        seen: dict = {}

        def fake_llm(chips, page_type, registry_block="", site_context=""):
            seen["chips"] = list(chips)
            return {
                chips[0]: {"target": "brand", "confidence": 0.9,
                           "rationale": "domain term"}
            }

        monkeypatch.setattr(wt, "_llm_field_map_adapter", fake_llm)
        job = ScrapeJob.objects.create(
            url="https://w935fieldmap.example.com/p/1",
            page_type="product",
            target_fields=["product name", "maker label"],
        )
        blob, resolved, _notes = wt._resolve_field_mapping(job)
        assert seen.get("chips") == ["maker label"], (
            "FIELD_MAPPING_ENABLED=0 no longer short-circuits resolution — "
            "the LLM leg must still be consulted"
        )
        assert blob.get("mapping", {}).get("maker label", {}).get(
            "source"
        ) == "llm" or blob.get("maker label", {}).get("source") == "llm"


# ═════════════════════════════════════════════════════════════════════════
# B3 — CODE_WRITER_STREAMING: the off-path dies. Old kill value "0" must
# still put the writer lane on the streaming client.
# ═════════════════════════════════════════════════════════════════════════


def _client_of(agent):

    func = vars(agent.nodes["agent"].bound)["func"]
    cells = [c.cell_contents for c in (func.__closure__ or [])]
    seq = [c for c in cells if type(c).__name__ == "RunnableSequence"][0]
    binding = [
        s for s in seq.steps if type(s).__name__ == "_ChatModelBinding"
    ][0]
    return binding.bound


def _writer_agent():
    from agents import subagents as sub

    return sub.create_code_writer(
        site_slug="w935stream", template_code="x = 1\n",
        embed_mode="off", embed_kind="file",
    )


class TestStreamingDeadSwitch:
    def test_env_zero_writer_lane_still_streams(self, monkeypatch):
        monkeypatch.setenv("CODE_WRITER_STREAMING", "0")
        assert _client_of(_writer_agent()).streaming is True, (
            "CODE_WRITER_STREAMING=0 no longer reverts the writer lane to "
            "the non-streaming client"
        )


# ═════════════════════════════════════════════════════════════════════════
# A1 — SCRAPER_COMPLAINT_ROUTING: the off-path dies. Old kill value "off"
# must still derive + stamp the complaint classes.
# ═════════════════════════════════════════════════════════════════════════


def _complaint_issue(msg, *, sev="high", field=None, details=None) -> dict:
    i = {"severity": sev, "message": msg}
    if field:
        i["field"] = field
    if details:
        i["details"] = details
    return i


_COMPLAINT_WALL_FIXTURE = {
    "overall_assessment": "NEEDS_FIXES",
    "confidence_score": 0.35,
    "issues": [
        _complaint_issue(
            "Phase 1 discovery returned 0 URLs (Cloudflare 403 on all tiers)"
        )
    ],
    "crash_error": "Cloudflare 403 on all tiers",
    "discovery_coverage": {
        "ran_phase1": True,
        "stop_reason": "all_tiers_blocked",
        "found": 0,
    },
    "remediation": {
        "target": "scraper",
        "reason": "discovery logic is proven",
    },
}


class TestComplaintRoutingDeadSwitch:
    def test_env_off_still_stamps(self, tmp_path, monkeypatch):
        rat = pytest.importorskip("agents.nodes.route_after_testing")

        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        ws = tmp_path / "workspace" / "example-com"
        ws.mkdir(parents=True)
        (ws / "test_report.json").write_text(json.dumps(_COMPLAINT_WALL_FIXTURE))
        report = json.loads(json.dumps(_COMPLAINT_WALL_FIXTURE))
        out = rat.stamp_complaint_classes(
            report, workspace_dir=str(ws), checkpoint_urls=128
        )
        assert isinstance(out.get("complaint_classes"), dict), (
            "SCRAPER_COMPLAINT_ROUTING=off no longer skips the stamp"
        )
        assert out["complaint_classes"]["primary_class"] == "wall"

    def test_env_off_verdict_reader_still_reads(self, monkeypatch):
        rat = pytest.importorskip("agents.nodes.route_after_testing")

        monkeypatch.setenv("SCRAPER_COMPLAINT_ROUTING", "off")
        stamped = {
            "complaint_classes": {"version": 1, "primary_class": "wall"},
        }
        assert rat._complaint_verdict(stamped) == {
            "version": 1,
            "primary_class": "wall",
        }, "the off-path no longer blanks the router-side read"


# ═════════════════════════════════════════════════════════════════════════
# R5 — RETENTION_DAYS_TEAMS_DELIVERY_LOG wiring (settings entry, default 30)
# ═════════════════════════════════════════════════════════════════════════


class TestTeamsDeliveryLogRetentionWiring:
    def test_settings_default_equals_retention_fallback(self):
        from django.conf import settings

        declared = int(getattr(settings, "RETENTION_DAYS_TEAMS_DELIVERY_LOG", 30))
        assert declared == 30, (
            "settings.py must wire RETENTION_DAYS_TEAMS_DELIVERY_LOG with the "
            "same default the retention sweep falls back to (30)"
        )
        src = open(
            os.path.join(ROOT, "webapp", "config", "settings.py"), encoding="utf-8"
        ).read()
        assert "RETENTION_DAYS_TEAMS_DELIVERY_LOG = config(" in src

    def test_override_zero_disables_the_sweep(self, monkeypatch):
        from scraper import retention

        with __import__("django").test.override_settings(
            RETENTION_DAYS_TEAMS_DELIVERY_LOG=0
        ):
            assert retention._purge_teams_delivery_log("now") == 0

    @pytest.mark.django_db
    def test_override_window_purges_old_rows(self):
        from django.utils import timezone as tz
        from scraper import retention
        from scraper.models import TeamsDeliveryLog, TeamsWebhook

        w = TeamsWebhook.objects.create(
            name="w935-retention",
            url=(
                "https://prod-34.australiaSoutheast.logic.azure.com:443/workflows/"
                "abcdef0123456789/triggers/manual/paths/invoke?api-version=1"
                "&sp=/triggers/manual/run&sv=1.0&sig=ZZZsecretZZZ"
            ),
        )
        row = TeamsDeliveryLog.objects.create(webhook=w, kind="health", ok=True)
        old = tz.now() - tz.timedelta(days=60)
        TeamsDeliveryLog.objects.filter(pk=row.pk).update(created_at=old)
        with __import__("django").test.override_settings(
            RETENTION_DAYS_TEAMS_DELIVERY_LOG=3650
        ):
            assert retention._purge_teams_delivery_log(tz.now()) == 0
        with __import__("django").test.override_settings(
            RETENTION_DAYS_TEAMS_DELIVERY_LOG=30
        ):
            assert retention._purge_teams_delivery_log(tz.now()) == 1
