"""[wave-67 S2] Sitemap-first discovery rung + 0-URL auto-pivot.

Prod proof: 1309 (cotswoldco, 127.2min) — 6 writer windows / 7 tester cycles
re-derived render-based discovery against a Next.js/Algolia client-hydrated
listing while the site's sitemap held the catalog the whole time: tester E
PASSed via "sitemap lane parsed 9677 locs → 1630 category nodes → kept 43
PDP URLs", and the final execution ran sitemap discovery in 3.4s. Nothing in
the strategy layer ranks sitemap discovery, so the ladder flip-flopped
playwright→http_navigation→playwright instead of pivoting.

The fix (plan S2): a deterministic sitemap discovery rung
(``src/sitemap_discovery.py`` — robots.txt ``Sitemap:`` → /sitemap.xml →
/sitemap_index.xml → child sitemaps, PDP-leaf classification reusing
src.discovery's scorer, DiscoveryResult-compatible output) + a one-shot
0-URL auto-pivot in ``_decide_strategy`` that stamps the sitemap lane onto
the next window, surfaced to the writer as an imperative directive.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_s2_sitemap_pivot.py -q'
"""
from __future__ import annotations

import importlib
import os
import sys
import types
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph = importlib.import_module("agents.graph")  # noqa: E402
subagents = importlib.import_module("agents.subagents")  # noqa: E402
sitemap = importlib.import_module("src.sitemap_discovery")  # noqa: E402

ORIGIN = "https://shop-example-com"
PDP_A = f"{ORIGIN}/products/canvas-tote-bag-natural"
PDP_B = f"{ORIGIN}/products/linen-shirt-oatmeal"
PDP_C = f"{ORIGIN}/shop/p/ceramic-mug-small"
CAT_A = f"{ORIGIN}/collections/sale"
CAT_B = f"{ORIGIN}/pages/about-us"


def _urlset(locs: list[str]) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"<url><loc>{u}</loc></url>\n" for u in locs)
        + "</urlset>"
    )


def _index(children: list[str]) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"<sitemap><loc>{c}</loc></sitemap>\n" for c in children)
        + "</sitemapindex>"
    )


def _fake_get(pages: dict[str, tuple[int, str]], calls: list[str] | None = None):
    """http_get contract: url -> (body, status). Missing URLs = 404."""

    def get(url: str):
        if calls is not None:
            calls.append(url)
        status, body = pages.get(url, (404, ""))
        return (body, status)

    return get


