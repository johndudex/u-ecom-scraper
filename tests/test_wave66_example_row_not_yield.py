"""[wave-66 e2e finding, job 672] The submitted EXAMPLE page is not yield.

Job 672 (replacements baccarat, list_page, the prod-1419 replay): the
tester's final verdict was honest — discovery probe ZERO-YIELD,
``stop_reason=all_tiers_blocked`` (the site walled mid-job, the 1419 face).
But the draft's one successful scrape was the SUBMITTED EXAMPLE PDP
(``state["url"] = .../p/252161``) re-extracted by the draft, and
``_scraper_has_real_items`` — with list_page's ``override_min=1`` — read
that single row as ground truth: GROUND-TRUTH PASS over the tester's FAIL,
promotion SUCCESS, writer-memory success entry, DB ``pc=0``. A hollow pass.

The wave-58 listing-seed veto (``_listing_seed_rows_unexpanded``) catches
rows byte-identical to the submitted LISTING seeds and is url_list-only;
the example URL is a different key on a different mode and no veto covers
it. The fix (central, per the wave-58 doctrine — one predicate, ten arms):
in ``_scraper_has_real_items``, list_page rows whose URL is the submitted
example URL do not count as items. url_list is untouched (its seeds ARE the
scope); navigation/search_term untouched (their ``url`` is not an
extraction fixture in the 672 shape).

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp python -m pytest -p no:cacheprovider -q tests/test_wave66_example_row_not_yield.py'
"""

from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from agents.nodes.route_after_testing import _scraper_has_real_items  # noqa: E402

EXAMPLE = "https://www.replacements.com/p/252161"
CATALOG_ROW = "https://www.replacements.com/p/252999"


def _state(slug, mode, tmp_path, rows, extra=None):
    ws = tmp_path / "workspace" / slug  # the predicate joins workspace/{slug}
    ws.mkdir(parents=True, exist_ok=True)
    draft = ws / "scraper_draft.py"
    draft.write_text("X = 1\n")
    out = ws / "output_2026-10-16_220000_000000_1.json"
    time.sleep(0.02)  # mtime strictly after the draft (freshness floor)
    out.write_text(json.dumps({"products": rows}))
    st = {
        "job_id": 0,
        "site_slug": slug,
        "input_mode": mode,
        "url": EXAMPLE,
        "test_report": {},
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
    }
    st.update(extra or {})
    return st


# ───────────── job-672 shape: the example row must stop counting ─────────────


def test_list_page_example_row_alone_is_not_ground_truth(tmp_path, monkeypatch):
    """The exact 672 shape: list_page, the only extracted row is the
    submitted example PDP — with override_min=1 this promoted a SUCCESS."""
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    st = _state("replacements-com", "list_page", tmp_path,
                [{"url": EXAMPLE, "title": "Baccarat Lismore",
                  "price": "$199.00"}])
    assert _scraper_has_real_items(st, min_count=1) is False


def test_list_page_catalog_row_still_counts(tmp_path, monkeypatch):
    """A row that is NOT the example is real yield — the override survives."""
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    st = _state("replacements-com", "list_page", tmp_path,
                [{"url": CATALOG_ROW, "title": "Baccarat Dom Perignon",
                  "price": "$299.00"}])
    assert _scraper_has_real_items(st, min_count=1) is True


def test_example_row_plus_catalog_row_still_counts(tmp_path, monkeypatch):
    """Zero collateral: a healthy run that also extracted the example PDP
    keeps its credit (the example is excluded, the yield remains)."""
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    st = _state("replacements-com", "list_page", tmp_path,
                [{"url": EXAMPLE, "title": "Baccarat Lismore",
                  "price": "$199.00"},
                 {"url": CATALOG_ROW, "title": "Baccarat Dom Perignon",
                  "price": "$299.00"}])
    assert _scraper_has_real_items(st, min_count=1) is True


# ───────────── scope of the bar: url_list and navigation untouched ─────────────


def test_url_list_seed_row_still_counts(tmp_path, monkeypatch):
    """url_list seeds ARE the scope — a submitted seed extracted back stays
    admissible ground truth (the wave-58 seed veto's own contract)."""
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    st = _state("seedstore-com", "url_list", tmp_path,
                [{"url": EXAMPLE, "title": "Seed PDP",
                  "price": "$50.00"}],
                extra={"input_urls": [EXAMPLE]})
    assert _scraper_has_real_items(st, min_count=1) is True


def test_navigation_example_row_still_counts(tmp_path, monkeypatch):
    """navigation/search_term keep today's semantics — the 672 intake shape
    (example PDP as an extraction fixture beside a catalog listing) only
    exists in list_page; the bar stays narrow."""
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    st = _state("navstore-com", "navigation", tmp_path,
                [{"url": EXAMPLE, "title": "Nav PDP",
                  "price": "$50.00"}])
    assert _scraper_has_real_items(st, min_count=1) is True


# ───────────── wiring pin ─────────────


def test_exclusion_lives_in_the_central_predicate():
    """The wave-58 doctrine: one predicate, ten arms. The exclusion must be
    a shared helper applied to BOTH stages of _scraper_has_real_items — the
    primary `live` computation AND the OUTPUT-AS-TRUTH fallback's own
    _live (job 672 slipped through exactly that seam: the primary rejected
    the example row, the fallback re-read the file and rescued it)."""
    src = open(os.path.join(ROOT, "webapp", "agents", "nodes",
                            "route_after_testing.py")).read()
    i = src.index("def _drop_example_rows")
    j = src.index("\ndef ", i + 10)
    helper = src[i:j]
    assert "list_page" in helper
    assert 'st.get("url")' in helper
    assert "_submitted_url_key" in helper
    k = src.index("def _scraper_has_real_items")
    body = src[k:src.index("\n# Back-compat alias", k)]
    assert body.count("_drop_example_rows(") >= 2, (
        "the exclusion must gate both the primary live set and the "
        "OUTPUT-AS-TRUTH fallback"
    )
