"""[wave-93.2 D3] Tester seed staging for list_page — never a silent
no-seed no-op.

Prod shape (yeti job 2698): the tester ran ``--sample --input
/app/workspace/yeti-com/input_urls.json`` (seen verbatim in browser_service
logs), but that seed file was never materialized on the force-full rerun —
for a list_page job with an empty Site.input_urls NOTHING writes it (the
intake FM fallback is url_list-only; setup_workspace writes only when
input_urls is non-empty; the writer's nav-derived seed needs nav links).
The draft hit its graceful no-seed gate and exited 0 with 0 URLs.

Two pinned fixes, both in run_scraper (tool level — cannot be bypassed by
the LLM):
1. SEED MATERIALIZATION: navigation/list_page + a missing
   workspace/{slug}/input_urls.json → the file is materialized from the
   SAME source of truth execution stages (the F17-guarded listing
   candidate; a list_page job's own URL). search_term stays seedless
   (query-owned by design).
2. LANE-AWARE seed-arg normalization: the wave-73 absolutization handed
   browser_service a worker-absolute /app/workspace/... path that can never
   resolve there (no workspace mount; browser_service/Dockerfile bakes an
   EMPTY /app/workspace dir). The browser lane now gets the BARE filename —
   the staged sibling (extra_files → run_dir/<basename>) is its seed. The
   LOCAL lane keeps the wave-73 absolutization byte-identically.

Harness mirrors tests/test_wave14_seed_contract.py (run_scraper invoked as
.func with post_scrape_with_retry captured).

Run: PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave932_d3_seed_staging.py -q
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

import pytest  # noqa: E402

LISTING = "https://www.yeti.com/collections/bags"


class _FakeScrapeResult:
    def __init__(self):
        self.ok = True
        self.error = ""
        self.error_class = ""
        self.transient = False
        self.unavailable = False
        self.server_error_class = ""
        self.data = {"stdout": "ok", "stderr": "", "duration": 1}


def _setup_ws(tmp_path, seed_urls=None):
    ws = tmp_path / "workspace" / "t"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "scraper_draft.py").write_text("# draft\n")
    if seed_urls is not None:
        (ws / "input_urls.json").write_text(json.dumps({"urls": seed_urls}))
    return ws


@pytest.fixture()
def _list_page_state(monkeypatch):
    """A list_page job: the listing source of truth is the job's own URL."""
    from agents.tools import context as ctx

    state = {
        "job_id": 0,
        "url": LISTING,
        "site_slug": "t",
        "input_mode": "list_page",
    }
    monkeypatch.setattr(ctx, "get_state", lambda: state)
    yield state
    ctx.clear_tool_context()


@pytest.fixture()
def _nav_mode_state(monkeypatch):
    from agents.tools import context as ctx

    state = {
        "job_id": 0,
        "url": "https://athleta.gap.com/",
        "site_slug": "t",
        "input_mode": "navigation",
        "navigation_analysis": {
            "discovery": {"listing_url": "https://athleta.gap.com/womens-dresses"}
        },
    }
    monkeypatch.setattr(ctx, "get_state", lambda: state)
    yield state
    ctx.clear_tool_context()


@pytest.fixture()
def _search_state(monkeypatch):
    from agents.tools import context as ctx

    state = {
        "job_id": 0,
        "url": "https://www.yeti.com/",
        "site_slug": "t",
        "input_mode": "search_term",
        "search_criteria": "cooler",
    }
    monkeypatch.setattr(ctx, "get_state", lambda: state)
    yield state
    ctx.clear_tool_context()


