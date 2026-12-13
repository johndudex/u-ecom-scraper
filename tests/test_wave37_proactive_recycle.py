"""[wave-37 W37-OPS → wave-93.5] Scraper-Chrome recycle path guard.

The wave-37 sustained-pressure PROACTIVE recycle (SustainedPressureTracker +
BROWSER_PROACTIVE_RECYCLE / BROWSER_RECYCLE_RATIO / BROWSER_RECYCLE_SUSTAINED_S)
was never enabled and is REMOVED in wave-93.5 (dead-switch + absence pins:
tests/test_wave935_bs_switch_removal.py::TestProactiveRecycleRemoved). This
file keeps the ONE pin that still guards a live path: the B1-6 idle recycle
must never stop the MCP Chrome (analyzer/tester sessions ride it).

The policy module is stdlib-only so it loads by path (server.py imports
fastapi, absent in this image — same idiom as test_browser_resilience).

Run: docker compose exec -T -w /app/webapp django python -m pytest ../tests/test_wave37_proactive_recycle.py -q
"""
from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

SERVER_PATH = os.path.join(ROOT, "browser_service", "server.py")


class TestServerWiring:
    """Source-level pin: only the scraper Chrome is stopped by the recycle
    path, behind the scrape-protection guard (the between-navigations
    guarantee) — the pressure arm is gone, the idle arm is the only trigger."""

    def _fn_src(self) -> str:
        src = open(SERVER_PATH, encoding="utf-8").read()
        m = re.search(
            r"^def _maybe_recycle_scraper_chrome\(.*?(?=^def |^class )",
            src, re.M | re.S,
        )
        assert m, "_maybe_recycle_scraper_chrome not found in server.py"
        return m.group(0)

    def test_idle_recycle_guard_chain_intact(self):
        src = self._fn_src()
        i_guard = src.find("_scrape_protection_active()")
        i_stop = src.find("stop_scraper_chrome")
        assert i_guard != -1, "the between-navigations guard must exist"
        assert i_stop != -1
        assert i_guard < i_stop, (
            "the idle recycle may only fire with no in-flight /scrape run "
            "(the guard), and stop only the scraper Chrome (never MCP)"
        )
        # [wave-93.5] the pressure arm is gone — the idle trigger is the
        # only path to stop_scraper_chrome in this fn
        assert src.count("stop_scraper_chrome") == 1

    def test_no_mcp_stop_in_the_recycle_path(self):
        src = self._fn_src()
        assert "stop_mcp" not in src and 'restart_chrome("mcp"' not in src, (
            "analyzer/tester sessions ride the MCP Chrome — it must never be "
            "recycled by this path"
        )


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-v"]))
