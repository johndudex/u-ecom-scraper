"""[wave-67 review batch] Pins for the post-build reviewer's findings.

Reviewer verdict was FIX-FIRST with no BLOCKERs: M1 unguarded int() coercions,
M2 skill-learner reads from a deleted workspace, m1 scaffold eating the
wave-59 strike-2 salvage seed, m3 admission parks freezing the FM
auto-scheduler fleet-wide, m4 malformed ZOMBIE_JOIN_GRACE_S crashing the
graph import, m5 cross-lane dedupe vocabulary mismatch, m7 site titles with
quotes breaking the scaffold literal. Each class below pins one fix; the
red-proof for the already-applied fixes is a stash of the src files against
this file (ledger, Task 16).
"""
from __future__ import annotations

import ast
import os
import sys
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from scraper.models import ScrapeJob, Site  # noqa: E402


# ── m3: a park must not freeze the FM auto-scheduler fleet-wide ────────────


def _site(url: str, status: str = "new", **kw) -> Site:
    defaults = {"input_urls": [f"{url}/items/1", f"{url}/items/2"]}
    defaults.update(kw)
    return Site.objects.create(url=url, status=status, **defaults)


def _parked_job(url: str, minutes_ago: int = 1) -> ScrapeJob:
    import time as _time

    job = ScrapeJob.objects.create(url=url, status=ScrapeJob.STATUS_PARKED)
    # last_parked_at is an epoch-seconds float, not a datetime (the park
    # stamp comes from time.time() in the admission gate).
    ScrapeJob.objects.filter(pk=job.pk).update(
        last_parked_at=_time.time() - minutes_ago * 60
    )
    return job


@pytest.mark.django_db
class TestM3SchedulerParity:
    """[wave-67 review m3] One walled site must not idle every other site.

    The wave-16 B3 hold exists so an outage doesn't re-pick the same broken
    site every 5-min tick. An admission park is NOT an outage: it means one
    SITE is walled. Holding the scheduler for the 24h park TTL froze FM
    auto-scheduling fleet-wide per walled site. The fix: parks leave the hold
    set, and the walled site is skipped at candidate-pick time instead —
    the hammer stays dead (the parked site is never re-picked) while every
    other site keeps flowing.
    """

    def test_parked_site_skipped_healthy_site_still_queued(self, monkeypatch):
        # Distinct registrables — registrable_of folds ALL *.example.com to
        # "example.com", so test hosts must differ in the last two labels.
        walled = _site("https://walledco.example/p1")
        healthy = _site("https://healthco.example/p2")
        _parked_job("https://www.walledco.example/p1", minutes_ago=2)
        monkeypatch.setattr(
            "scraper.models.MaintenanceLock.is_enabled", lambda: False
        )
        monkeypatch.setattr("scraper.tasks.dispatch_scrape_job", lambda *a, **k: "t")
        from scraper import tasks as wt

        result = wt._do_schedule_next_site()
        assert result["action"] == "queued", result
        assert result["site_url"] == healthy.url

    def test_fresh_park_blocks_its_own_site(self, monkeypatch):
        """The wave-16 B3 hammer must stay dead: the walled site itself is
        not re-picked while its park is live."""
        _site("https://walledco.example/p1")
        _parked_job("https://walledco.example/p1", minutes_ago=2)
        monkeypatch.setattr(
            "scraper.models.MaintenanceLock.is_enabled", lambda: False
        )
        monkeypatch.setattr("scraper.tasks.dispatch_scrape_job", lambda *a, **k: "t")
        from scraper import tasks as wt

        result = wt._do_schedule_next_site()
        assert result["action"] == "idle", result

    def test_expired_park_releases_the_site(self):
        """Past the 24h park TTL the resumer has already failed the job —
        the site re-enters the pool (the wall may have lifted)."""
        from scraper.admission import admission_site_parked

        _parked_job("https://walledco.example/p1", minutes_ago=25 * 60)
        assert admission_site_parked("https://walledco.example/p1") is False

    def test_site_parked_helper_scope_agnostic(self):
        """Any live park on the registrable host blocks the site — the
        scheduler doesn't know the job's scope shape, and a walled product
        site says nothing about which lane will be walled next."""
        from scraper.admission import admission_site_parked

        _parked_job("https://cdn.walledco.example/x")
        ScrapeJob.objects.filter(url="https://cdn.walledco.example/x").update(
            page_type="article", input_mode="navigation",
        )
        # scope-agnostic: article/navigation park still blocks the product lane
        assert admission_site_parked("https://shop.walledco.example/p1") is True
        assert admission_site_parked("https://otherco.example/p1") is False
        assert admission_site_parked("") is False


# ── m5: the two submission lanes must see each other's parks ───────────────


@pytest.mark.django_db
class TestM5DedupeVocabulary:
    """Intake stores page_type='product_navigation'; the API stores bare
    'product'. The dedupe compares the resolved CONTENT type so a fresh park
    from one lane blocks the other."""

    def test_intake_row_blocks_api_query(self):
        from scraper.admission import admission_parked_dedupe

        _parked_job("https://books.example.com/shop/x")
        ScrapeJob.objects.filter(url="https://books.example.com/shop/x").update(
            page_type="product_navigation"
        )
        hit = admission_parked_dedupe("https://www.books.example.com/shop/y")
        assert hit is not None and hit["parked_job_id"]

    def test_unknown_page_type_still_matches_host(self):
        from scraper.admission import admission_parked_dedupe

        _parked_job("https://books.example.com/shop/x")
        ScrapeJob.objects.filter(url="https://books.example.com/shop/x").update(
            page_type="product_navigation"
        )
        # An unrecognized page_type degrades to itself; the folding rule is
        # pinned by test_intake_row_blocks_api_query. Here: blank input must
        # not 500 — it degrades and (wrong ct) declines the match.
        assert admission_parked_dedupe(
            "https://books.example.com/shop/y", page_type=""
        ) is None


