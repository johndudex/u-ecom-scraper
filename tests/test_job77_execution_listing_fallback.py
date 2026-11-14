"""[job-77 adoreme] Execution must not run a proven draft into a guaranteed
zero, and a zero-yield run must not leave destruction behind it.

Job 77 (proven RCA): the draft PASSED testing 0.95 — discovery on the
navigator-verified ``/bras`` yields 107 URLs in 10 s — but execution
unconditionally injected the list_page JOB URL (the PDP
``/kaia-black-2-1``) as the discovery listing, discovered 0 URLs, escalated
twice on the soft-block ladder, and finalized FAILED. The navigator's
promotion (and even ``search_criteria``) carried the real listing the whole
time. Secondary damage: the 0-URL run overwrote the site's canonical
``input_urls.json`` with ``{"urls": []}``, and the 0-item SUCCESS promoted
the dead draft to the production ``scraper.py``.

Fixes pinned here (generic, bounded, evidence-driven — mirrors F6):
- RC1: ``_maybe_retry_execution_listing`` — on a CLEAN zero (0 discovered
  URLs / ``empty_first_page``, not a crash) with a DISTINCT same-domain
  navigator listing, re-dispatch ONCE with the promotion and adopt its
  result when it yields items. Both listings dead → the honest zero stands.
- RC4: the zero-yield probe gate's ``_find_newest_output`` call must carry
  ``mtime_floor=_probe_started - 5`` — without it the F16 count-ranking
  picks the tester's older NON-EMPTY output over the probe's fresh 0-item
  one and the gate is structurally blind in exactly its target case.
- promotion gate: SUCCESS with an explicit 0-item count must NOT overwrite
  the production ``scraper.py``.
- seed guard: ``save_urls_to_file`` refuses to overwrite an existing seed
  file with an empty URL list.
- finalize diagnosis: the no-execution catch-all distinguishes a PASS-
  validated draft that never executed (job-74 thenile cycle-1 class) from
  an actually-exhausted cascade (job-73 class).
"""
from __future__ import annotations

import json
import os
import re
import sys

import pytest
from django.test.utils import override_settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django

django.setup()

JOB_URL = "https://www.adoreme.com/kaia-black-2-1"
BRAS = "https://www.adoreme.com/bras"


def _state(nav_listing=BRAS, url=JOB_URL):
    # [wave-61] input_mode added: the shared fallback chain
    # (listing_fallback_chain) is scoped to the Phase-1 modes — job 77 was a
    # list_page job, and the fixture now says so.
    nav = {"discovery": {"listing_url": nav_listing}} if nav_listing else {}
    return {"url": url, "navigation_analysis": nav, "input_mode": "list_page"}


def _zero_result(tmp_path, stop_reason="empty_first_page", discovered=0):
    out = tmp_path / "output_zero.json"
    out.write_text(json.dumps({
        "products": [],
        "metadata": {"discovery_coverage": {
            "discovered_urls": discovered, "stop_reason": stop_reason,
        }},
    }))
    return {"execution_status": "SUCCESS", "output_file": str(out),
            "product_count": 0}


# ─── RC1: candidate discipline ───────────────────────────────────────────────


class TestDistinctSameDomainListing:
    def test_same_domain_promotion_is_returned(self):
        from agents.nodes.run_execution import _distinct_same_domain_listing

        assert _distinct_same_domain_listing(_state(), JOB_URL) == BRAS

    def test_primary_already_the_promotion_falls_to_the_job_url(self):
        # [wave-61] 3-deep fallback chain: with the promotion already used,
        # the rescue's last resort is the list_page job URL (still
        # same-domain; the rescue stays bounded at one retry either way).
        from agents.nodes.run_execution import _distinct_same_domain_listing

        assert _distinct_same_domain_listing(_state(), BRAS) == JOB_URL

    def test_cross_domain_promotion_rejected(self):
        from agents.nodes.run_execution import _distinct_same_domain_listing

        st = _state(nav_listing="https://other-shop.org/bras")
        assert _distinct_same_domain_listing(st, JOB_URL) == ""

    def test_missing_navigation_means_no_retry(self):
        from agents.nodes.run_execution import _distinct_same_domain_listing

        assert _distinct_same_domain_listing(_state(nav_listing=""), JOB_URL) == ""
        assert _distinct_same_domain_listing({}, JOB_URL) == ""


# ─── RC1: clean-zero detection (crashes never retry) ─────────────────────────


