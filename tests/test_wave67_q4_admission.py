"""[wave-67 Q4] Admission probe, park-not-kill.

Plan line: "Submission-time out-of-band browser-service /probe. Conviction =
challenge-signature on EVERY rung (not akamai-only). Verdict → parked (not
failed): re-probe cadence ≤15min (cheap single-rung first), TTL 24h (walls
persisted days; 0/7 of the doomed re-submitted within the window),
auto-promote on any method success, user override always honored. Canary
re-probe of recently-completed hosts guards the UNMEASURED false-positive
rate; browser-service down → degrade to today's behavior (never blocks
submission)."

Doomed census: 7/160 jobs, avg 191min queue, 1,340 user-min + 1,114
inheritance — walled sites sitting out the queue then burning it.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_q4_admission.py -q'
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from scraper.models import ScrapeJob  # noqa: E402

admission = pytest.importorskip("scraper.admission")


def _probe(**over):
    """A probe-shaped dict in the run_probe_with_captcha_check dialect."""
    p = {
        "success": False,
        "probe_failed": True,
        "rung_outcomes": [
            "direct_http http=403 akamai",
            "fingerprint_chrome_none http=403",
            "playwright_none captcha",
        ],
    }
    p.update(over)
    return p


class TestConvictionClassifier:
    def test_all_rungs_challenged_is_convicted(self):
        convicted, reason = admission.admission_conviction(_probe())
        assert convicted
        assert "3" in reason  # every rung counted

    def test_captcha_and_akamai_mix_counts(self):
        convicted, _ = admission.admission_conviction(
            _probe(rung_outcomes=["direct_http captcha", "fingerprint captcha"])
        )
        assert convicted

    def test_any_success_is_never_convicted(self):
        convicted, _ = admission.admission_conviction(_probe(success=True))
        assert not convicted

    def test_clean_rung_blocks_conviction(self):
        """One rung that returned a real page (http=200) = the site is
        reachable somewhere — the graph's own ladder handles it. Not a wall."""
        convicted, reason = admission.admission_conviction(
            _probe(rung_outcomes=["direct_http http=403", "playwright_none http=200"])
        )
        assert not convicted
        assert "clean" in reason.lower()

    def test_transport_error_rung_is_ambiguous_not_a_challenge(self):
        """[wave-55 H1 lesson] 'error' says nothing about the site — a dead
        browser-service must never read as a wall."""
        convicted, _ = admission.admission_conviction(
            _probe(rung_outcomes=["direct_http http=403", "playwright_none error"])
        )
        assert not convicted

    def test_empty_census_degrades_to_not_convicted(self):
        convicted, _ = admission.admission_conviction(_probe(rung_outcomes=[]))
        assert not convicted

    def test_missing_probe_dict_degrades(self):
        assert admission.admission_conviction({})[0] is False
        assert admission.admission_conviction(None)[0] is False

    def test_404_is_not_a_wall(self):
        """404 is terminal not-found — the graph reports it honestly today;
        parking it 24h would be a lie."""
        convicted, _ = admission.admission_conviction(
            _probe(rung_outcomes=["direct_http http=404"])
        )
        assert not convicted

    def test_edge_block_statuses_count_as_challenge(self):
        convicted, _ = admission.admission_conviction(
            _probe(
                rung_outcomes=[
                    "direct_http http=403",
                    "fingerprint_chrome_none http=503",
                    "playwright_none http=429",
                ]
            )
        )
        assert convicted


