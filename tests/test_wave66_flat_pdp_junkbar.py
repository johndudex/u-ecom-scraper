"""[wave-66 e2e finding, job 673] Flat-PDP false positive in the wave-50
nav-tree junk bar.

Job 673 (royaldesign mixing-bowls, list_page): the tester PASSed with 42
discovered PDPs, run_execution extracted rows — and ``_shallow_section_gate``
vetoed the run: ``43/43 discovered URLs are shallower section links under
the listing's own first path segment '/us'``. The convicted example,
``https://royaldesign.com/us/margrethe-bowls-4-pieces?p=376355``, is a real
product page. Royaldesign hosts PDPs in a FLAT namespace (``/{locale}/
{slug}``, two segments) while category listings sit deep (``/us/kitchen/
kitchen-utensils/mixing-bowls``, four) — so every genuine PDP is "shallower
than the listing" and the depth heuristic reads the whole catalog as a
navigation tree. Two conjuncts of ``_exempt_leaf_item`` missed it:

1. the digit arm requires ``len(segs) >= 3`` (calibrated for nested PDP
   namespaces like ``/catalog/item/12345``) — a flat 2-segment PDP with an
   embedded digit (``margrethe-bowls-4-pieces``) never reaches it;
2. the strongest item signal on the wire — the sku query ``?p=376355`` —
   is invisible: ``_path_segments`` drops the query entirely.

The fix widens ``_exempt_leaf_item`` (the leaf-item judgment), NOT the
gate's share threshold: sku-class query params with digit-bearing values
exempt; the digit arm also accepts depth-2 slugs that are hyphenated
multi-token (``margrethe-bowls-4-pieces``) — bare junk shapes (``/sec3``),
pagination counters (``/page-2``, ``/fiction/page-2``) and nav tokens
(``/us/sale?p=987654``) stay depth-judged. Every test below that is not a
job-673 shape is an anti-regression pin: the bar must keep firing on the
wave-50/56/56b corpus.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp python -m pytest -p no:cacheprovider -q tests/test_wave66_flat_pdp_junkbar.py'
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()  # src.discovery_quality imports django.conf settings

from src.discovery_quality import (  # noqa: E402
    _exempt_leaf_item,
    shallow_section_links,
)

LISTING = "https://royaldesign.com/us/kitchen/kitchen-utensils/mixing-bowls"


def _gate(urls):
    return shallow_section_links(LISTING, urls)


# ───────────── job-673 shapes: the false positive must stop ─────────────


def test_job673_flat_pdp_set_does_not_fire():
    """The exact job-673 shape: 43 flat PDPs under /us, all with sku
    queries, under a 4-segment listing — the bar must NOT fire."""
    urls = [
        f"https://royaldesign.com/us/margrethe-bowls-4-pieces?p={376000 + i}"
        for i in range(43)
    ]
    res = _gate(urls)
    assert res["fired"] is False, (
        f"job-673 false positive reproduced: {res['suspicious']}/{res['checked']}"
    )


def test_flat_digit_slug_is_exempt_even_without_query():
    """The depth-2 hyphenated digit slug (``margrethe-bowls-4-pieces``) is a
    leaf item on its path shape alone — the digit arm must not require a
    nested (>=3 segment) namespace for multi-token slugs."""
    assert _exempt_leaf_item(
        "https://royaldesign.com/us/margrethe-bowls-4-pieces",
        ["us", "margrethe-bowls-4-pieces"],
    )


def test_sku_query_arm_exempts_plain_flat_slugs():
    """A flat PDP whose slug carries no digit is still a leaf when the sku
    rides the query (?p=376355-class params)."""
    for query in ("?p=376355", "?pid=12345678", "?variant=987654321",
                  "?sku=A1B2C3", "?productId=555"):
        url = f"https://royaldesign.com/us/rosti-bowl{query}"
        assert _exempt_leaf_item(url, ["us", "rosti-bowl"]), url


def test_non_sku_or_non_digit_queries_do_not_exempt():
    """Tracking / sort / search params are not item identity — a bare flat
    slug with only those stays depth-judged (it may still be exempt through
    the digit arm if its path carries digits; here it does not)."""
    for query in ("?utm_source=feed", "?sort=new", "?color=blue", "?q=x"):
        url = f"https://royaldesign.com/us/rosti-bowl{query}"
        assert not _exempt_leaf_item(url, ["us", "rosti-bowl"]), url


# ───────────── anti-regressions: the bar keeps its teeth ─────────────


def test_genuine_nav_tree_still_fires():
    """The wave-50 prey: shallow section links under the listing's first
    segment, no item signal anywhere."""
    urls = [f"https://royaldesign.com/us/{s}"
            for s in ("kitchen", "tableware", "sale", "new-in", "brands",
                      "gifts", "designers")]
    res = _gate(urls)
    assert res["fired"] is True
    assert res["suspicious"] == res["checked"]


def test_nav_token_with_digit_query_stays_suspicious():
    """/us/sale?p=987654 — a nav directory wearing a big numeric query is
    still navigation: the nav-token veto must outrank the sku-query arm."""
    assert not _exempt_leaf_item(
        "https://royaldesign.com/us/sale?p=987654", ["us", "sale"])


def test_bare_junk_shapes_stay_suspicious():
    """The wave-50 junk shapes: bare keyword slugs and numeric section
    counters with no hyphenation — depth-judged as before."""
    for url, segs in (
        ("https://royaldesign.com/us/baby", ["us", "baby"]),
        ("https://royaldesign.com/us/sec3", ["us", "sec3"]),
        ("https://royaldesign.com/us/abc12", ["us", "abc12"]),
    ):
        assert not _exempt_leaf_item(url, segs), url


def test_pagination_counters_stay_suspicious():
    """Depth-2 pagination (``/us/page-2``, ``/us/p-3``) must stay in the
    suspicious set — the hyphenated digit arm carves counters out."""
    for url, segs in (
        ("https://royaldesign.com/us/page-2", ["us", "page-2"]),
        ("https://royaldesign.com/us/p-3", ["us", "p-3"]),
    ):
        assert not _exempt_leaf_item(url, segs), url
    res = _gate([f"https://royaldesign.com/us/page-{i}" for i in range(2, 9)])
    assert res["fired"] is True


def test_wave56b_terminal_nav_guards_keep_working():
    """``/us/sale.html`` keeps hiding nowhere: suffix stripping + terminal
    tokens still out-rank the new arms."""
    assert not _exempt_leaf_item(
        "https://royaldesign.com/us/sale.html", ["us", "sale.html"])


def test_pure_numeric_flat_pdp_is_exempt():
    """Same flat namespace, id-style: ``/us/12345`` (``/p/12345``,
    ``/dp/B08XYZ`` class) is a leaf item — pure-numeric finals carry no
    section-counter signal."""
    assert _exempt_leaf_item(
        "https://royaldesign.com/us/12345", ["us", "12345"])
    assert _exempt_leaf_item(
        "https://shop.com/p/12345", ["p", "12345"])


def test_nested_digit_arm_unchanged():
    """The depth>=3 digit arm behaves exactly as before (the calibration
    the flat-PDP widening must not disturb)."""
    assert _exempt_leaf_item(
        "https://shop.com/catalog/item/12345",
        ["catalog", "item", "12345"],
    )
    assert _exempt_leaf_item(
        "https://shop.com/x/y/alyshia-black-2",
        ["x", "y", "alyshia-black-2"],
    )