class TestSitemapRung:
    def test_flat_sitemap_classifies_pdp_leaves(self):
        get = _fake_get(
            {f"{ORIGIN}/sitemap.xml": (200, _urlset([PDP_A, PDP_B, CAT_A, CAT_B]))}
        )
        result = sitemap.discover_item_urls(f"{ORIGIN}/collections/all", get)
        assert PDP_A in result.urls and PDP_B in result.urls
        assert CAT_A not in result.urls, "a bare category leaf is not a PDP"
        assert result.stop_reason in ("target_met", "no_next_link", "no_new_items")
        assert result.pages_visited >= 1

    def test_sitemap_index_fetches_children_bounded(self):
        calls: list[str] = []
        children = [f"{ORIGIN}/sitemaps/products-{i}.xml" for i in range(12)]
        pages = {f"{ORIGIN}/sitemap_index.xml": (200, _index(children))}
        for c in children:
            pages[c] = (200, _urlset([f"{ORIGIN}/products/item-{c[-6]}-blue"]))
        get = _fake_get(pages, calls)
        result = sitemap.discover_item_urls(
            f"{ORIGIN}/", get, max_children=3
        )
        child_fetches = [u for u in calls if "/sitemaps/products-" in u]
        assert len(child_fetches) <= 3, "child sitemaps are bounded"
        assert result.urls, "locs from fetched children must surface"

    def test_robots_txt_directive_is_a_fallback_source(self):
        get = _fake_get(
            {
                f"{ORIGIN}/sitemap.xml": (404, ""),
                f"{ORIGIN}/sitemap_index.xml": (404, ""),
                f"{ORIGIN}/robots.txt": (
                    200,
                    "User-agent: *\nDisallow: /cart\n"
                    f"Sitemap: {ORIGIN}/sitemaps/main.xml\n",
                ),
                f"{ORIGIN}/sitemaps/main.xml": (200, _urlset([PDP_A, PDP_B])),
            }
        )
        result = sitemap.discover_item_urls(f"{ORIGIN}/", get)
        assert PDP_A in result.urls

    def test_all_fetches_fail_is_navigate_error(self):
        get = _fake_get({})  # everything 404
        result = sitemap.discover_item_urls(f"{ORIGIN}/", get)
        assert result.urls == []
        assert result.stop_reason == "navigate_error", (
            "nothing could be fetched at all — an access wall, not exhaustion"
        )

    def test_fetched_but_empty_is_no_new_items(self):
        get = _fake_get({f"{ORIGIN}/sitemap.xml": (200, _urlset([]))})
        result = sitemap.discover_item_urls(f"{ORIGIN}/", get)
        assert result.urls == []
        assert result.stop_reason == "no_new_items", (
            "the sitemap was reachable and empty — genuinely exhausted"
        )

    def test_target_met_caps_the_list(self):
        locs = [f"{ORIGIN}/products/item-{i}-red" for i in range(50)]
        get = _fake_get({f"{ORIGIN}/sitemap.xml": (200, _urlset(locs))})
        result = sitemap.discover_item_urls(
            f"{ORIGIN}/", get, target_urls=5
        )
        assert len(result.urls) == 5
        assert result.stop_reason == "target_met"

    def test_known_pdp_url_calibrates_the_ranking(self):
        """Same score, different shape: locs shaped like the KNOWN sample PDP
        rank first — the strategy layer knows a real PDP (the sample URL);
        its shape is the one measurement the classifier can trust."""
        weird_deep = f"{ORIGIN}/a/b/c/d/deep-hyphenated-page"
        same_shape = PDP_A
        get = _fake_get(
            {f"{ORIGIN}/sitemap.xml": (200, _urlset([weird_deep, same_shape]))}
        )
        result = sitemap.discover_item_urls(
            f"{ORIGIN}/", get, known_pdp_url=PDP_A
        )
        assert result.urls[:1] == [same_shape], (
            "the sample PDP's shape is the measured truth — it leads the yield"
        )

    def test_never_empties_the_yield_on_a_guess(self):
        """All locs score 0 (no signals either way) → keep them ALL — the
        same defensive rule as src.discovery.pdp_candidates: emptying a yield
        on a heuristic guess turns a working crawl into a zero-discovery
        failure."""
        flat = [f"{ORIGIN}/x{i}" for i in range(4)]
        get = _fake_get({f"{ORIGIN}/sitemap.xml": (200, _urlset(flat))})
        result = sitemap.discover_item_urls(f"{ORIGIN}/", get)
        assert len(result.urls) == 4

    def test_deterministic_order(self):
        locs = [PDP_B, CAT_A, PDP_A, PDP_C]
        pages = {f"{ORIGIN}/sitemap.xml": (200, _urlset(locs))}
        r1 = sitemap.discover_item_urls(f"{ORIGIN}/", _fake_get(dict(pages)))
        r2 = sitemap.discover_item_urls(f"{ORIGIN}/", _fake_get(dict(pages)))
        assert r1.urls == r2.urls

    def test_soup_body_is_supported(self):
        """Drafts fetch through fetch_page → (BeautifulSoup, status). The
        rung must accept a soup body (find loc elements) as well as raw XML
        text."""

        class FakeSoup:
            def __init__(self, locs):
                self._locs = locs

            def findall(self, name):
                return [
                    types.SimpleNamespace(get_text=lambda u=u: u) for u in self._locs
                ]

        get = _fake_get({f"{ORIGIN}/sitemap.xml": (200, "")})
        # bypass _fake_get's tuple: return a soup directly for the sitemap
        def getter(url):
            if url.endswith("/sitemap.xml"):
                return (FakeSoup([PDP_A, PDP_B]), 200)
            return ("", 404)

        result = sitemap.discover_item_urls(f"{ORIGIN}/", getter)
        assert PDP_A in result.urls


SLUG = "s2-pivot-example-com"


@pytest.fixture()
def s2_env(tmp_path, monkeypatch):
    """Hermetic ``_decide_strategy`` harness for the pivot (no probe: the
    derivation pick carries no rung evidence, so the S1 hook never arms)."""
    ws = tmp_path / "workspace" / SLUG
    ws.mkdir(parents=True)
    monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
    monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
    rows: list[str] = []
    monkeypatch.setattr(
        graph, "_log_event_row", lambda job_id, agent, content: rows.append(content)
    )
    monkeypatch.setattr(
        graph,
        "_enforce_anti_bot_strategy",
        lambda analysis, slug, filename: analysis,
    )
    monkeypatch.setattr(
        graph, "_apply_listing_seed_strategy", lambda analysis, state: analysis
    )
    monkeypatch.setattr(
        graph,
        "_derive_strategy",
        lambda state: {
            "strategy": "http_navigation",
            "proxy_tier": "none",
            "connectivity": {"method_that_worked": "browser_none"},
        },
    )
    return {"rows": rows, "ws": ws}


def _zero_url_state(**over):
    st = {
        "job_id": 0,
        "site_slug": SLUG,
        "skip_approvals": True,
        "url": "https://shop-example-com/collections/all",
        "scraper_analysis": {"strategy": "http_requests", "proxy_tier": "none"},
        "test_report": {
            "overall_assessment": "FAIL",
            "discovery_coverage": {
                "stop_reason": "empty_render",
                "found": 0,
                "discovered_urls": 0,
            },
        },
        "strategies_tried": [],
    }
    st.update(over)
    return st