@pytest.mark.django_db
class TestAdmissionGate:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        import scraper.tasks as wt

        self.wt = wt
        self.jobs = []
        monkeypatch.setattr(
            wt, "_admission_conviction_probe",
            lambda url, job_id=0: _probe(),
        )
        published = []
        monkeypatch.setattr(
            wt, "_publish_job_status", lambda jid, status: published.append((jid, status))
        )
        self.published = published
        monkeypatch.setenv("ADMISSION_PROBE_ENABLED", "1")

    def _job(self, **over):
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://walled-example.com/shop",
            status=ScrapeJob.STATUS_PENDING,
        )
        self.jobs.append(job)
        for k, v in over.items():
            ScrapeJob.objects.filter(pk=job.pk).update(**{k: v})
        job.refresh_from_db()
        return job

    def test_convicted_submission_parks_before_the_claim(self):
        job = self._job()
        assert self.wt._admission_gate(job, rescrape=False) is True
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PARKED
        assert job.celery_task_id == "", "parked pre-claim — never claimed"
        assert job.last_parked_at is not None
        assert "challenge" in (job.error_message or "").lower()
        assert (job.id, "parked") in self.published

    def test_not_convicted_submission_proceeds_untouched(self, monkeypatch):
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: _probe(
                rung_outcomes=["direct_http http=403", "playwright_none error"]
            ),
        )
        job = self._job()
        assert self.wt._admission_gate(job, rescrape=False) is False
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING

    def test_probe_crash_degrades_to_proceed(self, monkeypatch):
        def boom(url, job_id=0):
            raise RuntimeError("transport dead")

        monkeypatch.setattr(self.wt, "_admission_conviction_probe", boom)
        job = self._job()
        assert self.wt._admission_gate(job, rescrape=False) is False
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING

    def test_rescrape_dispatch_skips_the_gate(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: called.append(url) or _probe(),
        )
        job = self._job()
        assert self.wt._admission_gate(job, rescrape=True) is False
        assert called == []

    def test_user_override_skips_the_gate(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: called.append(url) or _probe(),
        )
        job = self._job(admission_override=True)
        assert self.wt._admission_gate(job, rescrape=False) is False
        assert called == []

    def test_host_with_prior_completed_job_is_canary_proven(self, monkeypatch):
        from scraper.models import ScrapeJob

        called = []
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: called.append(url) or _probe(),
        )
        ScrapeJob.objects.create(
            url="https://walled-example.com/other",
            status=ScrapeJob.STATUS_COMPLETED,
        )
        job = self._job()
        assert self.wt._admission_gate(job, rescrape=False) is False
        assert called == [], "a host that completed before is proven — no probe"

    def test_redriven_generation_skips_the_gate(self, monkeypatch):
        """Only first generations are judged — a watchdog re-drive or provider
        resume already survived one graph entry."""
        called = []
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: called.append(url) or _probe(),
        )
        job = self._job(redispatch_count=1)
        assert self.wt._admission_gate(job, rescrape=False) is False
        assert called == []

    def test_env_kill_switch_skips_the_gate(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: called.append(url) or _probe(),
        )
        monkeypatch.setenv("ADMISSION_PROBE_ENABLED", "0")
        job = self._job()
        assert self.wt._admission_gate(job, rescrape=False) is False
        assert called == []

    def test_gate_is_wired_before_the_claim_in_run_scrape_task(self):
        """[pin] The gate sits between the row fetch and the exec-lock
        acquire: a parked row never claims a slot."""
        src = open(
            os.path.join(ROOT, "webapp", "scraper", "tasks.py"), encoding="utf-8"
        ).read()
        i_entry = src.index("def run_scrape_task")
        i_lock = src.index("_exec_lock.acquire(", i_entry)
        body = src[i_entry:i_lock]
        assert "_admission_gate(" in body


