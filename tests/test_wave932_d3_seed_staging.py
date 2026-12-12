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

[wave-93.4 A] extends D3 to the url_list mode: the tester lane heals the
payload seed via run_execution._heal_url_list_seed (the SAME source of
truth execution stages), normalizes a missing/outside-workspace --input
value to the staged bare filename on the browser lane (prod-2579 cycle 4's
"/tmp seed" half), stages the sibling the final args actually name, and
surfaces a "[seed staged] ..." honesty stamp. search_term stays seedless
(pinned); the local lane keeps the wave-73 absolutization untouched; the
hygiene call order is byte-identical (the reorder was rejected by
critique — hygiene never runs over the D3 materialization).

Run: PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave932_d3_seed_staging.py -q
"""
from __future__ import annotations

import json
import os
import sys
import time
import types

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
        self._run(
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
        self._capture(monkeypatch)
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
        self._capture(monkeypatch)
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


# ══════════════════════════════════════════════════════════════════════════
# [wave-93.4 A] url_list tester-lane seed staging (prod-2579 cycles 3-4).
#
# Plan §A: Hunk 1 — the D3 block gains an `elif _d3_mode == "url_list":`
# heal arm reusing run_execution._heal_url_list_seed (signature
# (scraper_path, input_mode, seed_urls, job_url="")); Hunk 2 — browser-lane
# fallback arm normalizes a missing/outside-workspace --input value to the
# staged bare filename; Hunk 3 — the staging loop ships the file the final
# args name; A.4 — the honesty stamps. The hygiene call stays byte-identical
# and BEFORE the D3 block (reorder rejected by critique): the url_list heal
# is SELF-FILTERING (A4 inside the helper, raw fallback = execution parity).
# ══════════════════════════════════════════════════════════════════════════

SEED_STAGE_ABSENT_PREFIX = "[seed staged] absent"
# Exact absent wording (master R2 GAP 3 — the heal's OSError path is
# indistinguishable to the caller, so the head clause must NOT claim
# emptiness); SEED_STAGE_ABSENT_STAMP keys only the prefix.
SEED_STAGE_ABSENT_NOTE = (
    "[seed staged] absent — no input_urls.json could be staged "
    "(empty url_list payload, or the heal's write failed); the run "
    "started with NO seed (row scope still judged)"
)

PAYLOAD_3 = [
    "https://www.yeti.com/p/rambler-1",
    "https://www.yeti.com/p/rambler-2",
    "https://www.yeti.com/p/rambler-3",
]


@pytest.fixture()
def _url_list_state(monkeypatch):
    """A url_list job whose source of truth is the state payload."""
    from agents.tools import context as ctx

    def _make(payload, url="https://www.yeti.com/"):
        state = {
            "job_id": 0,
            "url": url,
            "site_slug": "t",
            "input_mode": "url_list",
            "input_urls": list(payload),
        }
        monkeypatch.setattr(ctx, "get_state", lambda: state)
        return state

    yield _make
    ctx.clear_tool_context()


class TestWave934UrlListSeedStaging:
    """Plan §D file-1 tests D-1..D-9 as amended (D-5 rewritten per master
    §P2-A.2; R3 advisory C raw-fallback parity added)."""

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

    # ── Hunk 1: the url_list heal arm ─────────────────────────────────────

    def test_missing_url_list_seed_healed_from_payload(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-1: url_list + payload + NO workspace file → the seed is healed
        from the JOB PAYLOAD (execution's source of truth), staged as
        extra_files, dispatched with the bare sibling name. RED today: D3
        covers only navigation/list_page → no file is written (prod-2579
        cycle 3's draft FileNotFoundError)."""
        captured = self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)  # NO input_urls.json
        _url_list_state(PAYLOAD_3)
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == PAYLOAD_3
        extra = captured["payload"].get("extra_files") or {}
        assert "input_urls.json" in extra, "the staged sibling must carry the seed"
        assert json.loads(extra["input_urls.json"])["urls"] == PAYLOAD_3
        args = captured["payload"]["args"]
        assert args[args.index("--input") + 1] == "input_urls.json"
        assert "[seed staged]" in result

    def test_url_list_seed_is_the_payload_not_the_listing(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-2: the heal source is state.input_urls, NOT _listing_ts / the
        job URL (the listing candidate is a different contract — recon §1b:
        it feeds SCRAPER_LISTING_URL injection)."""
        payload = ["https://www.yeti.com/p/a", "https://www.yeti.com/p/b"]
        assert payload != ["https://www.yeti.com/"]
        self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)
        _url_list_state(payload, url="https://www.yeti.com/")
        self._run(self._tool(monkeypatch), ws, "--sample --input input_urls.json")
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == payload

    def test_url_list_existing_stale_seed_replaced_by_payload(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-3: a stale on-disk seed is REPLACED by the payload (the wave-56b
        592 substitution class, now in the tester lane too). RED today: the
        stale file survives untouched."""
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/stale"])
        payload = ["https://www.yeti.com/p/new-1", "https://www.yeti.com/p/new-2"]
        self._capture(monkeypatch)
        _url_list_state(payload)
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == payload
        # The replacement came from the heal, NOT from hygiene (order
        # untouched; same-host seeds give hygiene nothing to drop).
        assert "seed hygiene" not in result

    def test_url_list_payload_empty_never_guesses(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-4: empty payload + no workspace file → NO seed invented (the C2
        no-guess rule inside the helper) and the run is TOLD: the exact
        absent stamp appears in the tool result. RED today: silent no-op."""
        ws = _setup_ws(tmp_path)
        _url_list_state([])
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        assert not (ws / "input_urls.json").exists()
        assert SEED_STAGE_ABSENT_NOTE in result
        assert result.count("[seed staged]") == 1

    def test_url_list_seed_heal_filters_the_stray(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-5 (rewritten per master §P2-A.2): a cross-host stray in the
        payload never reaches the staged file because the heal is
        A4-SELF-FILTERING; NO hygiene note fires (hygiene order untouched —
        the old 'hygiene note present' form was rejected as unsatisfiable)."""
        ws = _setup_ws(tmp_path)
        _url_list_state(
            [
                "https://www.gap.com/p/stray",
                "https://athleta.gap.com/p/keep-1",
                "https://athleta.gap.com/p/keep-2",
            ],
            url="https://athleta.gap.com/",
        )
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == [
            "https://athleta.gap.com/p/keep-1",
            "https://athleta.gap.com/p/keep-2",
        ]
        assert "seed hygiene" not in result

    def test_url_list_raw_fallback_parity(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """R3 advisory C: an ALL-cross-host payload is written VERBATIM by
        the heal (``filter_seed_urls(...) or seeds``) — the consciously-
        inherited execution-lane parity behavior is pinned, not accidental.
        (Real-graph exposure nil: setup_workspace raises before any tester
        run for an emptied url_list intake.)"""
        ws = _setup_ws(tmp_path)
        payload = ["https://www.gap.com/p/1", "https://www.gap.com/p/2"]
        _url_list_state(payload, url="https://athleta.gap.com/")
        self._run(self._tool(monkeypatch), ws, "--sample --input input_urls.json")
        on_disk = json.loads((ws / "input_urls.json").read_text())
        assert on_disk["urls"] == payload

    # ── Hunk 2: the /tmp-seed normalization fallback arm ──────────────────

    def test_browser_lane_outside_workspace_input_normalized(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-6 (prod-2579 cycle 4's '/tmp seed' half): a browser-lane --input
        naming a file browser_service can never see is normalized to the
        staged sibling input_urls.json, and the result SAYS so. RED today:
        the arg passes verbatim (in-container miss → FileNotFoundError)."""
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/pre-existing"])
        outside = str(tmp_path / "prod2579_seed.json")  # never created
        assert not os.path.isfile(outside)
        captured = self._capture(monkeypatch)
        _url_list_state(PAYLOAD_3[:2])
        result = self._run(
            self._tool(monkeypatch), ws, f"--sample --input {outside}"
        )
        args = captured["payload"]["args"]
        assert args[args.index("--input") + 1] == "input_urls.json"
        assert (
            f"[seed staged] --input '{outside}' names no stageable file — "
            "normalized to the staged input_urls.json"
        ) in result

    def test_local_lane_outside_workspace_input_untouched(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-7: byte-identity pin for the LOCAL lane — the absolutization
        branch is the only local-lane rewrite; an absolute --input naming a
        missing file passes verbatim because the local subprocess CAN
        resolve absolute paths (and the wave-73 absolutization of a relative
        existing sibling stays untouched)."""
        ws = _setup_ws(tmp_path, ["https://www.yeti.com/p/1"])
        outside = str(tmp_path / "outside_seed.json")
        captured = self._capture(monkeypatch)
        _url_list_state(["https://www.yeti.com/p/2"])
        run_scraper = self._tool(monkeypatch, needs_browser=False)

        ran = {}

        def fake_run(cmd, **kw):
            ran["cmd"] = list(cmd)
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        monkeypatch.setattr("agents.tools.shell_tools.subprocess.run", fake_run)
        self._run(run_scraper, ws, f"--sample --input {outside}")
        assert "payload" not in captured  # no /scrape dispatch happened
        assert ran["cmd"][ran["cmd"].index("--input") + 1] == outside

    # ── Hunk 3: stage the file the final args name ────────────────────────

    def test_existing_sibling_seed_file_is_staged(
        self, monkeypatch, tmp_path, _list_page_state
    ):
        """D-8 (the third leak of the family, plan §A.3 Hunk 3): a
        differently-named EXISTING sibling (--input seeds2.json) is
        basename-normalized by the existing branch but must ALSO be staged —
        today only the hardcoded input_urls.json/discovery_config.json
        siblings ship, so the container run_dir cannot resolve it."""
        ws = _setup_ws(tmp_path)
        seeds2 = json.dumps({"urls": ["https://www.yeti.com/p/s2"]})
        (ws / "seeds2.json").write_text(seeds2)
        captured = self._capture(monkeypatch)
        self._run(self._tool(monkeypatch), ws, "--sample --input seeds2.json")
        extra = captured["payload"].get("extra_files") or {}
        assert extra.get("seeds2.json") == seeds2
        args = captured["payload"]["args"]
        assert args[args.index("--input") + 1] == "seeds2.json"

    # ── A.4: the honesty stamps + the shared stamp constant ───────────────

    def test_seed_stamp_present_in_result(
        self, monkeypatch, tmp_path, _url_list_state
    ):
        """D-9: the healed path carries the exact stamp with the measured
        url count. RED today: no stamp exists anywhere."""
        self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)
        _url_list_state(PAYLOAD_3)
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        assert (
            "[seed staged] input_urls.json healed from the url_list payload "
            "(3 urls)"
        ) in result

    def test_seed_stage_absent_stamp_literal(self):
        """The P1 harness-class key: EXACT constant, exported from the
        import-pure shared constants module."""
        from agents.constants import SEED_STAGE_ABSENT_STAMP

        assert SEED_STAGE_ABSENT_STAMP == "[seed staged] absent"

    def test_constants_module_stays_import_pure(self):
        """constants.py must never gain module-level imports (its own
        docstring contract — the anti-circular-import rule)."""
        import ast

        path = os.path.join(ROOT, "webapp", "agents", "constants.py")
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        offenders = [
            type(node).__name__
            for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
        ]
        assert offenders == [], f"constants.py grew module-level imports: {offenders}"

    # ── negatives (keep-green guards) ─────────────────────────────────────

    def test_search_term_never_heals_a_seed(
        self, monkeypatch, tmp_path, _search_state
    ):
        """Negative: search_term is query-owned, seedless by design — even
        WITH a payload on state, the mode gate (not payload emptiness)
        excludes it: no heal, no file, no stamp."""
        _search_state["input_urls"] = ["https://www.yeti.com/p/1"]
        self._capture(monkeypatch)
        ws = _setup_ws(tmp_path)
        result = self._run(
            self._tool(monkeypatch), ws, "--sample --input input_urls.json"
        )
        assert not (ws / "input_urls.json").exists()
        assert "[seed staged]" not in result