class TestZeroUrlPivot:
    def test_zero_url_verdict_stamps_the_sitemap_lane(self, s2_env):
        out = graph._decide_strategy(_zero_url_state())
        update = getattr(out, "update", {}) or {}
        analysis = update.get("scraper_analysis") or {}
        assert analysis.get("discovery_lane") == "sitemap", (
            "the first 0-URL discovery verdict must pivot discovery to the "
            "sitemap rung (1309: 6 windows to reach what sitemap holds)"
        )
        assert any("[DISCOVERY-PIVOT]" in r for r in s2_env["rows"])
        on_disk = s2_env["ws"] / "scraper_analysis.json"
        assert '"discovery_lane": "sitemap"' in on_disk.read_text(encoding="utf-8")

    def test_no_pivot_on_a_crash_report(self, s2_env):
        st = _zero_url_state(
            test_report={
                "overall_assessment": "FAIL",
                "crash_error": "Traceback (most recent call last): AttributeError",
            }
        )
        out = graph._decide_strategy(st)
        update = getattr(out, "update", {}) or {}
        assert "discovery_lane" not in (update.get("scraper_analysis") or {})

    def test_no_pivot_when_discovery_found_items(self, s2_env):
        st = _zero_url_state()
        st["test_report"]["discovery_coverage"] = {
            "stop_reason": "no_new_items",
            "found": 12,
            "discovered_urls": 12,
        }
        out = graph._decide_strategy(st)
        update = getattr(out, "update", {}) or {}
        assert "discovery_lane" not in (update.get("scraper_analysis") or {})

    def test_dedup_flat_is_in_the_zero_url_family(self, s2_env):
        st = _zero_url_state()
        st["test_report"]["discovery_coverage"] = {
            "stop_reason": "dedup_flat",
            "found": 0,
        }
        out = graph._decide_strategy(st)
        update = getattr(out, "update", {}) or {}
        assert (update.get("scraper_analysis") or {}).get(
            "discovery_lane"
        ) == "sitemap"

    def test_pivot_fires_once_per_site_chain(self, s2_env):
        """A prior sitemap lane that STILL returned 0 URLs must not re-stamp —
        the writer had its chance; the lane never loops."""
        st = _zero_url_state(
            scraper_analysis={
                "strategy": "http_navigation",
                "discovery_lane": "sitemap",
            }
        )
        out = graph._decide_strategy(st)
        update = getattr(out, "update", {}) or {}
        assert not any("[DISCOVERY-PIVOT]" in r for r in s2_env["rows"]), (
            "no second pivot once the lane already ran"
        )
        assert "discovery_lane" not in (update.get("scraper_analysis") or {})


class TestWriterLaneDirective:
    def _state(self, analysis):
        return {
            "url": "https://shop-example-com",
            "site_slug": SLUG,
            "sample_url": PDP_A,
            "product_url": PDP_A,
            "input_mode": "navigation",
            "search_criteria": "canvas tote",
            "content_type": "product",
            "page_type": "product",
            "scraper_analysis": analysis,
        }

    def test_sitemap_lane_renders_the_imperative_directive(self):
        msgs = subagents.build_code_writer_message(
            self._state({"strategy": "playwright", "discovery_lane": "sitemap"})
        )
        content = msgs[0].content
        assert "src.sitemap_discovery" in content, (
            "the writer must be pointed at the deterministic rung module"
        )
        assert "SITEMAP FIRST" in content or "sitemap first" in content.lower()
        assert PDP_A in content, "the known sample PDP calibrates the classifier"

    def test_no_directive_without_the_lane(self):
        msgs = subagents.build_code_writer_message(
            self._state({"strategy": "playwright"})
        )
        assert "sitemap_discovery" not in msgs[0].content


class TestS2SourcePins:
    def test_pivot_sits_before_persist_in_decide_strategy(self):
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            src = fh.read()
        node = src[src.index("def _decide_strategy(") : src.index("_STRATEGY_ESCALATION = [")]
        i_pivot = node.index("[DISCOVERY-PIVOT]")
        # the persist WRITE, not the anti-bot authority's filename arg
        i_persist = node.index("scraper_analysis.json", i_pivot)
        assert i_pivot < i_persist, (
            "the lane stamp must ride the persisted artifact code_writer reads"
        )

    def test_lane_section_renders_inside_scraper_analysis_section(self):
        with open(os.path.join(ROOT, "webapp", "agents", "subagents.py")) as fh:
            src = fh.read()
        i_helper = src.index("def _discovery_lane_section")
        i_use = src.index("discovery_lane_section", i_helper + 10)
        assert i_use > i_helper
