"""[wave-72 e2e #5, local job 725] The F9 extraction quality gate must
respect declared-unavailable fields.

THE FAILURE (725, truesociety replay after the commit-7 prune fix): the
graph declared ``price/availability/currency`` unavailable, PASSED,
shipped execution; the draft scraped **450 good rows inside its 3000s
budget** (title/brand/sku/description populated — commit 7's prune kept
them ALL, ``pruned_empty_records: None``) — and the F9 quality gate then
FAILED the job: the bs-lane caller passed ``target_fields=union_
output_fields(state)`` which is ``[]`` for a job that requested nothing,
so the gate fell back to ``_item_has_core_field`` — the wave-50 core
predicate that REQUIRES a price-ish value — and on a site that declares
price unavailable, 0/450 rows can ever be "good". Second instance of the
same wave-72 collision as the commit-7 prune: post-run judges must
subtract declared-unavailable fields from their judging sets.

Contract after this fix:
- gate callers pass ``_prune_check_fields(state)`` (union → content-type
  core fallback → declared-unavailable subtracted) — the SAME judgable
  set the prune uses;
- ``target_fields=[]`` at the gate = every judgable field declared →
  the gate SKIPS (unjudgeable is not collapse);
- ``None`` keeps the F9 fallback predicate (junk-bar semantics
  unchanged).
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402


def _row725(style: str = "onyx") -> dict:
    """The REAL 725 output shape (output_2026-11-11_143941_976979_69545,
    row 0 verbatim shape): title/brand/sku/description populated, the
    declared-unavailable fields empty."""
    return {
        "id": 1,
        "title": f"A-Line Bridal Gown Featuring a Basque Waist ({style})",
        "price": "",
        "availability": "",
        "original_price": "",
        "currency": "",
        "brand": "All Who Wander",
        "sku": "ONYX-LGD",
        "description": "Texture and dramatic volume define the gown.",
        "images": ["https://truesociety.com/img/gown.jpg"],
        "url": f"https://truesociety.com/wedding-dresses/all-who-wander/{style}/",
        "src_url": "https://truesociety.com/wedding-dresses/",
        "scraped_at": "2026-11-11T14:59:00+00:00",
        "status_code": 200,
        "remarks": "",
    }


def _write_output(tmp_path, rows) -> str:
    p = tmp_path / "output_725.json"
    p.write_text(json.dumps({
        "products": rows,
        "metadata": {"failed_products": 0},
    }))
    return str(p)


class TestGateDeclaredAware:
    """Gate-level contract."""

    def test_explicit_empty_target_fields_skips(self, tmp_path):
        """[] = every judgable field is declared unavailable — the gate
        must SKIP, never fall back to the price-requiring predicate."""
        from agents.nodes.run_execution import _extraction_quality_gate

        p = _write_output(tmp_path, [_row725() for _ in range(6)])
        assert _extraction_quality_gate(
            p, "search_term", 6, target_fields=[],
        ) == ""

    def test_subtracted_set_passes_725_rows(self, tmp_path):
        """The caller's NEW value — registry core minus declared = ['title',
        'url', 'src_url'] — must pass 450 good rows on a price-less site."""
        from agents.nodes.run_execution import _extraction_quality_gate

        p = _write_output(tmp_path, [_row725(f"s{i}") for i in range(6)])
        assert _extraction_quality_gate(
            p, "search_term", 6,
            target_fields=["title", "url", "src_url"],
        ) == ""

    def test_none_fallback_still_fires_on_coreless_rows(self, tmp_path):
        """None keeps the F9 fallback predicate — the prod-330/335/337
        collapse classes must still fail."""
        from agents.nodes.run_execution import _extraction_quality_gate

        junk = [{"brand": "b", "price": "", "availability": ""}] * 6
        p = _write_output(tmp_path, junk)
        msg = _extraction_quality_gate(p, "search_term", 6, target_fields=None)
        assert msg, "collapsed extraction with None target_fields must fire"

    def test_none_fallback_passes_price_rows(self, tmp_path):
        """Healthy rows still pass under None (fallback predicate reads
        price/availability)."""
        from agents.nodes.run_execution import _extraction_quality_gate

        rows = [{"title": f"t{i}", "price": "$5", "availability": "in_stock"}
                for i in range(6)]
        p = _write_output(tmp_path, rows)
        assert _extraction_quality_gate(
            p, "search_term", 6, target_fields=None,
        ) == ""


class TestCallerWiring:
    """The three state-bearing call sites must pass the judgable set
    (union → core fallback → declared subtracted), not the raw union."""

    def test_all_gate_callers_use_prune_check_fields(self):
        import importlib
        import inspect

        # NOTE: `from agents.nodes import run_execution` yields the rebound
        # node FUNCTION (package attr shadowing) — import the module itself.
        re_mod = importlib.import_module("agents.nodes.run_execution")

        src = inspect.getsource(re_mod)
        # :1849 + :1860 (_run_in_process callers) + :2785 (bs-lane gate)
        n = src.count("target_fields=_prune_check_fields(state)")
        assert n >= 3, (
            f"only {n} gate callers pass _prune_check_fields — the raw "
            "union_output_fields leaves the F9 gate judging rows by the "
            "declared-unavailable fields (725: 0/450 good on a price-less "
            "site)"
        )
        # the raw-union form must NOT survive at the gate call sites
        assert "target_fields=union_output_fields(state),\n        )" not in src

    def test_prune_check_fields_returns_core_minus_declared_for_725(self):
        """725 shape: job requested nothing → registry core
        (title/price/availability/currency/url/src_url) minus the declared
        three → title + the identity columns url/src_url."""
        from agents.nodes.run_execution import _prune_check_fields

        state = {
            "page_type": "product",
            "target_fields": [],
            "resolved_fields": [],
            "content_type_config": {},
            "fields_unavailable": ["price", "availability", "currency"],
        }
        assert _prune_check_fields(state) == ["title", "url", "src_url"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