class TestExecutionZeroDiscovery:
    def test_zero_discovered_urls_is_clean_zero(self, tmp_path):
        from agents.nodes.run_execution import _execution_zero_discovery

        assert _execution_zero_discovery(_zero_result(tmp_path)) is True

    def test_empty_first_page_is_clean_zero(self, tmp_path):
        from agents.nodes.run_execution import _execution_zero_discovery

        assert _execution_zero_discovery(
            _zero_result(tmp_path, stop_reason="empty_first_page")
        ) is True

    def test_nonzero_discovery_never_retries(self, tmp_path):
        from agents.nodes.run_execution import _execution_zero_discovery

        assert _execution_zero_discovery(
            _zero_result(tmp_path, discovered=107, stop_reason="short_page")
        ) is False

    def test_crashed_run_never_retries(self):
        from agents.nodes.run_execution import _execution_zero_discovery

        assert _execution_zero_discovery(
            {"execution_status": "FAILED", "error_message": "boom"}
        ) is False

    def test_missing_output_file_never_retries(self):
        from agents.nodes.run_execution import _execution_zero_discovery

        assert _execution_zero_discovery(
            {"execution_status": "SUCCESS", "output_file": "/nope/missing.json"}
        ) is False


# ─── RC1: the bounded wrapper ────────────────────────────────────────────────


def _yield_result(tmp_path, discovered, found, product_count,
                  name="output_rescue.json"):
    """A rescue-redispatch result with a HEALTHY-shape output file whose
    discovery_coverage is fully specified (the fallback listing's own
    discovery leg is what the [job-1728] adoption guard judges)."""
    out = tmp_path / name
    out.write_text(json.dumps({
        "products": [{"title": f"p{i}"} for i in range(max(product_count, 0))],
        "metadata": {"discovery_coverage": {
            "discovered_urls": discovered, "found": found,
            "stop_reason": "short_page",
        }},
    }))
    return {"execution_status": "SUCCESS", "output_file": str(out),
            "product_count": product_count}


class TestMaybeRetryExecutionListing:
    def test_zero_primary_retries_once_and_adopts_fallback(self, tmp_path):
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        calls = []

        def redispatch(alt):
            calls.append(alt)
            # [job-1728] adoption now requires a non-junk DISCOVERY yield on
            # the fallback: the old fixture reused _zero_result (0 discovered)
            # with a forced 40-row count — the exact seed-rescue junk shape
            # the new guard refuses. A healthy fallback discovers URLs.
            return _yield_result(tmp_path, discovered=40, found=40,
                                 product_count=40)

        result = _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(), JOB_URL, redispatch
        )
        assert calls == [BRAS]
        assert result["product_count"] == 40
        assert result["listing_fallback"]["adopted"] is True
        assert result["listing_fallback"]["fallback_listing"] == BRAS

    def test_nonzero_primary_never_retries(self, tmp_path):
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        calls = []
        r = _zero_result(tmp_path, discovered=107, stop_reason="short_page")
        r["product_count"] = 5
        result = _maybe_retry_execution_listing(
            r, _state(), JOB_URL, lambda alt: calls.append(alt)
        )
        assert calls == []
        assert result["product_count"] == 5

    def test_failed_primary_never_retries(self, tmp_path):
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        calls = []
        result = _maybe_retry_execution_listing(
            {"execution_status": "FAILED", "error_message": "boom"},
            _state(), JOB_URL, lambda alt: calls.append(alt),
        )
        assert calls == []
        assert result["execution_status"] == "FAILED"

    def test_both_listings_dead_keeps_the_honest_zero(self, tmp_path):
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        calls = []
        primary = _zero_result(tmp_path)
        result = _maybe_retry_execution_listing(
            primary, _state(), JOB_URL,
            lambda alt: (calls.append(alt), _zero_result(tmp_path))[1],
        )
        assert calls == [BRAS]
        assert result is primary

    def test_no_distinct_alt_means_single_attempt(self, tmp_path):
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        calls = []
        _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(nav_listing=""), JOB_URL,
            lambda alt: calls.append(alt),
        )
        assert calls == []


# ─── [job-1728] adoption requires a NON-junk discovery yield ─────────────────


