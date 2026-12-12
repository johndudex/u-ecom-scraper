"""Wave 76 (G1): slug-first site matching — URL drift must find the Site row.

The live falsifier (prod job 735, 2026-12): a re-run whose URL drifted from the
Site row's stored URL (scheme/path variant — site stored
``https://books.toscrape.com/catalogue/page-1.html``, job submitted
``https://books.toscrape.com/``) missed EVERY URL-exact lookup:

- ``check_tracker._find_site`` → None → ``_handle_new_site`` → the
  ``Site.objects.create`` died on ``site_slug_unique`` (IntegrityError,
  swallowed) → the graph proceeded WITHOUT the Site row and WITHOUT skip
  flags — a silent FULL REBUILD on a re-run that should have reused
  everything.
- ``_prior_completed_job`` (URL-exact) → None → even if the Site row had been
  found, the selective diff would have seen "no prior" → full run.
- ``_resolve_field_mapping``'s per-site cache (tasks.py:2722, URL-exact) →
  miss → re-paid the resolver.
- Same URL-exactness in ``_build_initial_state`` (2813), the finalize schema
  block (4726-4728) and the finalize site-update (4915), plus
  ``update_tracker_analysis`` (nodes/update_tracker_analysis.py:29).

Fix pinned here (plan §3 + amendment A7):

- NEW ``webapp/scraper/site_match.py::find_site(url)`` — ladder: (1) exact
  ``rstrip("/")`` [today's behavior, byte-identical for exact matches];
  (2) scheme-swapped variants; (3) slug arm — a row with
  ``slug == _generate_slug(url)`` is adopted ONLY when the hosts are equal
  (www/port-stripped). The slug is non-injective (``books-toscrape.com`` and
  ``books.toscrape.com`` both slug to ``books-toscrape-com``) so a same-slug
  DIFFERENT-host row is never adopted.
- ``_prior_completed_job`` widened: URL variant set first, then a same-host
  fallback whose ``url__icontains`` is ONLY a candidate superset — exact
  netloc equality (www/port-stripped) is enforced in Python, so a hostile
  URL that merely CONTAINS the victim hostname is never matched.
- Fresh-path blast radius (A7, deliberate): a drifted-URL FRESH job now also
  finds the Site row — the ``re_scrape`` interrupt path becomes reachable
  for it (today it silently started a second site record attempt). Pinned in
  ``TestFreshPathBlastRadius``.

RED-FIRST NOTE: this file is written BEFORE the implementation. The
``TestFindSite`` cases error with ModuleNotFoundError until
``scraper.site_match`` exists; the behavior cases fail on today's URL-exact
lookups. That is the point.

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave76_g1_site_matching.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes)
════════════════════════════════════════════════════════════════════════════

1. CREATE webapp/scraper/site_match.py::

       # Site row for a (possibly drifted) URL, or None. Ladder:
       # exact rstrip("/") -> scheme-swapped variants -> slug arm with host
       # equality. Degrades to None on any error.
       def find_site(url: str):
           try:
               from scraper.models import Site

               base = (url or "").rstrip("/")
               if not base:
                   return None
               row = Site.objects.filter(url=base).first()          # step 1 — today's behavior
               if row is not None:
                   return row
               variants = {base, base + "/"}                        # step 2 — scheme swap
               scheme_swapped = ("https" + base[4:]) if base.startswith("http:") \
                   else ("http" + base[5:]) if base.startswith("https:") else None
               if scheme_swapped:
                   variants |= {scheme_swapped, scheme_swapped + "/"}
               row = Site.objects.filter(url__in=sorted(variants)).first()
               if row is not None:
                   return row
               from scraper.tasks import _generate_slug             # lazy — NEVER duplicate
               slug = _generate_slug(url)                           # the slug algorithm
               if not slug:
                   return None
               host = _url_host(url)                                # urlparse().hostname, lowered
               for row in Site.objects.filter(slug=slug):           # step 3 — host equality
                   if _url_host(row.url) == host:                   # (www/port-stripped)
                       return row
               return None
           except Exception:
               return None

   (exact shape free; the CONTRACT is: exact-first, scheme variants, slug arm
   gated on www/port-stripped host equality, None on error/no match.)

2. MODIFY webapp/agents/nodes/check_tracker.py:
   - ``_find_site`` (~26): body becomes a lazy delegation
     ``from scraper.site_match import find_site; return find_site(url)``
     inside the existing try/except → None.
   - ``_handle_new_site`` (~318): replace the ``url__in=[_base, _base + "/"]``
     lookup with ``find_site(url)`` — this IS the duplicate-slug adoption: a
     slug-matched (host-equal) row is adopted + unarchived instead of
     ``Site.objects.create`` dying on ``site_slug_unique``.
   - ``_prior_completed_job`` (~121): keep ``exclude_pk`` + status filter +
     ``order_by("-completed_at")``; PRIMARY filter over the URL variant set
     {rstrip, rstrip+"/", scheme-swap, scheme-swap+"/"}; FALLBACK same-host:
     ``filter(url__icontains=hostname, ...)`` as candidate superset ONLY,
     then Python-side exact netloc equality (www/port-stripped via
     ``urlparse(...).hostname``) — never substring-adopt.

3. MODIFY webapp/scraper/tasks.py — the four rerun-critical URL-exact Site
   lookups become ``find_site(...)`` (lazy import at each call site):
   ``_resolve_field_mapping`` site cache (~2722), ``_build_initial_state``
   (~2813), ``_finalize_job`` schema block (~4726-4728), ``_finalize_job``
   site-update block (~4915).

4. MODIFY webapp/agents/nodes/update_tracker_analysis.py (~29) → find_site.

MUST-NOT (plan §3 + brief): no graph.py changes; URL-exact matches behave
byte-identically (ladder step 1 IS today's behavior); no new env vars; no
migrations; no renames of public functions; display-only lookups
(views.py 218/310/491, api readers, tasks.py 221/6646) stay untouched.
════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from datetime import timezone as dt_tz

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]

TASKS_PY = os.path.join(ROOT, "webapp", "scraper", "tasks.py")
CHECK_TRACKER_PY = os.path.join(ROOT, "webapp", "agents", "nodes", "check_tracker.py")
UPDATE_TRACKER_PY = os.path.join(
    ROOT, "webapp", "agents", "nodes", "update_tracker_analysis.py"
)

# The job-735 shape, verbatim: the Site row (and the prior COMPLETED twin)
# live at the catalogue URL; the re-run submitted the bare host root.
SITE_URL = "https://books.toscrape.com/catalogue/page-1.html"
DRIFTED_URL = "https://books.toscrape.com/"
SITE_SLUG = "books-toscrape-com"


def _quiet_event_rows(monkeypatch):
    """Patch BOTH package aliases of _log_event_row (twin-name import split):
    this file imports agents.*, whose relative ``..graph`` resolves to
    agents.graph — the wave-36 lesson recorded in test_full_rerun.py."""
    import agents.graph as _graph

    monkeypatch.setattr(_graph, "_log_event_row", lambda *a, **k: None)
    try:
        import webapp.agents.graph as _graph_wa

        monkeypatch.setattr(_graph_wa, "_log_event_row", lambda *a, **k: None)
    except ImportError:
        pass


def _make_site(url, slug, status="complete", **extra):
    from scraper import models

    kw = dict(url=url, slug=slug, status=status)
    kw.update(extra)
    return models.Site.objects.create(**kw)


def _completed_job(url, completed_at=None, **extra):
    from scraper import models

    kw = dict(
        url=url,
        status=models.ScrapeJob.STATUS_COMPLETED,
        input_mode="list_page",
        target_fields=["price", "img_url"],
    )
    if completed_at is not None:
        kw["completed_at"] = completed_at
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _find(url):
    """Lazy import — scraper.site_match does not exist yet (RED-first)."""
    from scraper.site_match import find_site

    return find_site(url)


def _fn_block(path, name):
    """Source block of a top-level function (house source-threading style)."""
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    i = src.find(f"def {name}(")
    assert i != -1, f"{name} missing from {path}"
    j = src.find("\ndef ", i + 1)
    return src[i : j if j != -1 else len(src)]


# ────────────────────────────── find_site ladder ─────────────────────────────


class TestFindSite:
    def test_exact_url_matches_first(self):
        """Ladder step 1 is today's behavior: exact (rstrip'd) URL match — and
        it WINS over a slug-only candidate when both exist."""
        row_exact = _make_site(
            "https://exact.example/products", "exact-example-products"
        )
        # Same host, different path — THIS row owns the generated slug
        # (_generate_slug is host-based: both URLs slug to "exact-example").
        _make_site("https://exact.example/catalogue", "exact-example")

        got = _find("https://exact.example/products")
        assert got is not None and got.pk == row_exact.pk, (
            "exact URL match must win over the slug-matched row"
        )
        # Trailing slash rstrip — today's only normalization, kept.
        got2 = _find("https://exact.example/products/")
        assert got2 is not None and got2.pk == row_exact.pk

    def test_scheme_variant_matches_same_row(self):
        """Ladder step 2: http↔https drift finds the SAME row (both slash
        variants)."""
        row = _make_site("https://scheme.example/products", "scheme-example")

        got = _find("http://scheme.example/products")
        assert got is not None and got.pk == row.pk
        got2 = _find("http://scheme.example/products/")
        assert got2 is not None and got2.pk == row.pk

    def test_path_variant_adopts_slug_row(self):
        """Ladder step 3, the job-735 falsifier: site stored at the catalogue
        URL, lookup at the host root → the slug-matched row IS adopted."""
        row = _make_site(SITE_URL, SITE_SLUG)

        got = _find(DRIFTED_URL)
        assert got is not None and got.pk == row.pk, (
            "a drifted-URL lookup must find the Site row via its slug"
        )

    def test_slug_row_different_host_not_adopted(self):
        """A7 hardening: the slug is non-injective — ``books-toscrape.com``
        and ``books.toscrape.com`` BOTH slug to ``books-toscrape-com``. A
        same-slug row on a different host must NOT be adopted → None."""
        _make_site("https://books-toscrape.com/", SITE_SLUG)

        assert _find(DRIFTED_URL) is None, (
            "slug collision across hosts must not adopt the row"
        )

    def test_slug_arm_www_variant_host_equality(self):
        """Host equality on the slug arm is www/port-STRIPPED: intake mints
        slugs from the www-stripped host, so a site stored with ``www.``
        must be found by its bare-host variant (and vice versa)."""
        row = _make_site("https://www.example.co.uk/collection", "example-co-uk")

        got = _find("https://example.co.uk/")
        assert got is not None and got.pk == row.pk, (
            "www-prefixed stored URL must match the bare-host lookup"
        )

    def test_no_match_returns_none(self):
        _make_site("https://other.example/x", "other-example")

        assert _find("https://unknown.example/") is None


# ───────────────────────── check_tracker rerun behavior ──────────────────────


def _drifted_state(**extra):
    base = {
        "job_id": 999,  # NOT the twin's id (house pattern: SessionLog FK safety)
        "url": DRIFTED_URL,
        "site_slug": SITE_SLUG,
        "sample_only": True,
        "rescrape": True,
        "input_mode": "list_page",
        "target_fields": ["price", "img_url"],
        "search_criteria": "",
        "skip_approvals": True,
    }
    base.update(extra)
    return base


class TestCheckTrackerRerun:
    def test_rerun_with_drifted_url_sets_skip_flags_not_full_rebuild(
        self, tmp_path, monkeypatch
    ):
        """The core falsifier kill: re-run with a drifted URL against a
        complete Site + identical completed twin → the SELECTIVE rescrape
        path (skip flags all True), NOT _handle_new_site's silent full
        rebuild, and no duplicate Site row."""
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings
        from scraper import models

        _quiet_event_rows(monkeypatch)
        site = _make_site(SITE_URL, SITE_SLUG, status="complete")
        _completed_job(SITE_URL, completed_at=datetime(2026, 11, 30, tzinfo=dt_tz.utc))

        # [wave-93.2 D4] reuse now requires passing-generation evidence;
        # this pin is about the drifted-URL ROUTING, so license the reuse.
        _arch = tmp_path / "scrapers" / SITE_SLUG / "analysis"
        _arch.mkdir(parents=True, exist_ok=True)
        (_arch / "test_report.json").write_text(
            '{"overall_assessment": "PASS"}', encoding="utf-8"
        )

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_drifted_state())

        assert cmd.goto == "setup_workspace"
        assert cmd.update.get("skip_site_analysis") is True, (
            "drifted-URL rerun must take the reuse path, not a full rebuild"
        )
        assert cmd.update.get("skip_product_analysis") is True
        assert cmd.update.get("skip_code_generation") is True
        assert cmd.update.get("known_site_rerun") is True
        site.refresh_from_db()
        assert site.status == "in_progress"
        assert models.Site.objects.count() == 1, "no duplicate Site row"

    def test_handle_new_site_adopts_slug_row_no_integrity_error(self, tmp_path):
        """The duplicate-slug adoption: an existing slug row + drifted URL →
        the row is ADOPTED (status in_progress, archived_at cleared) instead
        of Site.objects.create dying on site_slug_unique (swallowed today →
        the run proceeds site-less)."""
        from agents.nodes.check_tracker import _handle_new_site
        from django.utils import timezone as dj_tz
        from scraper import models

        site = _make_site(
            SITE_URL,
            SITE_SLUG,
            status="complete",
            archived_at=dj_tz.now(),
        )

        cmd = _handle_new_site(DRIFTED_URL, SITE_SLUG, "shopping")

        site.refresh_from_db()
        assert site.status == "in_progress", "slug row must be adopted"
        assert site.archived_at is None, "adoption un-archives the row"
        assert models.Site.objects.count() == 1, (
            "no second row minted (today: create dies on site_slug_unique)"
        )
        assert cmd.update.get("site_status") == "in_progress"
        assert cmd.goto == "setup_workspace"


# ─────────────────────────── _prior_completed_job ────────────────────────────


class TestPriorCompletedJob:
    def _prior(self, url, exclude_pk=None):
        from agents.nodes.check_tracker import _prior_completed_job

        return _prior_completed_job(url, exclude_pk=exclude_pk)

    def test_scheme_variant_finds_prior(self):
        """Primary filter covers the URL variant set: scheme swap + trailing
        slash both find the prior COMPLETED twin."""
        job = _completed_job(
            "https://variant.example/products",
            completed_at=datetime(2026, 11, 1, tzinfo=dt_tz.utc),
        )

        prior = self._prior("http://variant.example/products")
        assert prior is not None and prior.pk == job.pk
        prior2 = self._prior("https://variant.example/products/")
        assert prior2 is not None and prior2.pk == job.pk

    def test_same_host_newest_wins(self):
        """Fallback (A4's site-scoped newest-wins): different paths on the
        same host — the NEWEST completed_at wins."""
        older = _completed_job(
            "https://newest.example/catalogue",
            completed_at=datetime(2026, 11, 10, tzinfo=dt_tz.utc),
        )
        newer = _completed_job(
            "https://newest.example/collection",
            completed_at=datetime(2026, 11, 20, tzinfo=dt_tz.utc),
        )

        prior = self._prior("https://newest.example/")
        assert prior is not None and prior.pk == newer.pk, (
            "same-host fallback must pick the newest COMPLETED row"
        )
        assert prior.pk != older.pk

    def test_same_host_www_and_port_variants(self):
        """Netloc equality on the fallback is www/port-stripped: a prior at
        ``www.host`` or ``host:8443`` is same-site for a bare-host lookup."""
        job_www = _completed_job(
            "https://www.wpx.example/collection",
            completed_at=datetime(2026, 11, 25, tzinfo=dt_tz.utc),
        )
        job_port = _completed_job(
            "https://wpx.example:8443/x",
            completed_at=datetime(2026, 11, 28, tzinfo=dt_tz.utc),
        )

        prior = self._prior("https://wpx.example/")
        assert prior is not None and prior.pk == job_port.pk, (
            "port-stripped netloc equality must hold"
        )
        prior2 = self._prior("https://wpx.example/", exclude_pk=job_port.pk)
        assert prior2 is not None and prior2.pk == job_www.pk, (
            "www-stripped netloc equality must hold"
        )

    def test_variant_match_beats_newer_same_host_job(self):
        """Ladder order: the primary URL-variant match wins even when a NEWER
        completed job exists on the same host (the fallback must not steal)."""
        job_exact = _completed_job(
            "https://pref.example/products",
            completed_at=datetime(2026, 11, 1, tzinfo=dt_tz.utc),
        )
        _completed_job(
            "https://pref.example/other",
            completed_at=datetime(2026, 11, 30, tzinfo=dt_tz.utc),
        )

        prior = self._prior("https://pref.example/products/")
        assert prior is not None and prior.pk == job_exact.pk, (
            "URL variant match outranks a newer same-host row"
        )

    def test_hostile_substring_url_not_matched(self):
        """A7: ``url__icontains`` is a candidate superset ONLY. A prior whose
        URL merely CONTAINS the victim hostname (in a path/query) must never
        be adopted by the same-host fallback."""
        _completed_job(
            "https://evil-example.com/redirect?u=https://victim.example/real",
            completed_at=datetime(2026, 11, 30, tzinfo=dt_tz.utc),
        )

        assert self._prior("https://victim.example/") is None, (
            "substring containment is NOT host equality"
        )

    def test_exclude_pk_still_excludes(self):
        """Byte-compat guard: exclude_pk keeps excluding (the running job is
        never its own prior)."""
        job_a = _completed_job(
            "https://excl.example/x",
            completed_at=datetime(2026, 11, 20, tzinfo=dt_tz.utc),
        )
        job_b = _completed_job(
            "https://excl.example/x",
            completed_at=datetime(2026, 11, 10, tzinfo=dt_tz.utc),
        )

        prior = self._prior("https://excl.example/x", exclude_pk=job_a.pk)
        assert prior is not None and prior.pk == job_b.pk


# ─────────────────── field-mapping site cache under URL drift ────────────────


class TestFieldMappingCache:
    def test_mapping_site_cache_hit_under_url_drift(self, monkeypatch):
        """tasks.py:2722's site-cache lookup is URL-exact today — a drifted
        re-run re-pays the resolver (LLM leg) even though the slug-matched
        Site row holds the cached blob for the identical chip contract. After
        W76 the cache is read via find_site and resolve_mapping NEVER runs."""
        import scraper.tasks as tasks_mod

        from src import field_mapping as fm

        monkeypatch.setenv("FIELD_MAPPING_ENABLED", "1")

        chips = ["price", "img_url"]
        want_hash = fm.content_hash_for(chips, "product")
        cached_blob = {
            "mapping": {
                "price": {"target": "price", "source": "verbatim"},
                "img_url": {"target": "image_url", "source": "alias"},
            },
            "resolved_fields": ["price", "image_url"],
            "content_hash": want_hash,
            "warnings": [],
        }
        _make_site(
            SITE_URL, SITE_SLUG, field_mapping_cache={want_hash: cached_blob}
        )
        from scraper import models

        job = models.ScrapeJob.objects.create(
            url=DRIFTED_URL,
            status=models.ScrapeJob.STATUS_RUNNING,
            input_mode="list_page",
            target_fields=chips,
            page_type="product",
        )

        calls: list = []

        def _spy_resolve(*a, **k):
            calls.append(1)
            return {}, []

        monkeypatch.setattr(fm, "resolve_mapping", _spy_resolve)

        blob, resolved, _notes = tasks_mod._resolve_field_mapping(job)

        assert blob == cached_blob, (
            "cache hit on the slug-matched Site row (today: URL-exact miss)"
        )
        assert resolved == ["price", "image_url"]
        assert calls == [], "cache hit must not run the resolver (LLM leg)"


# ───────────────────── A7: fresh-path blast radius (deliberate) ──────────────


class TestFreshPathBlastRadius:
    """A7 honest blast radius: the fresh-create path DOES change. A drifted
    FRESH job (rescrape NOT set) now finds the complete Site row → the
    ``re_scrape`` interrupt / auto re-scrape arms become reachable. Today it
    silently falls into _handle_new_site (create dies on the slug unique
    constraint, swallowed) and runs as if the site were brand new."""

    def test_fresh_drifted_url_reaches_re_scrape_interrupt(
        self, tmp_path, monkeypatch
    ):
        import agents.nodes.check_tracker as ct
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        _quiet_event_rows(monkeypatch)
        _make_site(SITE_URL, SITE_SLUG, status="complete")

        captured: dict = {}

        def _fake_interrupt(payload):
            captured.update(payload)
            return {"decision": "reject"}  # Cancel → the __end__ branch

        monkeypatch.setattr(ct, "interrupt", _fake_interrupt)

        state = _drifted_state(rescrape=False, skip_approvals=False)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(state)

        assert captured.get("reason") == "re_scrape", (
            "a fresh drifted job against a complete site must reach the "
            "re_scrape interrupt (today: silently treated as a new site)"
        )
        assert cmd.goto == "__end__"  # the Cancel branch of _handle_complete

    def test_fresh_drifted_url_skip_approvals_auto_rescrape(
        self, tmp_path, monkeypatch
    ):
        """Interrupt-free companion: skip_approvals (intake's unattended
        contract) on the found complete row takes _handle_complete's auto
        re-scrape arm — proof the row is FOUND, not just re-created."""
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        _quiet_event_rows(monkeypatch)
        site = _make_site(SITE_URL, SITE_SLUG, status="complete")

        state = _drifted_state(rescrape=False, skip_approvals=True)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(state)

        site.refresh_from_db()
        assert site.status == "in_progress"
        assert cmd.goto == "setup_workspace"
        assert cmd.update.get("human_response", {}).get("decision") == "approve"


# ───────────────── source threading: every lookup delegates (W76 §3) ─────────


class TestLookupDelegation:
    """House source-threading pins (test_full_rerun.TestForceFullThreading
    style) for the four tasks.py lookups + update_tracker_analysis that have
    no dedicated behavior test: after W76 they all go through find_site."""

    def test_check_tracker_find_site_delegates(self):
        block = _fn_block(CHECK_TRACKER_PY, "_find_site")
        assert "site_match" in block, "_find_site must delegate to site_match"

    def test_check_tracker_handle_new_site_delegates(self):
        block = _fn_block(CHECK_TRACKER_PY, "_handle_new_site")
        assert "find_site" in block or "site_match" in block, (
            "_handle_new_site's lookup must be slug-first via find_site"
        )

    def test_resolve_field_mapping_uses_find_site(self):
        block = _fn_block(TASKS_PY, "_resolve_field_mapping")
        assert "find_site" in block, "site-cache lookup (~2722) must delegate"

    def test_build_initial_state_uses_find_site(self):
        block = _fn_block(TASKS_PY, "_build_initial_state")
        assert "find_site" in block, "initial-state Site lookup (~2813) must delegate"

    def test_finalize_job_uses_find_site_twice(self):
        block = _fn_block(TASKS_PY, "_finalize_job")
        assert block.count("find_site") >= 2, (
            "both _finalize_job lookups (schema block ~4726, site update "
            "~4915) must delegate"
        )

    def test_update_tracker_analysis_uses_find_site(self):
        block = _fn_block(UPDATE_TRACKER_PY, "update_tracker_analysis")
        assert "find_site" in block, "node lookup (~29) must delegate"


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
