"""[wave-72 e2e #4, local job 724] The execution row-prune must respect
declared-unavailable fields.

THE FAILURE (724, truesociety — the 1669 flagship replay): the graph
declared ``price/availability/currency`` unavailable, PASSED, shipped
execution; the draft scraped 473 products in its 3000s budget (graceful
budget stop, output flushed — wave-63 worked) and ``prune_empty_records``
then removed **every row**: the job requested nothing (union empty), so
the prune fell back to the wave-50 hardcoded soup — which has no
``title`` — and its remaining members are exactly the fields the site
declared unavailable ("" on every row BY CONTRACT). Wave-72's own
outcome ("continue to extract the rest") is sabotaged by a prune that
judges rows by fields the site does not publish.

Empirical proof (django shell, 2026-11-11): the same prune removed 10/10
of the TESTER-CERTIFIED rows from output_2026-11-11_101016 (title-
populated, price-empty-by-design).

Contract after this fix:
- the prune's judgable set = union fields; when the job requested nothing,
  the content-type core (``core_judged_set`` — the router's own accessor)
  replaces the content-type-blind soup;
- declared-unavailable fields NEVER judge rows (subtract them);
- an EXPLICIT empty check-set (every judgable field declared) SKIPS the
  prune — unjudgeable is not noise;
- the F15 default predicate (``target_fields=None`` → soup, title-only
  rows are junk) is UNCHANGED — prod-337's brand-row lesson stands.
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


NA_FIELDS = ["price", "availability", "currency"]


def _good_row(style: str = "ml2010") -> dict:
    """The REAL tester-certified row shape (output_2026-11-11_101016,
    truesociety): title populated, the declared-unavailable fields empty."""
    return {
        "id": 1,
        "title": "Romantic Lace and Tulle Fit-and-Flare Wedding Gown "
        f"({style})",
        "style_id": style,
        "designer": "Martina Liana",
        "description": "Romantic sophistication defines this gown.",
        "image_main": "https://truesociety.com/img/gown.jpg",
        "price": "",
        "original_price": "",
        "currency": "",
        "availability": "",
        "url": f"https://truesociety.com/wedding-dresses/martina-liana/{style}/",
        "scraped_at": "2026-11-11T10:40:00+00:00",
        "status_code": 200,
        "remarks": "",
    }


def _state_724() -> dict:
    """Job 724's real router/execution state shape: nothing requested
    (job.target_fields=[] → union empty), product registry core, the
    wave-72 declaration stamped."""
    return {
        "page_type": "product",
        "target_fields": [],
        "resolved_fields": [],
        "content_type_config": {},
        "fields_unavailable": list(NA_FIELDS),
    }


def _write_output(tmp_path, rows: list[dict]) -> str:
    p = tmp_path / "output_724.json"
    p.write_text(json.dumps({"products": rows, "metadata": {}}))
    return str(p)


class TestPruneCheckFields:
    """The caller-side judgable-set helper."""

    def test_724_shape_falls_back_to_registry_core_minus_declared(self):
        from agents.nodes.run_execution import _prune_check_fields

        fields = _prune_check_fields(_state_724())
        assert "title" in fields, (
            "a job that requested nothing must be judged by its content-type "
            "core — title is the only survivable substantive field when the "
            "site declares price/availability/currency unavailable"
        )
        for f in NA_FIELDS:
            assert f not in fields, (
                f"declared-unavailable field {f!r} judged rows — it is "
                "legitimately empty on every row BY CONTRACT"
            )

    def test_declared_fields_subtracted_from_requested_union(self):
        from agents.nodes.run_execution import _prune_check_fields

        state = {
            "page_type": "product",
            "target_fields": ["title", "price", "availability"],
            "content_type_config": {},
            "fields_unavailable": ["price"],
        }
        fields = _prune_check_fields(state)
        assert fields == ["title", "availability"]

    def test_no_declaration_is_identity(self):
        from agents.nodes.run_execution import _prune_check_fields

        state = {
            "page_type": "product",
            "target_fields": ["title", "price"],
            "content_type_config": {},
        }
        assert _prune_check_fields(state) == ["title", "price"]

    def test_custom_targets_survive_subtraction(self):
        from agents.nodes.run_execution import _prune_check_fields

        state = {
            "page_type": "product",
            "target_fields": ["title", "silhouette"],
            "field_mapping": {"Silhouette": {"target": "CUSTOM"}},
            "content_type_config": {},
            "fields_unavailable": ["price"],
        }
        assert "silhouette" in _prune_check_fields(state)


class TestPruneExplicitEmptySkips:
    """prune_empty_records(file, []) = every judgable field declared —
    SKIP (unjudgeable is not noise). None keeps the F15 default."""

    def test_explicit_empty_list_returns_zero(self, tmp_path):
        from agents.nodes.run_execution import prune_empty_records

        p = _write_output(tmp_path, [_good_row(), _good_row("winona")])
        assert prune_empty_records(p, []) == 0
        d = json.load(open(p))
        assert len(d["products"]) == 2
        assert "pruned_empty_records" not in d.get("metadata", {})

    def test_f15_default_predicate_unchanged(self, tmp_path):
        """The prod-337 pin: title-only rows are junk on the DEFAULT
        (None) predicate — the soup vocabulary is not touched."""
        from agents.nodes.run_execution import prune_empty_records

        p = _write_output(tmp_path, [{"title": "t"}])
        assert prune_empty_records(p, None) == 1
        d = json.load(open(p))
        assert d["products"] == []


class Test724EndToEnd:
    """The empirical regression: tester-certified rows must survive the
    execution prune under job 724's state."""

    def test_real_tester_rows_survive_724_prune(self, tmp_path):
        from agents.nodes.run_execution import (
            _prune_check_fields,
            prune_empty_records,
        )

        rows = [_good_row(), _good_row("winona"), _good_row("sy8407")]
        p = _write_output(tmp_path, rows)
        fields = _prune_check_fields(_state_724())
        removed = prune_empty_records(p, fields)
        assert removed == 0, (
            "473 tester-quality rows died here in the real 724 run"
        )
        d = json.load(open(p))
        assert len(d["products"]) == 3

    def test_slug_junk_still_prunes_under_724(self, tmp_path):
        """A row with NO title and no judgable core value is still noise —
        F15 holds under the new contract."""
        from agents.nodes.run_execution import (
            _prune_check_fields,
            prune_empty_records,
        )

        rows = [_good_row(), {"designer": "Only Brand", "price": ""}]
        p = _write_output(tmp_path, rows)
        removed = prune_empty_records(p, _prune_check_fields(_state_724()))
        assert removed == 1
        d = json.load(open(p))
        assert [r["style_id"] for r in d["products"]] == ["ml2010"]

    def test_prune_check_fields_never_empty_for_undeclared_core(self, tmp_path):
        """A product job with NO declarations and NO requests still has a
        judgable core (title et al.) — the soup must not be needed."""
        from agents.nodes.run_execution import _prune_check_fields

        state = {"page_type": "product", "target_fields": []}
        fields = _prune_check_fields(state)
        assert fields, "registry core vanished — fallback would blind the prune"
        assert "title" in fields


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