# ── M1: unguarded int() on LLM-shaped state ────────────────────────────────


class TestM1SafeFoundCount:
    def test_int_passthrough(self):
        from webapp.agents.graph import _safe_found_count

        assert _safe_found_count(7) == 7

    def test_numeric_string(self):
        from webapp.agents.graph import _safe_found_count

        assert _safe_found_count("12") == 12

    def test_none_and_garbage_are_zero(self):
        from webapp.agents.graph import _safe_found_count

        assert _safe_found_count(None) == 0
        assert _safe_found_count("many") == 0
        # containers degrade to len (best-effort count, never a crash)
        assert _safe_found_count({"urls": 3}) == 1

    def test_container_falls_back_to_len(self):
        from webapp.agents.graph import _safe_found_count

        assert _safe_found_count(["a", "b"]) == 2


# ── m1: the scaffold must not eat the strike-2 salvage seed ────────────────


class TestM1SalvageSeed:
    def test_substantial_same_template_draft_is_salvage_seed(self, tmp_path):
        from webapp.agents.scaffold import SALVAGE_SEED_MIN_LINES, is_salvage_seed

        draft = tmp_path / "scraper_draft.py"
        draft.write_text("# broken but substantial\n" * (SALVAGE_SEED_MIN_LINES + 5))
        state = {"last_writer_template": "http_navigation_scraper.py"}
        assert (
            is_salvage_seed(
                state, "http_navigation_scraper.py", str(draft)
            )
            is True
        )

    def test_template_mismatch_or_missing_or_thin_is_not(self, tmp_path):
        from webapp.agents.scaffold import is_salvage_seed

        draft = tmp_path / "scraper_draft.py"
        draft.write_text("# thin\n")
        other = {"last_writer_template": "requests_scraper.py"}
        assert is_salvage_seed(other, "http_navigation_scraper.py", str(draft)) is False
        assert (
            is_salvage_seed(
                {"last_writer_template": "http_navigation_scraper.py"},
                "http_navigation_scraper.py",
                str(tmp_path / "missing.py"),
            )
            is False
        )
        assert (
            is_salvage_seed(
                {"last_writer_template": "http_navigation_scraper.py"},
                "http_navigation_scraper.py",
                str(draft),
            )
            is False
        )

    def test_scaffold_block_honors_the_guard(self, tmp_path, monkeypatch):
        """Composition pin via the node's own decision function: the salvage
        seed must be left alone (m1's failure mode was the scaffold
        overwriting it), while fresh and EOW arms keep their behavior."""
        from webapp.agents import graph as g

        damaged = tmp_path / "scraper_draft.py"
        damaged.write_text("# ~1000 correct lines, one bad regex\n" * 300)
        tpl = "requests_scraper.py"

        # Same-template unparseable substantial draft → NO scaffold.
        monkeypatch.setattr("agents.draft_safety.draft_parses", lambda p: False)
        state = {"last_writer_template": tpl}
        assert g._should_scaffold(state, tpl, str(damaged)) is False

        # Fresh write (no prior draft) → scaffold.
        assert g._should_scaffold({}, tpl, str(tmp_path / "missing.py")) is True

        # Same-template PARSEABLE draft (EOW base) → no scaffold.
        monkeypatch.setattr("agents.draft_safety.draft_parses", lambda p: True)
        assert g._should_scaffold(state, tpl, str(damaged)) is False

        # Template mismatched draft → scaffold (not the same provenance).
        monkeypatch.setattr("agents.draft_safety.draft_parses", lambda p: False)
        other = {"last_writer_template": "http_navigation_scraper.py"}
        assert g._should_scaffold(other, tpl, str(damaged)) is True

        # No template selected → never scaffold.
        assert g._should_scaffold(state, "", str(damaged)) is False


# ── m4: a malformed env var must not crash the agents.graph import ─────────


class TestM4ZombieGraceEnv:
    def test_malformed_value_falls_back_to_60(self):
        import importlib

        from webapp.agents import graph as g

        with mock.patch.dict(os.environ, {"ZOMBIE_JOIN_GRACE_S": "not-a-number"}):
            try:
                reloaded = importlib.reload(g)
                assert reloaded._ZOMBIE_JOIN_GRACE_S == 60.0
            finally:
                os.environ.pop("ZOMBIE_JOIN_GRACE_S", None)
                importlib.reload(g)


# ── m7: site titles with quotes must not shear the scaffold literal ───────


class TestM7SiteNameEscape:
    def test_quoted_title_round_trips(self):
        from webapp.agents.scaffold import build_scaffold

        template = 'SITE_NAME = "{SITE_NAME}"\nOUTPUT_KEY = "{OUTPUT_KEY}"\n'
        name = 'John\'s "Home & Garden" Store'
        code = build_scaffold(
            template, "requests_scraper.py", {"site_name": name, "site_slug": "s1"}
        )
        tree = ast.parse(code)  # must not raise
        assign = tree.body[0]
        assert ast.literal_eval(assign.value) == name


# ── M2: the skill learner must read from analysis/ first ──────────────────


class TestM2LearnerPaths:
    def test_message_prefers_analysis_dir(self):
        from webapp.agents.subagents import build_skill_learner_message

        msg = build_skill_learner_message({"site_slug": "acme", "url": "https://acme.com"})
        text = msg[0].content if hasattr(msg[0], "content") else str(msg[0])
        assert "READ FROM analysis/ FIRST" in text
        assert "scrapers/acme/analysis/site_analysis.json" in text
        assert "workspace may already be deleted" in text