class TestRescueJunkYieldGuard:
    """Job 1728 (dlapiper people directory): the primary zeroed on the
    injected www listing, the rescue crawled the SEED PROFILE page, discovery
    over it found exactly 1 related-profile link (tiina-onkamo), extraction
    shipped that 1 row — and the bare ``>0`` adoption gate adopted it as
    COMPLETED products=1. The zero side has known the junk shape since job-85
    (``ZERO_YIELD_JUNK_LINKS``: "1-2 links is a detail page, not a catalog");
    the adoption side must consult the same evidence. The desired 1728
    outcome: the honest zero stands."""

    def test_single_link_yield_refuses_adoption(self, tmp_path):
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        calls = []
        rescue = _yield_result(tmp_path, discovered=1, found=1, product_count=1)
        result = _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(), JOB_URL,
            lambda alt: (calls.append(alt), rescue)[1],
        )
        assert calls == [BRAS]
        assert result["product_count"] == 0  # the primary honest zero stands
        events = [
            a.get("event")
            for a in result.get("listing_rescue_admissions", [])
        ]
        assert "rescue_junk_yield_rejected" in events

    def test_zero_discovered_with_rows_refuses_adoption(self, tmp_path):
        # Rows that exist despite zero discovery came from the seed file, not
        # from the fallback listing — adopting proves nothing about it.
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        rescue = _yield_result(tmp_path, discovered=0, found=5, product_count=5)
        result = _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(), JOB_URL, lambda alt: rescue,
        )
        assert result["product_count"] == 0
        events = [
            a.get("event")
            for a in result.get("listing_rescue_admissions", [])
        ]
        assert "rescue_junk_yield_rejected" in events

    def test_boundary_exactly_at_junk_floor_refuses(self, tmp_path):
        # ZERO_YIELD_JUNK_LINKS is inclusive: 2 discovered links is still a
        # detail page (self + one related), not a catalog.
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        rescue = _yield_result(tmp_path, discovered=2, found=2, product_count=2)
        result = _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(), JOB_URL, lambda alt: rescue,
        )
        assert result["product_count"] == 0

    def test_healthy_fallback_yield_still_adopts(self, tmp_path):
        # The original job-77 shape: the navigator-promoted /bras listing
        # discovered 107 URLs and the rescue extracted 40 rows — a real
        # catalog. Adoption must keep working for it.
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        rescue = _yield_result(tmp_path, discovered=107, found=40,
                               product_count=40)
        result = _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(), JOB_URL, lambda alt: rescue,
        )
        assert result["product_count"] == 40
        assert result["listing_fallback"]["adopted"] is True

    def test_unreadable_retry_output_keeps_legacy_adoption(self, tmp_path):
        # No output file → no coverage → the gate stays a no-op on missing
        # data (the repo-wide convention); the old adoption contract holds.
        from agents.nodes.run_execution import _maybe_retry_execution_listing

        rescue = {"execution_status": "SUCCESS", "product_count": 7}
        result = _maybe_retry_execution_listing(
            _zero_result(tmp_path), _state(), JOB_URL, lambda alt: rescue,
        )
        assert result["product_count"] == 7
        assert result["listing_fallback"]["adopted"] is True


class TestArgsWithListingUrl:
    def test_swaps_existing_flag_value(self):
        from agents.nodes.run_execution import _args_with_listing_url

        out = _args_with_listing_url(
            ["--listing-url", JOB_URL, "--fresh-discovery"], BRAS
        )
        assert out == ["--listing-url", BRAS, "--fresh-discovery"]

    def test_appends_when_flag_absent(self):
        from agents.nodes.run_execution import _args_with_listing_url

        assert _args_with_listing_url(["--fresh-discovery"], BRAS) == [
            "--fresh-discovery", "--listing-url", BRAS,
        ]


# ─── RC4: the probe gate's freshness floor is load-bearing ───────────────────


class TestProbeGateFloor:
    def test_probe_output_read_binds_by_identity(self):
        """[wave-22 C1] Supersedes the old mtime-floor pin (job-77 RC4): the
        zero-yield gate must read ONLY the output this probe attempt wrote —
        now enforced by a pre-run FS snapshot (new-or-changed = owned), which
        subsumes the floor's guarantee (the tester's older non-empty sample
        predates the snapshot and can never be owned)."""
        src = open(os.path.join(ROOT, "webapp", "agents", "graph.py")).read()
        i = src.index("def _probe_phase1_discovery_once")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert "_identity_snapshot(_ws)" in body, (
            "the probe must snapshot the workspace BEFORE the run"
        )
        assert "_probe_owned_files(" in body, (
            "the zero-yield gate MUST select the probe's output by snapshot "
            "identity — the tester's older non-empty output must be "
            "unreadable to it (job-77 RC4, wave-22 C1)"
        )
        assert "_find_newest_output(" not in body, (
            "the mtime-window pick is gone — it was the identity-theft vector"
        )


# ─── promotion gate: a 0-item SUCCESS must not become production ─────────────


@pytest.fixture()
def fm(monkeypatch):
    import src.artifacts as artifacts

    written = {}
    monkeypatch.setattr(
        artifacts, "write", lambda key, data: written.__setitem__(key, data)
    )
    monkeypatch.setattr(artifacts, "read", lambda key: b"# draft\n")
    monkeypatch.setattr(artifacts, "exists", lambda key: False)
    return written


