"""[wave-68 690 RCA fixes] Three defects the job-690 RCA surfaced.

690 (golde.co force_full regeneration) recorded pc=0 honestly, but the RCA
proved the damage chain ran through THREE system seams, each fixed here:

1. **Prose-selector false proven-dead** (Fix A, ``src/field_verification``):
   product_analyzer writes PROSE selectors ("script#product__json (type=
   application/json) → variants[] entry whose id == URL ?variant= param →
   .price (INTEGER CENTS, divide by 100)"). ``_resolve_via_render`` cannot
   execute prose, but reported the result as ``empty`` — which the tester
   window reads as "source ran and produced nothing, a mapping bug", and
   ``route_after_testing._remap_proven_dead`` (every remediation field
   empty + render_provenance full) then DENIED the mapping remediation on
   false evidence — minutes after the same analysis file held live-verified
   prices. Prose is UNVERIFIABLE, not empty: verdict ``skipped`` (the
   wave-22 fail-closed semantics) so coverage is not stripped and
   proven-dead cannot arm on it. Executable selectors that genuinely yield
   nothing stay ``empty`` — the real mapping-bug signal must survive.

2. **Junk-yield promotion** (Fix B, ``_promote_scraper`` seam): 690's
   execution "SUCCESS" carried 30 title-only rows — every row
   bookkeeping-only (``has_substantive_field`` = 0, exactly what finalize
   recorded as pc=0) — yet the job-77 zero-yield promotion guard keyed on
   the RAW count (30 ≠ 0), so the known-broken draft CLOBBERED the site's
   good production scraper (prod scraper.py == draft-690 byte-identical;
   687's working draft survived only in the jobs/ archive). Promotion now
   judges the run by finalize's own ground truth: the SUBSTANTIVE count.

3. **Invisible no-final-answer window end** (Fix C, ``_invoke_code_writer``):
   the writer window ended after 17 LLM calls with NO closing assistant
   message (last transcript entry a tool result; the final turn spent its
   output budget on reasoning and returned empty — the react loop reads
   "no tool calls" as done). Every downstream signal said healthy: ok=1,
   no ``_error``, breakers correctly silent. The half-edited draft (1 of 3
   edits applied) went to the tester with nothing naming the shape. A
   window that ends without a closing assistant message now emits a loud
   ``[WINDOW-END]`` SessionLog row.
"""

from __future__ import annotations

import importlib
import inspect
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

fv = importlib.import_module("src.field_verification")  # noqa: E402
graph = importlib.import_module("webapp.agents.graph")  # noqa: E402

# The literal prose selector 690's product_analysis carried (golde.co).
PROSE_JSONLD_SELECTOR = (
    "script#product__json (type=application/json) → variants[] entry "
    "whose id == URL ?variant= param → .price (INTEGER CENTS, divide by 100)"
)
PROSE_CSS_SELECTOR = (
    "script#product__json → the variant block → .price (INTEGER CENTS, divide by 100)"
)

_EMPTY_HTML = "<html><body><div class='pdp'>x</div></body></html>"


# ─── Fix A: prose selectors are skipped (unverifiable), never empty ──────────


