"""[wave-93.5 A-shavings] Dead-code shavings from the /scrape-family cleanup
sub-wave (Plan C A1-A4; double-APPROVE critique round, ledger W935-15/16).

Source-regex pins ONLY: browser_service/__init__ imports fastapi (absent in the
django test image), so no test may import browser_service.server — the
established harness in the d5/wave935 switch files is reading module source,
and this file follows it.

Pins:
- A1 server.py module-head `from .scraper_runner import run_scraper_script`
  is GONE (dead binding; sole use re-imports locally inside
  _run_scrape_guarded), while the guard's LOCAL import survives — /scrape
  behavior byte-identical.
- A2 scrapers/dystaffing-com/scraper.py: the guaranteed-422 browser lane
  (_fetch_browser + use_browser + BROWSER_SERVICE_URL) is GONE; the HTTP lane
  and its function-local httpx import stay.
- A3 tests/test_w9_lazy_scraper_chrome.py: the dead SCRAPER_CHROME_LAZY env
  write is GONE (constant True since 93.5), while the live CHROME_HEADLESS /
  DISPLAY setenv plumbing and all lazy_idle / scraper_not_required pins stay.

B1-B7 (the /scrape family itself) are DEFERRED to the R-wave per plan C —
nothing here touches the live family.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "browser_service" / "server.py"
DYSTAFFING = REPO / "scrapers" / "dystaffing-com" / "scraper.py"
W9 = REPO / "tests" / "test_w9_lazy_scraper_chrome.py"


def _src(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_a1_server_module_head_runner_import_gone():
    src = _src(SERVER)
    head = src[:4000]
    assert "from .scraper_runner import run_scraper_script" not in head, (
        "A1: the dead module-head binding must be deleted (sole use re-imports "
        "locally inside _run_scrape_guarded)"
    )


def test_a1_guard_local_import_survives():
    src = _src(SERVER)
    assert (
        "from .scraper_runner import STEALTH_SELF_LAUNCH_FLAVORS, run_scraper_script"
        in src
    ), "the _run_scrape_guarded local import is load-bearing — A1 must not touch it"


def test_a2_dystaffing_dead_browser_lane_gone():
    src = _src(DYSTAFFING)
    assert "_fetch_browser" not in src, "A2: the guaranteed-422 lane must go"
    assert "use_browser" not in src, "A2: use_browser param/branches must go"
    assert "BROWSER_SERVICE_URL" not in src, (
        "A2: the const's only use was inside _fetch_browser"
    )


def test_a2_dystaffing_http_lane_intact():
    src = _src(DYSTAFFING)
    assert "def scrape_listing(" in src, "A2 must not touch the HTTP lane"
    assert "def _fetch(" in src, "A2 must keep the function-local HTTP fetch"
    assert "import httpx" in src, "httpx is function-local in _fetch — kept"


def test_a3_w9_dead_lazy_env_write_gone():
    src = _src(W9)
    assert 'setenv("SCRAPER_CHROME_LAZY"' not in src, (
        "A3: the env read is deleted since 93.5 (constant True) — the test "
        "write is a no-op"
    )
    assert 'scraper_chrome_state() == "lazy_idle"' in src, (
        "A3 must keep the live lazy_idle semantics pin"
    )


def test_a3_w9_live_setenvs_survive():
    src = _src(W9)
    assert 'setenv("CHROME_HEADLESS"' in src, "P2: live knob — preserved"
    assert 'setenv("DISPLAY"' in src, "P2: live knob — preserved"