class TestPromotionGate:
    def _promote(self, product_count):
        from agents.graph import _promote_scraper

        return _promote_scraper(
            "acme-com", 77, "SUCCESS", None, product_count=product_count
        )

    def test_zero_item_success_does_not_promote(self, tmp_path, fm):
        ws = tmp_path / "workspace" / "acme-com"
        ws.mkdir(parents=True)
        (ws / "scraper_draft.py").write_text("# draft\n")
        from django.test.utils import override_settings

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            self._promote(0)
        assert not any(k.endswith("/scraper.py") for k in fm), (
            "a 0-item SUCCESS must not overwrite the production scraper.py "
            "(job-77: the dead adoreme draft became the site's production "
            "scraper)"
        )

    def test_nonzero_success_promotes(self, tmp_path, fm):
        ws = tmp_path / "workspace" / "acme-com"
        ws.mkdir(parents=True)
        (ws / "scraper_draft.py").write_text("# draft\n")
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            self._promote(5)
        assert any(k.endswith("/scraper.py") for k in fm)

    def test_unknown_count_keeps_legacy_promotion(self, tmp_path, fm):
        ws = tmp_path / "workspace" / "acme-com"
        ws.mkdir(parents=True)
        (ws / "scraper_draft.py").write_text("# draft\n")
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            self._promote(None)
        assert any(k.endswith("/scraper.py") for k in fm)


# ─── seed guard: 0-URL discovery must not destroy input_urls.json ────────────


class TestSeedFileGuard:
    def _load_save(self, tmp_path):
        """Extract save_urls_to_file from the requests template and exec it."""
        src = open(os.path.join(ROOT, "templates", "requests_scraper.py")).read()
        m = re.search(r"^def save_urls_to_file\(.*?(?=^def |\Z)", src, re.M | re.S)
        assert m, "save_urls_to_file not found"
        import logging

        ns = {
            "json": json, "os": os, "logging": logging,
            "logger": logging.getLogger("t.j77"),
        }
        exec(m.group(0), ns)
        return ns["save_urls_to_file"]

    def test_refuses_empty_overwrite_of_existing_seed(self, tmp_path):
        save = self._load_save(tmp_path)
        seed = tmp_path / "input_urls.json"
        seed.write_text(json.dumps({"urls": ["https://x.com/p/1"]}))
        save(str(seed), [])
        assert json.loads(seed.read_text())["urls"] == ["https://x.com/p/1"]

    def test_nonempty_refresh_still_writes(self, tmp_path):
        save = self._load_save(tmp_path)
        seed = tmp_path / "input_urls.json"
        seed.write_text(json.dumps({"urls": ["https://x.com/p/1"]}))
        save(str(seed), ["https://x.com/p/2", "https://x.com/p/3"])
        assert json.loads(seed.read_text())["urls"] == [
            "https://x.com/p/2", "https://x.com/p/3",
        ]

    def test_empty_write_to_fresh_path_still_writes(self, tmp_path):
        save = self._load_save(tmp_path)
        seed = tmp_path / "fresh.json"
        save(str(seed), [])
        assert json.loads(seed.read_text())["urls"] == []

    def test_guard_present_in_all_seed_writer_templates(self):
        for name in ("shopify_scraper.py", "playwright_scraper.py",
                     "api_scraper.py", "undetected_chromedriver_scraper.py"):
            src = open(os.path.join(ROOT, "templates", name)).read()
            assert "Refusing to overwrite" in src, (
                f"{name} save_urls_to_file lacks the empty-overwrite guard"
            )


# ─── finalize diagnosis: PASS-but-never-executed is not "cascade exhausted" ──


class TestDiagnoseNoExecution:
    def _call(self, tmp_path, monkeypatch, archive_report=None, slug="acme-com"):
        import src.artifacts as artifacts

        monkeypatch.setattr(
            artifacts, "scrapers_key",
            lambda s, *p: "scrapers/" + s + "/" + "/".join(p),
        )
        reports = {}
        if archive_report is not None:
            reports["scrapers/acme-com/analysis/test_report-74.json"] = archive_report
        monkeypatch.setattr(artifacts, "exists", lambda k: k in reports)
        monkeypatch.setattr(artifacts, "read_json", lambda k: reports[k])
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        # App-label import (matches the other root tests) — importing
        # webapp.scraper.* directly re-registers the models and raises
        # ConflictingModels.
        from scraper.tasks import _diagnose_no_execution

        return _diagnose_no_execution(slug, 74)

    def test_pass_report_reports_the_resume_gap(self, tmp_path, monkeypatch):
        msg = self._call(
            tmp_path, monkeypatch,
            {"overall_assessment": "PASS", "confidence_score": 0.85},
        )
        assert "PASS" in msg and "never ran" in msg
        assert "cascade exhausted" not in msg

    def test_fail_report_keeps_the_cascade_message(self, tmp_path, monkeypatch):
        msg = self._call(
            tmp_path, monkeypatch,
            {"overall_assessment": "FAIL", "confidence_score": 0.3},
        )
        assert "testing cascade exhausted" in msg

    def test_no_report_keeps_the_cascade_message(self, tmp_path, monkeypatch):
        msg = self._call(tmp_path, monkeypatch, archive_report=None)
        assert "testing cascade exhausted" in msg


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