class TestProseSelectorVerdicts:
    def test_prose_jsonld_selector_is_skipped_not_empty(self):
        verdict, _ = fv._resolve_via_render(
            {"method": "structured_data", "selector": PROSE_JSONLD_SELECTOR},
            _EMPTY_HTML, [], (),
        )
        assert verdict == "skipped", (
            "a non-executable prose selector must read as UNVERIFIABLE, not "
            "as a mapping bug (690: false 'empty' + full provenance armed "
            "proven-dead denial on live-verified mappings)"
        )

    def test_prose_jsonld_with_fallback_still_skipped_when_fallback_dead(self):
        info = {
            "method": "structured_data",
            "selector": PROSE_JSONLD_SELECTOR,
            "css_fallback": ".price-does-not-exist-anywhere",
        }
        verdict, _ = fv._resolve_via_render(info, _EMPTY_HTML, [], ())
        assert verdict == "skipped"

    def test_prose_css_selector_is_skipped_not_empty(self):
        verdict, _ = fv._resolve_via_render(
            {"method": "css", "selector": PROSE_CSS_SELECTOR},
            _EMPTY_HTML, [], (),
        )
        assert verdict == "skipped"

    def test_executable_jsonld_path_genuinely_empty_stays_empty(self):
        # A REAL mapping bug signal must survive: typed Product block, real
        # dotted path, path resolves to nothing → empty (proven-dead must
        # keep working for actual dead mappings).
        blocks = [{"@type": "Product", "name": "Widget"}]
        verdict, _ = fv._resolve_via_render(
            {"method": "structured_data", "selector": "JSON-LD Product.offers.price"},
            _EMPTY_HTML, blocks, ("Product",),
        )
        assert verdict == "empty"

    def test_executable_css_selector_genuinely_empty_stays_empty(self):
        verdict, _ = fv._resolve_via_render(
            {"method": "css", "selector": ".price-does-not-exist-anywhere"},
            _EMPTY_HTML, [], (),
        )
        assert verdict == "empty"

    def test_verified_verdict_untouched(self):
        blocks = [{"@type": "Product", "offers": {"price": "12.00"}}]
        verdict, sample = fv._resolve_via_render(
            {"method": "structured_data", "selector": "JSON-LD Product.offers.price"},
            _EMPTY_HTML, blocks, ("Product",),
        )
        assert verdict == "verified"
        assert sample

    def test_real_css_hit_untouched(self):
        html = "<html><body><span class='price'>$12.00</span></body></html>"
        verdict, sample = fv._resolve_via_render(
            {"method": "css", "selector": "span.price"}, html, [], (),
        )
        assert verdict == "verified"
        assert "12" in sample


# ─── Fix B: promotion judges the SUBSTANTIVE yield, not the raw count ────────


def _write_output(tmp_path, rows) -> str:
    path = tmp_path / "output_690.json"
    path.write_text(json.dumps({"products": rows}))
    return str(path)


def _junk_row(n: int) -> dict:
    """690's shape: title/url/scraped_at only — zero substantive fields."""
    return {
        "title": f"Product {n}",
        "url": f"https://golde.co/products/p-{n}",
        "scraped_at": "2026-10-19T00:00:00",
        "status_code": 200,
    }


def _real_row(n: int) -> dict:
    row = _junk_row(n)
    row["price"] = f"{n}.00"
    row["currency"] = "USD"
    return row