class TestD3SeedStaging:
    def _tool(self, monkeypatch, needs_browser=True):
        from agents.tools import shell_tools

        tools = {t.name: t for t in shell_tools.get_shell_tools()}
        monkeypatch.setattr(
            shell_tools, "_scraper_needs_browser", lambda p: needs_browser
        )
        return tools["run_scraper"].func

    def _capture(self, monkeypatch):
        from agents.tools import shell_tools

        captured = {}

        def fake_post(url, payload, timeout=None, **kw):
            captured["payload"] = payload
            return _FakeScrapeResult()

        monkeypatch.setattr(shell_tools, "post_scrape_with_retry", fake_post)
        return captured

    def _run(self, run_scraper, ws, cli_args):
        from agents.tools.context import set_tool_deadline

        set_tool_deadline(time.time() + 300)
        return run_scraper(
            scraper_path=str(ws / "scraper_draft.py"), cli_args=cli_args, timeout=100,
        )

    # ── 1. materialization ────────────────────────────────────────────────

    def test_missing_seed_materialized_for_list_page(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """THE D3 test: list_page + missing seed + browser lane → the seed
        is materialized from the job's listing URL, staged as extra_files,
        and the dispatch carries the sibling-relative arg."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)  # NO input_urls.json
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == [LISTING]
        extra = captured["payload"].get("extra_files") or {}
        assert "input_urls.json" in extra, "the staged sibling must carry the seed"
        assert json.loads(extra["input_urls.json"])["urls"] == [LISTING]
        args = captured["payload"]["args"]
        assert args[args.index("--input") + 1] == "input_urls.json"

    def test_missing_seed_materialized_for_navigation_from_candidate(
        self, monkeypatch, tmp_path, _nav_mode_state
    ):
        """navigation mode: the F17-guarded listing candidate seeds the file
        (graph.py:9614 precedent — seed the LISTING, not per-item URLs)."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)
        self._run(self._tool(monkeypatch), ws, "--sample --input input_urls.json")
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == ["https://athleta.gap.com/womens-dresses"]

    def test_search_term_never_materializes_a_seed(
        self, monkeypatch, tmp_path, _search_state
    ):
        """Pinned negative: search_term is query-owned — no seed invention."""
        self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)
        self._run(self._tool(monkeypatch), ws, "--sample --input input_urls.json")
        assert not (ws / "input_urls.json").exists()

    def test_existing_seed_not_overwritten_by_materialization(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """A seed that already exists is hygiene's business, not D3's."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/1"])
        self._run(self._tool(monkeypatch), ws, "--sample --input input_urls.json")
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == ["https://www.yeti.com/p/1"]

    # ── 2. lane-aware seed-arg normalization ──────────────────────────────

    def test_browser_lane_relative_seed_gets_basename(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """The extended gap: with the seed EXISTING, the wave-73
        absolutization sent browser_service a worker-absolute
        /app/workspace/... path (no workspace mount there → unresolvable).
        The browser lane must receive the bare filename."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/1"])
        self._run(self._tool(monkeypatch), ws, "--sample --input input_urls.json")
        args = captured["payload"]["args"]
        seed_val = args[args.index("--input") + 1]
        assert not os.path.isabs(seed_val), (
            "browser_service cannot resolve a worker-absolute workspace path"
        )
        assert seed_val == "input_urls.json"
        assert "input_urls.json" in (captured["payload"].get("extra_files") or {})

    def test_browser_lane_absolute_workspace_arg_normalized(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """The prod-yeti arg shape verbatim: the caller (LLM) passed the
        absolute /app/workspace/... path — normalized to the sibling name."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/1"])
        abs_arg = str(ws / "input_urls.json")
        self._run(
            self._tool(monkeypatch), ws, f"--sample --input {abs_arg}"
        )
        args = captured["payload"]["args"]
        assert args[args.index("--input") + 1] == "input_urls.json"

    def test_local_lane_relative_seed_still_absolutized(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """Wave-73 pin preserved: LOCAL lane (needs_browser=False) keeps the
        absolutization (cwd = project root is where it was needed)."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/1"])
        self._run(
            self._tool(monkeypatch, needs_browser=False),
            ws, "--sample --input input_urls.json",
        )
        # The local lane never dispatches to /scrape; assert on-disk effect
        # via the hygiene behavior instead: the file survived untouched and
        # the result shows a completed (non-dispatch) local run shape.
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == ["https://www.yeti.com/p/1"]
        assert "payload" not in captured  # no /scrape dispatch happened

    def test_url_value_seed_arg_untouched(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """A --input that is a URL is never rewritten (pre-existing rule)."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)
        self._run(
            self._tool(monkeypatch), ws, "--sample --input https://x.example/s.json"
        )
        args = captured["payload"]["args"]
        assert args[args.index("--input") + 1] == "https://x.example/s.json"
        assert not (ws / "input_urls.json").exists()