@pytest.mark.django_db
class TestParkedResumer:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        import scraper.tasks as wt

        self.wt = wt
        self.dispatched = []
        monkeypatch.setattr(
            wt, "dispatch_scrape_job", lambda jid, **kw: self.dispatched.append(jid)
        )
        monkeypatch.setattr(
            "agents.tools.browser_http.cancel_scrape",
            lambda job_id: {"requested": True, "flagged": []},
            raising=False,
        )
        monkeypatch.delenv("ADMISSION_RESUME_ENABLED", raising=False)
        yield

    def _parked(self, hours_parked=0.1, url="https://walled-example.com/shop"):

        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url=url,
            status=ScrapeJob.STATUS_PARKED,
            error_message="[admission] walled",
        )
        ScrapeJob.objects.filter(pk=job.pk).update(
            last_parked_at=time.time() - hours_parked * 3600
        )
        job.refresh_from_db()
        return job

    def test_wall_lifted_promotes_and_redispatches(self, monkeypatch):
        monkeypatch.setattr(
            self.wt, "_parked_site_probe",
            lambda url, job_id=0, full=False: {
                "success": True, "method": "direct_http"
            },
        )
        job = self._parked()
        self.wt.resume_parked_jobs.__wrapped__()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        assert self.dispatched == [job.id]

    def test_wall_still_up_stays_parked(self, monkeypatch):
        monkeypatch.setattr(
            self.wt, "_parked_site_probe",
            lambda url, job_id=0: {"success": False, "rung_outcomes": ["direct_http http=403"]},
        )
        job = self._parked()
        self.wt.resume_parked_jobs.__wrapped__()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PARKED
        assert self.dispatched == []

    def test_ttl_expiry_fails_honestly(self, monkeypatch):
        """24h TTL: walls persisted days; 0/7 of the doomed census
        re-submitted within the window — past it the park becomes an honest
        FAILED, not an immortal row."""
        monkeypatch.setattr(
            self.wt, "_parked_site_probe",
            lambda url, job_id=0: {"success": False},
        )
        job = self._parked(hours_parked=25)
        self.wt.resume_parked_jobs.__wrapped__()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "24h" in (job.error_message or "") or "ttl" in (
            job.error_message or ""
        ).lower()
        assert self.dispatched == []

    def test_reprobe_crash_degrades_to_stay_parked(self, monkeypatch):
        def boom(url, job_id=0):
            raise RuntimeError("browser-service down")

        monkeypatch.setattr(self.wt, "_parked_site_probe", boom)
        job = self._parked()
        self.wt.resume_parked_jobs.__wrapped__()  # must not raise
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PARKED

    def test_first_beat_uses_the_cheap_single_rung(self, monkeypatch):
        """The ≤15min cadence re-probe is the CHEAP single rung while the
        park is young — a full ladder every 15min would be its own queue
        tax. Full-ladder conviction is only for promotion decisions."""
        seen = {}

        def fake_probe(url, job_id=0, full=False):
            seen["full"] = full
            return {"success": False, "rung_outcomes": ["direct_http http=403"]}

        monkeypatch.setattr(self.wt, "_parked_site_probe", fake_probe)
        self._parked(hours_parked=0.1)
        self.wt.resume_parked_jobs.__wrapped__()
        assert seen["full"] is False

    def test_canary_of_recently_completed_host_is_recorded(self, monkeypatch, caplog):
        """The UNMEASURED false-positive guard: each tick re-probes one
        recently-completed host with the SAME conviction rule and records the
        verdict — a convicted canary is a measured false positive."""
        from scraper.models import ScrapeJob

        monkeypatch.setattr(
            self.wt, "_parked_site_probe",
            lambda url, job_id=0, full=False: {"success": False},
        )
        monkeypatch.setattr(
            self.wt, "_admission_conviction_probe",
            lambda url, job_id=0: {
                "success": False,
                "rung_outcomes": ["direct_http http=403", "playwright_none http=200"],
            },
        )
        ScrapeJob.objects.create(
            url="https://healthy-example.com/p/1",
            status=ScrapeJob.STATUS_COMPLETED,
        )
        self._parked(url="https://walled-example.com/shop")
        with caplog.at_level("INFO", logger="scraper.tasks"):
            self.wt.resume_parked_jobs.__wrapped__()
        assert any("[ADMISSION-CANARY]" in r.getMessage() for r in caplog.records)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
