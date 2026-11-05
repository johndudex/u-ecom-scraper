"""[2026-11-05 F1 persist-arm] raw rendered JSON-LD survives the run.

The workbook's 22 product-analysis rows (18 "Need approval" + 4 named budget
rows): product_analyzer burned its call budget while ``_fetch_rendered_jsonld``
had ALREADY fetched the rendered page and parsed the JSON-LD blocks — then
threw the raw parse away (``_project_jsonld`` + :1500/:4000/:6000 truncation)
before prompt injection. This arm persists the RAW parsed blocks to
``workspace/{slug}/rendered_jsonld.txt`` so the deterministic fallback (next
window) — and any human debugging the row — has the evidence.

Contract (plan v3 F1, critique rounds 1-3):
- provenance first line (source URL) the future fallback verifies;
- RAW parsed blocks (json.dumps each), NOT the projected/truncated text;
- written ONLY when ≥1 parseable block exists (an empty fetch never clobbers
  a good file from a previous attempt);
- size-capped (256KB + provenance slack);
- render failure / unparseable blocks never crash the builder;
- persist is opt-in (legacy two-arg call shape unchanged).
"""
from __future__ import annotations

import json
import os
import sys
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

_LONG_DESC = "VERY_LONG_DESC_" + "x" * 3000
HTML = (
    "<html><head>"
    '<script type="application/ld+json">'
    + json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "Test Desk Chair",
            "offers": {"price": "129.99", "priceCurrency": "USD"},
            "description": _LONG_DESC,
        }
    )
    + "</script>"
    '<script type="application/ld+json">'
    + json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [],
        }
    )
    + "</script>"
    "</head><body><h1>Test Desk Chair</h1></body></html>"
)


class _Resp:
    def __init__(self, html, ok=True):
        self._html = html
        self._ok = ok

    def raise_for_status(self):
        pass

    def json(self):
        return {"success": self._ok, "html": self._html}


def _fake_render(html: str, ok: bool = True):
    """Patch httpx.post so _fetch_rendered_jsonld sees a rendered page."""
    return mock.patch("httpx.post", return_value=_Resp(html, ok))


class TestPersistRenderedJsonld:
    def test_raw_blocks_persist_with_provenance(self, tmp_path):
        import importlib

        m = importlib.import_module("agents.subagents")
        path = tmp_path / "rendered_jsonld.txt"
        with _fake_render(HTML):
            out = m._fetch_rendered_jsonld(
                "https://x.example/p/desk-chair", persist_path=str(path)
            )
        assert out  # the prompt section still returns, unchanged
        assert path.exists()
        text = path.read_text()
        # provenance first line
        first_line = text.splitlines()[0]
        assert first_line.startswith("# source:")
        assert "https://x.example/p/desk-chair" in first_line
        # RAW blocks survive: the 3000-char description must not be truncated
        # the way the projected prompt text is (:1500 per block)
        assert _LONG_DESC in text
        # every block after the provenance line parses as JSON, in order
        blocks = text.split("\n---\n")[1:]
        assert len(blocks) == 2
        first = json.loads(blocks[0])
        assert first["@type"] == "Product"
        assert first["offers"]["price"] == "129.99"
        assert json.loads(blocks[1])["@type"] == "BreadcrumbList"

    def test_no_parseable_blocks_writes_nothing(self, tmp_path):
        import importlib

        m = importlib.import_module("agents.subagents")
        path = tmp_path / "rendered_jsonld.txt"
        path.write_text("PREVIOUS_GOOD_DATA")
        bad = (
            '<html><head><script type="application/ld+json">{broken'
            "</script></head></html>"
        )
        with _fake_render(bad):
            m._fetch_rendered_jsonld(
                "https://x.example/p/1", persist_path=str(path)
            )
        # an empty/unparseable fetch never clobbers a previous good file
        assert path.read_text() == "PREVIOUS_GOOD_DATA"

    def test_render_failure_writes_nothing_and_does_not_crash(self, tmp_path):
        import importlib

        m = importlib.import_module("agents.subagents")
        path = tmp_path / "rendered_jsonld.txt"
        import httpx

        with mock.patch("httpx.post", side_effect=httpx.ConnectError("boom")):
            out = m._fetch_rendered_jsonld(
                "https://x.example/p/1", persist_path=str(path)
            )
        assert out == ""
        assert not path.exists()

    def test_success_false_writes_nothing(self, tmp_path):
        import importlib

        m = importlib.import_module("agents.subagents")
        path = tmp_path / "rendered_jsonld.txt"
        with _fake_render("<html></html>", ok=False):
            m._fetch_rendered_jsonld(
                "https://x.example/p/1", persist_path=str(path)
            )
        assert not path.exists()

    def test_persist_is_size_capped(self, tmp_path):
        import importlib

        m = importlib.import_module("agents.subagents")
        path = tmp_path / "rendered_jsonld.txt"
        blob = "y" * (400 * 1024)
        big = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({"@type": "Product", "blob": blob})
            + "</script></head></html>"
        )
        with _fake_render(big):
            m._fetch_rendered_jsonld(
                "https://x.example/p/1", persist_path=str(path)
            )
        assert path.stat().st_size <= 256 * 1024 + 4096  # cap + provenance slack

    def test_builder_passes_the_workspace_path(self):
        import inspect
        import importlib

        m = importlib.import_module("agents.subagents")
        src = inspect.getsource(m.build_product_analyzer_message)
        assert "persist_path" in src
        assert "rendered_jsonld.txt" in src

    def test_no_caller_regression_without_persist_path(self, tmp_path):
        import importlib

        m = importlib.import_module("agents.subagents")
        # legacy single-arg call shape: persist is opt-in, nothing written
        with _fake_render(HTML):
            out = m._fetch_rendered_jsonld("https://x.example/p/1")
        assert out
        assert not (tmp_path / "rendered_jsonld.txt").exists()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
