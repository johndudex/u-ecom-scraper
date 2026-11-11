"""[wave-72] Field-unavailable evidence must SURVIVE normalize_fields.

The wave-71 D1 exemption was inert in the live graph (ledger Row 75, F1):
``_merge_fields`` dropped anchor-free analyzer entries (the documented-
unavailable shape is anchor-free BY CONTRACT), and even after retention the
verification pass stamped ``tested="skipped"`` on them — a verdict the
evidence contract rejects (F1/P0-1). Prod 1669 (truesociety): the analyzer
PROVED no-price via 3-sample notes, the router still chased the null column
to exhausted-cleanup, 0 rows.

Contract after wave-72 commit 1 (always-on; SCRAPER_FIELD_UNAVAIL_EXEMPT
removed):
- anchor-free analyzer entries carrying probe notes SURVIVE merge (state +
  on-disk artifact) on every normalize path;
- the verification pass stamps NOTHING on anchor-free entries (no
  ``tested``/``render_provenance`` — "full" provenance on an unmapped field
  is a lie);
- ``tested=="skipped"`` on an anchor-free entry is NO verdict (heals
  artifacts poisoned by older code); "verified"/"empty" still disqualify;
- the notes probe floor is DETERMINISTIC and matches the analyzer's real
  vocabulary — style codes, not URLs (P0-2): probe-quantifier anchor + >=3
  distinct identifier tokens; ``not_available_fields[field].evidence`` is a
  second accepted evidence source;
- the writer relay marks documented-unavailable entries so the writer never
  chases them (marker takes precedence over the wave-13 guess branch).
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

import importlib  # noqa: E402

# agents.nodes' __init__ re-exports the `normalize_fields` FUNCTION, so
# `import agents.nodes.normalize_fields` binds the function, not the module.
nf = importlib.import_module("agents.nodes.normalize_fields")
rat = importlib.import_module("agents.nodes.route_after_testing")
sub = importlib.import_module("agents.subagents")

# Real-shape analyzer notes (prod 1669 truesociety): codes, not URLs.
TRUESOCIETY_NOTES = (
    "Checked 6 distinct PDPs: sy8407, ml2010, winona, le1503, sy8434, landon"
)

# [wave-72 e2e] Local job 721's REAL analyzer notes — the second real-world
# vocabulary (noun-phrase rule "Evidence (>=3 samples ...)", third code glued
# into prose, analyzer-native tested=true boolean). Captured verbatim from
# workspace/truesociety-com/product_analysis.json on 2026-11-11.
REAL_721_NOTES = (
    "NOT AVAILABLE - do not attempt extraction. Evidence (>=3 samples per "
    "NOT-available rule): ml2010, winona, sy8407 PDPs plus the 906-card "
    "/wedding-dresses/ listing - zero price elements, zero currency+digit "
    "matches in body text on all four. Site config sets price_ranges: \"0\"; "
    "the PDP ships a COMMENTED-OUT 'Desktop: Display price range' block "
    "containing the literal placeholder 'price range --'. This is a "
    "price-on-request bridal retailer: gowns are quoted at appointment. "
    "Emit empty string (never 0, never a guessed range)."
)


def _documented_entry(notes: str = TRUESOCIETY_NOTES) -> dict:
    """The contract shape: anchor-free, probed samples in notes, no verdict."""
    return {
        "method": "not_available",
        "selector": None,
        "attribute": None,
        "notes": notes,
    }


def _write_analysis(root, slug, fields: dict, extra: dict | None = None):
    ws = os.path.join(root, "workspace", slug)
    os.makedirs(ws, exist_ok=True)
    analysis = {"site_slug": slug, "fields": fields}
    if extra:
        analysis.update(extra)
    with open(os.path.join(ws, "product_analysis.json"), "w") as fh:
        json.dump(analysis, fh)


def _state(slug: str) -> dict:
    return {
        "site_slug": slug,
        "page_type": "product",
        "content_type_config": {},
        "target_fields": [],
        "url": f"https://{slug.replace('-', '.')}/",
    }


@pytest.fixture()
def nf_env(tmp_path, monkeypatch):
    monkeypatch.setattr(nf, "_get_project_root", lambda: str(tmp_path))
    # Stub ONLY the /render transport: the full chain must exercise the REAL
    # verify loop (P0-1 — it is the stamping site under test). Without this,
    # every normalize_fields call POSTs browser_service /render
    # (httpx timeout=180s) for a fake domain and the suite hangs.
    fv = importlib.import_module("src.field_verification")
    monkeypatch.setattr(
        fv,
        "_fetch_render",
        lambda url, start_method: ("<html><body>stub</body></html>", "test-stub", False),
    )
    return nf, tmp_path


class TestFullChain:
    """The F1/P0-1 RED: disk -> normalize_fields -> reload -> exempt."""

    def test_evidence_survives_normalize_and_exempts(self, nf_env, monkeypatch):
        nf, root = nf_env
        _write_analysis(root, "bridge", {"price": _documented_entry()})

        out = nf.normalize_fields(_state("bridge"))

        # state keys carry the retained entry
        assert "price" in out["content_analysis"]["fields"]
        # the on-disk artifact retains it too (resume path)
        reloaded = json.load(
            open(os.path.join(root, "workspace", "bridge", "product_analysis.json"))
        )
        assert "price" in reloaded["fields"]
        # the exemption helper fires on the RELOADED shape
        assert rat._field_documented_unavailable(
            {"content_analysis": reloaded, "page_type": "product"}, "price"
        )

    def test_verify_pass_leaves_anchor_free_unstamped(self, nf_env):
        """[P0-1a] field_verification must stamp NOTHING on anchor-free
        entries — ``tested="skipped"``/``render_provenance="full"`` on an
        unmapped field is a lie the evidence contract rejects."""
        nf, root = nf_env
        _write_analysis(root, "verif", {"price": _documented_entry()})
        out = nf.normalize_fields(_state("verif"))
        info = out["content_analysis"]["fields"]["price"]
        assert not isinstance(info.get("tested"), str), (
            "verification pass stamped a render verdict on an anchor-free "
            "documented-unavailable entry"
        )

    def test_poisoned_skipped_entry_heals(self, nf_env):
        """[P0-1b] Artifacts poisoned by older code (tested="skipped" on an
        anchor-free entry — the real truesociety artifact shape) must heal:
        'skipped' on an anchor-free entry is NO verdict."""
        entry = _documented_entry()
        entry["tested"] = "skipped"
        entry["render_provenance"] = "full"
        assert rat._field_documented_unavailable(
            {"content_analysis": {"fields": {"price": entry}},
             "page_type": "product"},
            "price",
        )

    def test_live_verdicts_still_disqualify(self, nf_env):
        """'verified'/'empty' are real render outcomes and outrank prose."""
        for verdict in ("verified", "empty"):
            entry = _documented_entry()
            entry["tested"] = verdict
            assert not rat._field_documented_unavailable(
                {"content_analysis": {"fields": {"price": entry}},
                 "page_type": "product"},
                "price",
            ), verdict


class TestProbeFloor:
    """[P0-2] Deterministic notes floor matching the analyzer's REAL
    vocabulary: probe-quantifier anchor + >=3 distinct identifier tokens."""

    def test_real_codes_notes_pass(self):
        from agents.nodes.route_after_testing import _proven_probe_notes

        assert _proven_probe_notes(TRUESOCIETY_NOTES)

    def test_contract_example_passes(self):
        # .opencode/agents/product-analyzer.md:120-137 vocabulary
        from agents.nodes.route_after_testing import _proven_probe_notes

        assert _proven_probe_notes(
            "checked codes 62311, 60142, 58890 — absent in all 3"
        )

    def test_bare_prose_fails(self):
        from agents.nodes.route_after_testing import _proven_probe_notes

        assert not _proven_probe_notes("no price found on the page")
        assert not _proven_probe_notes("price seems unavailable")

    def test_fewer_than_three_identifiers_fail(self):
        from agents.nodes.route_after_testing import _proven_probe_notes

        assert not _proven_probe_notes("Checked 3 PDPs: sy8407, ml2010")
        assert not _proven_probe_notes("probed every page, price absent")

    def test_quantifier_anchor_required(self):
        from agents.nodes.route_after_testing import _proven_probe_notes

        # 3+ identifiers but NO probe quantifier = a list, not a probe
        assert not _proven_probe_notes("sy8407, ml2010, winona, le1503")

    def test_real_721_local_notes_pass(self):
        """[wave-72 e2e RED] The SECOND real-world vocabulary — local job
        721's analyzer wrote the contract rule as a NOUN phrase ("Evidence
        (>=3 samples per NOT-available rule):", not the verb "sampled") and
        glued the third code into prose past the bare-segment cap. The
        floor was validated on prod-1669's wording only; the real local
        artifact failed it. Both real shapes must pass."""
        from agents.nodes.route_after_testing import _proven_probe_notes

        assert _proven_probe_notes(REAL_721_NOTES)

    def test_lazy_prose_with_digits_but_no_codes_still_fails(self):
        """[wave-72 e2e] The digit-token arm must not let years/counts stand
        in for sample evidence."""
        from agents.nodes.route_after_testing import _proven_probe_notes

        assert not _proven_probe_notes(
            "Site redesigned in 2024. Checked 5 pages, no price element "
            "anywhere. Catalog publishes no prices."
        )

    def test_analyzer_probe_boolean_true_is_no_verdict(self):
        """[wave-72 e2e RED] The contract's own output example writes
        "tested": true on probe-verified entries (.opencode/agents/
        product-analyzer.md:261,:276) and "tested": false = unproven
        (:136-137). On an ANCHOR-FREE not-available entry the boolean is
        the analyzer's verified-by-probe marker, NOT a render verdict —
        the notes floor decides. (The render writes string verdicts and
        no longer stamps anchor-free entries since wave-72 P0-1a.)"""
        from agents.nodes.route_after_testing import _field_documented_unavailable

        entry = _documented_entry(notes=REAL_721_NOTES)
        entry["tested"] = True
        entry["method"] = "none"
        entry["selector"] = None
        state = {
            "content_analysis": {"fields": {"price": entry}},
            "page_type": "product",
        }
        assert _field_documented_unavailable(state, "price") is True

    def test_not_available_fields_evidence_accepted(self):
        """Second evidence source seen in real artifacts (not in the .md
        contract): analysis['not_available_fields'][field]['evidence']."""
        entry = _documented_entry(notes="Catalog publishes no prices.")
        state = {
            "content_analysis": {
                "fields": {"price": entry},
                "not_available_fields": {
                    "price": {"evidence": TRUESOCIETY_NOTES},
                },
            },
            "page_type": "product",
        }
        assert rat._field_documented_unavailable(state, "price")


class TestSiblingCoherentEvidence:
    """[wave-72 e2e #2, local 722] One probe set, per-field notes ellipsis.

    The REAL 722 analyzer verified five not-available fields on the SAME 4
    named PDPs but wrote the sample identities into only SOME entries'
    notes — currency/original_price notes carry the quantified claim
    ("Verified on 4 products: no currency symbol ...") without repeating
    the codes. The per-field floor (correctly) rejects them: idents=0.
    The analysis-level evidence is honest — a SIBLING entry names >=3
    codes — so the field inherits it. A lazy analysis has no code-bearing
    sibling, so the lazy-prose pin still holds.
    """

    # Verbatim from the real 722 artifact (FM scrapers/truesociety-com/
    # analysis/product_analysis.json).
    REAL_722_PRICE_NOTES = (
        "NOT AVAILABLE — verified on 4 distinct products: ML2010 "
        "(martina-liana/ml2010), Winona (all-who-wander/winona), SY8407 "
        "(stella-york/sy8407), LE1503 (martina-liana-luxe/le1503). On all "
        "4: zero '$' matches in visible text, zero 'price'/'MSRP'/"
        "'starting at' strings, zero elements matching [class*='price']"
    )
    REAL_722_CURRENCY_NOTES = (
        "NOT AVAILABLE — no price means no currency. Verified on 4 "
        "products: no currency symbol or ISO code anywhere in the product "
        "content. Emit empty string."
    )
    LAZY_SIBLING_NOTES = (
        "NOT AVAILABLE — checked everywhere, nothing. Catalog publishes no "
        "prices."
    )

    def _analysis(self, currency_notes: str, sibling_notes: str,
                   sibling_selector: str | None = None) -> dict:
        return {
            "fields": {
                "price": {
                    "method": "none" if not sibling_selector else "css",
                    "selector": sibling_selector,
                    "tested": True,
                    "available": False,
                    "notes": sibling_notes,
                },
                "currency": {
                    "method": "none",
                    "selector": None,
                    "tested": True,
                    "available": False,
                    "notes": currency_notes,
                },
            },
        }

    def _documented(self, analysis: dict, field: str = "currency") -> bool:
        return rat._field_documented_unavailable(
            {"content_analysis": analysis, "page_type": "product"}, field
        )

    def test_real_722_currency_inherits_sibling_evidence(self):
        analysis = self._analysis(
            self.REAL_722_CURRENCY_NOTES, self.REAL_722_PRICE_NOTES
        )
        assert self._documented(analysis) is True

    def test_weak_notes_without_code_bearing_sibling_fail(self):
        """The sibling requirement is what keeps lazy prose out: no
        code-bearing sibling → the quantified-but-anonymous claim stays
        unproven."""
        analysis = self._analysis(
            self.REAL_722_CURRENCY_NOTES, self.LAZY_SIBLING_NOTES
        )
        assert self._documented(analysis) is False

    def test_solo_weak_entry_still_fails(self):
        analysis = {
            "fields": {
                "currency": {
                    "method": "none",
                    "selector": None,
                    "tested": True,
                    "available": False,
                    "notes": self.REAL_722_CURRENCY_NOTES,
                },
            },
        }
        assert self._documented(analysis) is False

    def test_anchored_sibling_does_not_lend_evidence(self):
        """A MAPPED sibling's named items are extraction targets, not probe
        samples — its codes must not vouch for another field."""
        analysis = self._analysis(
            self.REAL_722_CURRENCY_NOTES, self.REAL_722_PRICE_NOTES,
            sibling_selector=".price",
        )
        assert self._documented(analysis) is False

    def test_unquantified_own_notes_do_not_inherit(self):
        """The field's OWN notes must carry the quantified probe claim — a
        bare 'none found' beside a strong sibling is not evidence."""
        analysis = self._analysis(
            "NOT AVAILABLE — none found.", self.REAL_722_PRICE_NOTES
        )
        assert self._documented(analysis) is False

    def test_real_722_original_price_also_inherits(self):
        original_price_notes = (
            "NOT AVAILABLE — no current price exists, therefore no "
            "compare-at price. Verified on 4 products: no "
            ".compare-at-price, .was-price, <del>, <s> or strikethrough "
            "price. Emit empty string."
        )
        analysis = {
            "fields": {
                "price": {
                    "method": "none",
                    "selector": None,
                    "tested": True,
                    "available": False,
                    "notes": self.REAL_722_PRICE_NOTES,
                },
                "original_price": {
                    "method": "none",
                    "selector": None,
                    "tested": True,
                    "available": False,
                    "notes": original_price_notes,
                },
            },
        }
        assert rat._field_documented_unavailable(
            {"content_analysis": analysis, "page_type": "product"},
            "original_price",
        ) is True


class TestAlwaysOn:
    """The env switch is GONE: unset must fire, "0" must not disable."""

    def test_unset_fires(self, monkeypatch):
        monkeypatch.delenv("SCRAPER_FIELD_UNAVAIL_EXEMPT", raising=False)
        state = {
            "content_analysis": {"fields": {"price": _documented_entry()}},
            "page_type": "product",
        }
        assert rat._field_documented_unavailable(state, "price")

    def test_zero_does_not_disable(self, monkeypatch):
        monkeypatch.setenv("SCRAPER_FIELD_UNAVAIL_EXEMPT", "0")
        state = {
            "content_analysis": {"fields": {"price": _documented_entry()}},
            "page_type": "product",
        }
        assert rat._field_documented_unavailable(state, "price")

    def test_helper_is_gone(self):
        assert not hasattr(rat, "_field_unavail_exempt_enabled"), (
            "the wave-71 kill switch must be deleted — always-on by mandate"
        )


class TestDisqualifiersHold:
    """Anchor / resolved_value / unproven marker — unchanged, fail-closed."""

    def _state_for(self, entry):
        return {
            "content_analysis": {"fields": {"price": entry}},
            "page_type": "product",
        }

    def test_anchored_entry_disqualified(self):
        entry = _documented_entry()
        entry["selector"] = ".price"
        assert not rat._field_documented_unavailable(
            self._state_for(entry), "price"
        )

    def test_resolved_value_disqualified(self):
        entry = _documented_entry()
        entry["resolved_value"] = "$49.99"
        assert not rat._field_documented_unavailable(
            self._state_for(entry), "price"
        )

    def test_boolean_false_unproven_marker_never_fires(self):
        entry = _documented_entry()
        entry["tested"] = False
        assert not rat._field_documented_unavailable(
            self._state_for(entry), "price"
        )

    def test_notes_below_floor_disqualified(self):
        """A lazy analyzer note must not exempt (always-on makes the floor
        load-bearing — no kill switch left)."""
        entry = _documented_entry(notes="no price on this site")
        assert not rat._field_documented_unavailable(
            self._state_for(entry), "price"
        )


class TestWriterRelay:
    """The writer must be TOLD the field is unattemptable (F1 secondary):
    the relay marker takes precedence over the wave-13 guess branch."""

    def test_relay_renders_documented_unavailable_marker(self):
        import inspect

        import agents.subagents as sub

        src = inspect.getsource(sub)
        assert "DOCUMENTED UNAVAILABLE" in src, (
            "the code-writer field-map relay never marks documented-"
            "unavailable entries — the writer keeps chasing unattemptable "
            "fields (1669's 4th window)"
        )
        # marker precedes the honesty/guess BRANCH in the render flow (the
        # function DOCSTRING also carries the honesty string — search AFTER
        # the marker so we compare code order, not prose order)
        i = src.index("DOCUMENTED UNAVAILABLE")
        j = src.find("UNVERIFIED — analyzer guess", i)
        assert j != -1, "honesty branch vanished from the relay"
        assert i < j


class TestMergeRetention:
    """Unit: _merge_fields retains anchor-free notes-bearing entries."""

    def test_anchor_free_notes_entry_retained(self):
        from agents.nodes.normalize_fields import _merge_fields

        existing = {"price": _documented_entry()}
        merged = _merge_fields(existing, {}, {"url": {"method": "direct"}})
        assert "price" in merged

    def test_analyzer_entries_win_over_resolver(self):
        """Existing (analyzer) entries outrank mapped (resolver) ones — a
        resolver mapping must NOT override documented-unavailable evidence
        (that would resurrect the chase 1669 died of)."""
        from agents.nodes.normalize_fields import _merge_fields

        existing = {"price": _documented_entry()}
        mapped = {"price": {"method": "api", "api_path": "/p/1", "notes": "x"}}
        merged = _merge_fields(existing, mapped, {})
        assert merged["price"].get("method") == "not_available"
        # the resolver still fills gaps for names the analyzer never mapped
        merged2 = _merge_fields({}, mapped, {})
        assert merged2["price"].get("api_path") == "/p/1"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
