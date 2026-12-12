"""[wave-93.3 D3] Probe error logs keep status and full URL — cut lands in prose.

RCA: a rung's SessionLog error row used to be
``[PROBE] {step} ERROR: {str(exc)[:100]}`` — the first 100 chars of an
httpx exception string, which is a URL fragment of the REQUEST, not the
diagnosis. The status code (the actual signal) and the target URL (the
thing that was probed) never survived; the cut landed in the middle of the
only payload the row carried. D3 restructures the row:

    [PROBE] {step} ERROR http={status_or_class}
    service: {post_url}
    target: {target_url}
    detail: {str(exc)[:400]}

Status lands at the FRONT (before any truncation); the httpx string is
demoted to a detail tail where a 400-char cut lands in prose, never in a
URL. The same shape covers the Akamai-bypass failure row, the listing
advisory probe (``[LISTING-PROBE]`` prefix preserved at position 0), the
``Trying`` line (full URL, no cut) and ``probe_single_rung``'s
transport_error ([:300] -> [:500] — the wave-67 "connection refused"
substring pin survives).

PINS: every ``_log_probe_step`` row content startswith ``[PROBE] `` (the
stuck-job watchdog excludes ``content__startswith("[PROBE]")`` rows —
multi-line rows included), and ``rung_outcomes`` / the returned ``error``
field NEVER carry exception prose (the census stays ``{step} error`` /
``{step} http={sc}`` — site_history tokens match on it).

Run (SERIALIZED — never two concurrent pytest runs):
    docker compose exec -T -w /app/webapp django python -m pytest \\
    ../tests/test_wave933_probe_log_shape.py -q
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
from scraper.models import ScrapeJob, SessionLog  # noqa: E402

INFRA_ABORT_ENV = "SCRAPER_PROBE_INFRA_ABORT_N"

_counter = [0]


def _domain() -> str:
    _counter[0] += 1
    return f"w933log{_counter[0]}.example.com"


def _long_url(suffix: str = "/p/x") -> str:
    """A target URL well past the old [:80]/[:100] cut points."""
    return f"https://{_domain()}/catalog/with/a/very/long/path/segment{suffix}"


def _resp(payload: dict, status: int = 200):
    r = SimpleNamespace(status_code=status)
    r.json = lambda: payload
    r.raise_for_status = lambda: None
    return r


def _no_captcha(data):
    return {
        "captcha_detected": False,
        "captcha_type": "",
        "confidence": 0.0,
        "reasoning": "stub",
    }


def _exc_504() -> Exception:
    # httpx 0.29.0: HTTPStatusError needs BOTH request= and response=.
    return httpx.HTTPStatusError(
        "504 gateway deadline (executor wait_for)",
        request=SimpleNamespace(url="http://bs/probe-single"),
        response=SimpleNamespace(status_code=504, headers={}),
    )


def _exc_connect(msg: str = "connection refused") -> Exception:
    return httpx.ConnectError(msg)


def _exc_read_timeout() -> Exception:
    return httpx.ReadTimeout("read timed out")


def _exc_post(exc: Exception):
    def fake_post(url, json=None, timeout=None):
        raise exc

    return fake_post


def _scripted_post(script):
    def fake_post(url, json=None, timeout=None):
        outcome = script(json or {})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return fake_post


def _job(url: str) -> ScrapeJob:
    return ScrapeJob.objects.create(url=url, product_url=url)


def _rows(job_id: int) -> list[str]:
    return list(
        SessionLog.objects.filter(job_id=job_id).values_list("content", flat=True)
    )


def _walk(monkeypatch, exc: Exception, url: str, job_id: int) -> dict:
    monkeypatch.delenv(INFRA_ABORT_ENV, raising=False)  # default = 4
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
    monkeypatch.setattr(pt.httpx, "post", _exc_post(exc))
    monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)
    return pt.run_probe_with_captcha_check(url, job_id=job_id)


# ═════════════════════════════════════════════════════════════════════════
# The restructured rows
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestRungErrorRow:
    def test_error_log_carries_status_and_full_url(self, monkeypatch):
        """Scripted 504: the SessionLog row names the status at the FRONT
        (before any truncation), carries the FULL target URL on its own line
        and demotes the httpx string to a detail tail."""
        url = _long_url()
        job = _job(url)
        _walk(monkeypatch, _exc_504(), url, job.id)

        rows = _rows(job.id)
        error_rows = [r for r in rows if "ERROR http=504" in r.splitlines()[0]]
        assert error_rows, (
            f"no rung ERROR row carries the status: {rows!r}"
        )
        row = error_rows[0]
        assert row.splitlines()[0] == "[PROBE] direct_http ERROR http=504"
        assert f"target: {url}\n" in row, "full target URL must survive"
        assert row.splitlines()[1].startswith("service: ")
        assert row.index("http=504") < row.index("detail:"), (
            "status must land before the (truncated) detail tail"
        )
        assert "detail: 504 gateway deadline" in row

    def test_connect_error_log_names_class_not_cut_exc(self, monkeypatch):
        """A transport failure has no status code — the row must name the
        CLASS (http=connect_error) instead of a mid-URL cut of the httpx
        string, and still carry the full target URL."""
        url = _long_url()
        job = _job(url)
        _walk(monkeypatch, _exc_connect(), url, job.id)

        rows = [r for r in _rows(job.id) if "ERROR http=connect_error" in r]
        assert rows, f"no connect_error row: {_rows(job.id)!r}"
        row = rows[0]
        assert row.splitlines()[0] == "[PROBE] direct_http ERROR http=connect_error"
        assert f"target: {url}\n" in row
        assert "detail: connection refused" in row


@pytest.mark.django_db
def test_trying_log_has_full_url(monkeypatch):
    """The Trying row cut the target at [:80] — the operator compared it
    against a longer real URL and matched nothing. Full URL, no cut."""
    url = _long_url("?utm_campaign=w933")  # len(url) > 80
    assert len(url) > 80
    job = _job(url)
    monkeypatch.delenv(INFRA_ABORT_ENV, raising=False)
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
    monkeypatch.setattr(
        pt.httpx, "post",
        lambda url, json=None, timeout=None: _resp(
            {"success": False, "status_code": 403}),
    )
    monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

    pt.run_probe_with_captcha_check(url, job_id=job.id)

    rows = _rows(job.id)
    assert f"[PROBE] Trying direct_http for {url}" in rows, (
        f"Trying row must carry the FULL url ({len(url)} chars): {rows!r}"
    )


# ═════════════════════════════════════════════════════════════════════════
# The listing advisory probe ([LISTING-PROBE] prefix preserved)
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestListingProbeRow:
    def _run(self, monkeypatch, exc) -> dict:
        import src.geo as geo

        listing_url = _long_url("/personsalized-books/kids/age/0-3")
        job = _job(listing_url)
        monkeypatch.setattr(pt.httpx, "post", _exc_post(exc))
        monkeypatch.setattr(geo, "detect_country", lambda u: "US")
        result = pt.run_listing_probe_advisory(
            listing_url, {"http_method": "direct_http"}, job_id=job.id
        )
        return {"result": result, "rows": _rows(job.id), "url": listing_url}

    def test_listing_probe_error_log_full_url_and_status(self, monkeypatch):
        long_msg = "connection refused by upstream peer " + "x" * 300
        out = self._run(monkeypatch, _exc_connect(long_msg))

        row = next(
            (
                r
                for r in out["rows"]
                if r.startswith("[LISTING-PROBE] ")
                and "ERROR http=" in r.splitlines()[0]
            ),
            None,
        )
        assert row is not None, f"no [LISTING-PROBE] error row: {out['rows']!r}"
        assert "ERROR http=connect_error" in row.splitlines()[0]
        assert f"target: {out['url']}" in row, "full listing URL must survive"

        entry = out["result"]["attempts"][0]
        assert entry["error"] == long_msg[:400], (
            "attempts error must be widened [:200] -> [:400]"
        )
        assert len(entry["error"]) > 200
        assert entry["status"] == "connect_error", (
            "attempts entries must carry the additive status key"
        )


# ═════════════════════════════════════════════════════════════════════════
# probe_single_rung transport_error widening
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
def test_transport_error_widened_to_500(monkeypatch):
    """[:300] truncated the useful tail of long transport strings; [:500]
    keeps them. Key name unchanged — the wave-67 'connection refused'
    substring pin keeps matching."""
    long_msg = "connection refused after 5 attempts, pool exhausted: " + "y" * 400
    monkeypatch.setattr(pt.httpx, "post", _exc_post(_exc_connect(long_msg)))

    result = pt.probe_single_rung(_long_url(), method="direct_http")

    assert result["success"] is False
    assert "connection refused" in result["transport_error"], (
        "wave-67 substring pin must survive"
    )
    assert result["transport_error"] == long_msg[:500]
    assert len(result["transport_error"]) > 300


# ═════════════════════════════════════════════════════════════════════════
# The helper (pure)
# ═════════════════════════════════════════════════════════════════════════


class TestRungExcLinesHelper:
    def test_helper_cut_lands_in_prose(self):
        """A 600-char exception string cuts ONLY inside detail: — the status,
        service and target lines stay intact."""
        long_msg = "z" * 600
        exc = httpx.HTTPStatusError(
            long_msg,
            request=SimpleNamespace(url="http://bs/probe-single"),
            response=SimpleNamespace(status_code=504, headers={}),
        )
        out = pt._rung_exc_lines(
            "direct_http", exc, "http://svc:8001/probe-single", "https://t.example/p/1"
        )

        lines = out.split("\n")
        assert len(lines) == 4
        assert lines[0] == "direct_http ERROR http=504"
        assert lines[1] == "service: http://svc:8001/probe-single"
        assert lines[2] == "target: https://t.example/p/1"
        assert lines[3] == f"detail: {long_msg[:400]}"

    @pytest.mark.parametrize(
        ("exc_factory", "expected"),
        [
            (lambda: _exc_504(), "http=504"),
            (lambda: _exc_connect(), "http=connect_error"),
            (lambda: _exc_read_timeout(), "http=read_timeout"),
            (
                lambda: httpx.TimeoutException("pool timeout"),
                "http=timeout",
            ),
            (lambda: ValueError("boom"), "http=unknown"),
        ],
    )
    def test_status_or_class_table(self, exc_factory, expected):
        out = pt._rung_exc_lines(
            "direct_http", exc_factory(), "http://svc/probe-single", "https://t/p"
        )
        assert out.split("\n")[0] == f"direct_http ERROR {expected}"

    def test_custom_header_label(self):
        """The bypass row: the label carries ' Akamai bypass failed' and the
        helper still appends the status."""
        out = pt._rung_exc_lines(
            "direct_http",
            _exc_connect(),
            "http://svc/probe-single",
            "https://t/p",
            header="direct_http Akamai bypass failed",
        )
        assert out.split("\n")[0] == "direct_http Akamai bypass failed http=connect_error"


# ═════════════════════════════════════════════════════════════════════════
# Invariant pins
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestPrefixAndCensusPins:
    def test_all_rows_keep_probe_prefix(self, monkeypatch):
        """Every SessionLog row the ladder writes — Trying, ERROR, bypass —
        startswith '[PROBE] ' even in the new multi-line shape (the stuck-job
        watchdog excludes content__startswith('[PROBE]') rows; a multi-line
        row that dropped the token would wake it). The listing row keeps its
        '[LISTING-PROBE] ' token at position 0."""
        url = _long_url()
        job = _job(url)
        # Main rung POST: 403 + Akamai → bypass POST: transport-refused.
        monkeypatch.delenv(INFRA_ABORT_ENV, raising=False)
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(
            pt.httpx,
            "post",
            _scripted_post(
                lambda payload: (
                    _exc_connect()
                    if "country" not in payload
                    else _resp(
                        {
                            "success": False,
                            "status_code": 403,
                            "needs_akamai_bypass": True,
                        }
                    )
                )
            ),
        )
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)
        pt.run_probe_with_captcha_check(url, job_id=job.id)

        rows = _rows(job.id)
        assert rows
        for row in rows:
            assert row.startswith("[PROBE] "), (
                f"row dropped the [PROBE] token: {row.splitlines()[0]!r}"
            )
        assert any(r.splitlines()[0] == "[PROBE] Trying direct_http" + f" for {url}"
                   for r in rows)
        # A raising main POST (fresh walk) — the plain ERROR row kind.
        url2 = _long_url()
        job2 = _job(url2)
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_exc_connect()))
        pt.run_probe_with_captcha_check(url2, job_id=job2.id)
        rows2 = _rows(job2.id)
        assert any(
            r.splitlines()[0] == "[PROBE] direct_http ERROR http=connect_error"
            for r in rows2
        ), f"no main ERROR row: {rows2!r}"
        for row in rows2:
            assert row.startswith("[PROBE] ")
        bypass_rows = [
            r for r in rows if "Akamai bypass failed" in r.splitlines()[0]
        ]
        assert bypass_rows, "the bypass failure row must exist"
        assert bypass_rows[0].splitlines()[0] == (
            "[PROBE] direct_http Akamai bypass failed http=connect_error"
        )
        assert bypass_rows[0].splitlines()[2] == f"target: {url}"

        # The listing advisory probe keeps its own prefix token.
        import src.geo as geo

        monkeypatch.setattr(geo, "detect_country", lambda u: "US")
        pt.run_listing_probe_advisory(
            url, {"http_method": "direct_http"}, job_id=job.id
        )
        listing_rows = [
            r for r in _rows(job.id) if r.startswith("[LISTING-PROBE] ")
        ]
        assert listing_rows, "listing rows must keep the [LISTING-PROBE] token"
        for row in listing_rows:
            assert row.startswith("[LISTING-PROBE] ")

    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda: _exc_504(),
            lambda: _exc_connect(),
            lambda: _exc_read_timeout(),
            lambda: ValueError("QPROSE9 sentinel prose"),
        ],
    )
    def test_census_stays_prose_free(self, monkeypatch, exc_factory):
        """rung_outcomes (and the returned error field) NEVER carry exception
        prose — site_history tokens match the census, not exc text."""
        exc = exc_factory()
        sentinel = "QPROSE9"
        assert sentinel in str(exc) or not isinstance(exc, ValueError)

        result = _walk(monkeypatch, exc, f"https://{_domain()}/p/x", job_id=0)

        outcomes = result.get("rung_outcomes") or []
        assert outcomes, "the walk must record a census"
        for entry in outcomes:
            assert sentinel not in entry, f"exc prose leaked into census: {entry!r}"
            assert (
                " error" in entry
                or "http=" in entry
                or entry.endswith("captcha")
            ), f"unexpected census entry shape: {entry!r}"
        assert sentinel not in str(result.get("error") or ""), (
            "exc prose leaked into the returned error field"
        )