class TestPromotionItemCount:
    def test_title_only_rows_count_zero(self, tmp_path):
        path = _write_output(tmp_path, [_junk_row(i) for i in range(3)])
        assert graph._promotion_item_count(path, 3) == 0, (
            "690: 30 title-only rows passed the raw-count guard and clobbered "
            "a good production scraper — bookkeeping-only rows are a ZERO yield"
        )

    def test_real_rows_count(self, tmp_path):
        path = _write_output(tmp_path, [_real_row(i) for i in range(2)])
        assert graph._promotion_item_count(path, 2) == 2

    def test_numeric_zero_price_counts_as_data(self, tmp_path):
        row = _junk_row(0)
        row["price"] = 0.0  # wave-49: typed numeric zero IS data
        path = _write_output(tmp_path, [row])
        assert graph._promotion_item_count(path, 1) == 1

    def test_written_fetch_failure_row_not_counted(self, tmp_path):
        # finalize's invariant: a WRITTEN status_code <= 0 is a fetch failure,
        # even when the row carries fields — never promotion evidence.
        row = _real_row(0)
        row["status_code"] = 0
        path = _write_output(tmp_path, [row])
        assert graph._promotion_item_count(path, 1) == 0

    def test_junk_yield_zeroes_the_promotion_count(self, tmp_path):
        path = _write_output(tmp_path, [_junk_row(i) for i in range(30)])
        assert graph._promotion_item_count(path, 30) == 0, (
            "the exact 690 shape: raw 30, substantive 0 — promotion must see 0 "
            "so the job-77 zero-yield guard holds the good scraper in place"
        )

    def test_real_yield_keeps_its_count(self, tmp_path):
        path = _write_output(tmp_path, [_real_row(i) for i in range(20)])
        assert graph._promotion_item_count(path, 20) == 20

    def test_unreadable_output_falls_back_to_raw(self, tmp_path):
        assert graph._promotion_item_count(None, 30) == 30
        assert graph._promotion_item_count(str(tmp_path / "gone.json"), 30) == 30

    def test_malformed_json_falls_back_to_raw(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not json")
        assert graph._promotion_item_count(str(path), 30) == 30

    def test_junk_yield_blocks_promotion_end_to_end(self, tmp_path, monkeypatch):
        """Full seam: promotion with a junk-yield SUCCESS must not write
        production scraper.py."""
        import src.artifacts as artifacts

        written = {}
        monkeypatch.setattr(
            artifacts, "write", lambda key, data: written.__setitem__(key, data)
        )
        monkeypatch.setattr(artifacts, "read", lambda key: b"# draft\n")
        monkeypatch.setattr(artifacts, "exists", lambda key: False)
        ws = tmp_path / "workspace" / "acme-com"
        ws.mkdir(parents=True)
        (ws / "scraper_draft.py").write_text("# broken draft\n")
        out = _write_output(tmp_path, [_junk_row(i) for i in range(30)])
        from django.test.utils import override_settings

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            count = graph._promotion_item_count(out, 30)
            graph._promote_scraper(
                "acme-com", 690, "SUCCESS", None, product_count=count
            )
        assert not any(k.endswith("/scraper.py") for k in written), (
            "a SUCCESS with zero substantive rows must not replace the "
            "production scraper (690 clobbered 687's working golde scraper)"
        )


# ─── Fix C: a window with no closing assistant message is NAMED ──────────────

langchain_core = pytest.importorskip("langchain_core")


class TestWindowEndTelemetry:
    def test_tool_result_last_is_unfinished(self):
        from langchain_core.messages import AIMessage, ToolMessage

        msgs = [
            AIMessage(content="", tool_calls=[{"name": "edit_file", "args": {}, "id": "1"}]),
            ToolMessage(content="ok", tool_call_id="1"),
        ]
        assert graph._writer_window_ended_without_final_answer(msgs) is True

    def test_empty_final_answer_is_unfinished(self):
        from langchain_core.messages import AIMessage

        assert graph._writer_window_ended_without_final_answer(
            [AIMessage(content="")]
        ) is True

    def test_text_final_answer_is_finished(self):
        from langchain_core.messages import AIMessage

        assert graph._writer_window_ended_without_final_answer(
            [AIMessage(content="draft complete")]
        ) is False

    def test_tool_calls_final_is_finished(self):
        from langchain_core.messages import AIMessage

        assert graph._writer_window_ended_without_final_answer(
            [AIMessage(content="", tool_calls=[{"name": "w", "args": {}, "id": "2"}])]
        ) is False

    def test_dict_tool_message_is_unfinished(self):
        assert graph._writer_window_ended_without_final_answer(
            [{"role": "tool", "content": "ok"}]
        ) is True

    def test_no_messages_is_not_flagged(self):
        assert graph._writer_window_ended_without_final_answer([]) is False
        assert graph._writer_window_ended_without_final_answer(None) is False

    def test_block_content_empty_is_unfinished(self):
        from langchain_core.messages import AIMessage

        assert graph._writer_window_ended_without_final_answer(
            [AIMessage(content=[{"type": "text", "text": ""}])]
        ) is True

    def test_invoke_writer_wires_the_check(self):
        source = inspect.getsource(graph._invoke_code_writer)
        assert "_writer_window_ended_without_final_answer" in source, (
            "the no-final-answer check must run inside _invoke_code_writer "
            "(the 690 shape is only visible where the window result lands)"
        )
        assert "_log_event_row" in source, (
            "the check must emit a SessionLog row — log lines alone were the "
            "reason this shape stayed invisible through 690's RCA"
        )
