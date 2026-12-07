"""[wave-93 item 2] Fail-fast ban circuit breaker + its cascade transport.

Job 2425/2427 yeti.com class: the probe honestly passes a SMALL burst on a
plain rung, the derived plain scraper hits the PX wall during the real crawl,
and the loop bleeds one ~5s ban per URL until the tester's 300s wall — 0/156
with a verdict the cascade cannot act on. Item 2 aborts the crawl after N
consecutive bans with a PARTIAL artifact + ``metadata.banned_abort`` and a
clean ``sys.exit(2)``, and gives the exit a DETERMINISTIC consumer reachable
from the testing cascade (plan §2a [B5]):

- ``src/ban_guard.py`` — ``classify_ban`` + ``BanBreaker`` (single source of
  truth; marker vocabulary mirrors probe.py ``_classify_uc_block``);
- templates wire the breaker into their phase-2 loops (UC / requests /
  http_navigation);
- ``webapp/agents/constants.py`` — ``BAN_ABORT_SENTINEL`` +
  ``ban_abort_token`` (import-safe by design — constants imports nothing);
- ``shell_tools.run_scraper`` BOTH lanes append the sentinel from the output
  metadata (the tester LLM and the downstream report see it);
- ``route_after_testing`` — deterministic pre-read (report crash_error lacks
  the sentinel → read the persisted workspace output) + a TOP-placed
  ``classify_test_failure`` arm (before launch/selector/429 — any lower
  placement lets ``_BLOCKED_RE`` steal "blocked" out of the sentinel) + the
  anti-bot downgrade exemption;
- ``run_execution`` stamps the sentinel into the persisted execution record
  (production-record honesty).

Run: docker compose exec -T django bash -lc 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave93_ban_breaker.py -q'
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

try:  # RED-tolerant import: every ban_guard test fails with a named reason
    ban_guard = importlib.import_module("src.ban_guard")
except Exception as _exc:  # pragma: no cover - RED phase only
    ban_guard = None
    _BAN_GUARD_IMPORT_ERROR = str(_exc)

rat = importlib.import_module("agents.nodes.route_after_testing")
constants = importlib.import_module("agents.constants")


def _require_ban_guard():
    assert ban_guard is not None, (
        f"src/ban_guard.py missing or unimportable: "
        f"{globals().get('_BAN_GUARD_IMPORT_ERROR', '?')}"
    )


# ── helpers ────────────────────────────────────────────────────────────────


def _literal_from_source(path: str, varname: str):
    """Pull a module-level literal without importing the module (probe.py
    needs fastapi; graph.py drags the whole graph)."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == varname:
                    return ast.literal_eval(node.value)
    return None


def _report(crash="", **over):
    rep = {
        "overall_assessment": "FAIL",
        "confidence_score": 0.35,
        "crash_error": crash,
    }
    rep.update(over)
    return rep


# ── src/ban_guard.py unit matrix (plan §2c RED behavioral) ─────────────────


class TestBanGuardUnitMatrix:
    def test_403_is_a_ban_and_increments(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(403, "") is True
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban()
        assert br.bans == 1
        assert not br.tripped

    def test_404_is_neutral(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(404, "<html>not found</html>") is False
        br = ban_guard.BanBreaker(limit=2)
        br.observe_ban()
        br.observe_neutral()
        br.observe_neutral()
        assert br.bans == 1 and not br.tripped

    def test_410_and_other_5xx_neutral(self):
        _require_ban_guard()
        for status in (410, 500, 502, 301, 302):
            assert ban_guard.classify_ban(status, "<html>serve noise</html>") is False, status

    def test_503_is_a_ban(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(503, "") is True

    def test_content_success_resets(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        br.observe_ban()
        br.observe_ban()
        assert br.bans == 2
        br.observe_success()
        assert br.bans == 0
        assert not br.tripped

    def test_five_consecutive_bans_trip(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=5)
        for _ in range(4):
            br.observe_ban()
        assert not br.tripped
        br.observe_ban()
        assert br.tripped

    def test_limit_zero_never_trips(self):
        _require_ban_guard()
        br = ban_guard.BanBreaker(limit=0)
        for _ in range(50):
            br.observe_ban()
        assert not br.tripped

    def test_limit_reads_env_with_default(self, monkeypatch):
        """[wave-93 review] the shipped default is OFF (0) pending the
        adversarial-fix pass — the breaker is opt-in via env until then."""
        _require_ban_guard()
        monkeypatch.delenv("SCRAPER_BAN_ABORT_N", raising=False)
        assert ban_guard.BanBreaker().limit == 0

    def test_env_zero_disables(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_N", "0")
        br = ban_guard.BanBreaker()
        assert br.limit == 0
        for _ in range(10):
            br.observe_ban()
        assert not br.tripped

    def test_env_malformed_falls_back_to_default(self, monkeypatch):
        _require_ban_guard()
        monkeypatch.setenv("SCRAPER_BAN_ABORT_N", "five")
        assert ban_guard.BanBreaker().limit == 0

    def test_small_page_generic_marker_bans(self):
        _require_ban_guard()
        body = "<html><body>Checking you are human. captcha verification</body></html>"
        assert len(body) < ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is True

    def test_large_page_prose_captcha_is_not_a_ban(self):
        _require_ban_guard()
        filler = "Real product content. " * 3000  # > 50,000 chars
        body = f"<html><body>{filler} The word captcha appears in prose here.</body></html>"
        assert len(body) > ban_guard.SMALL_PAGE_BYTES
        assert ban_guard.classify_ban(200, body) is False

    def test_strong_marker_anywhere_is_a_ban_even_large(self):
        _require_ban_guard()
        filler = "x" * 60_000
        body = f"<html><body>{filler}press &amp; hold to continue</body></html>".replace(
            "&amp;", "&"
        )
        assert ban_guard.classify_ban(200, body) is True

    def test_strong_px_captcha_marker(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(200, "<html>px-captcha</html>") is True

    def test_empty_body_clean_status_not_a_ban(self):
        _require_ban_guard()
        assert ban_guard.classify_ban(200, "") is False
        assert ban_guard.classify_ban(None, None) is False
        assert ban_guard.classify_ban(0, "") is False

    def test_block_status_codes_parity(self):
        _require_ban_guard()
        graph_codes = _literal_from_source(
            os.path.join(ROOT, "webapp", "agents", "graph.py"), "_BLOCK_STATUS_CODES"
        )
        probe_codes = _literal_from_source(
            os.path.join(ROOT, "browser_service", "probe.py"),
            "_SUSTAIN_BLOCK_STATUS_CODES",
        )
        assert set(ban_guard.BLOCK_STATUS_CODES) == {401, 403, 407, 429, 503}
        assert graph_codes is not None and probe_codes is not None
        assert set(ban_guard.BLOCK_STATUS_CODES) == set(graph_codes)
        assert set(ban_guard.BLOCK_STATUS_CODES) == set(probe_codes)


# ── constants sentinel ─────────────────────────────────────────────────────


class TestBanAbortSentinel:
    def test_sentinel_value(self):
        assert constants.BAN_ABORT_SENTINEL == "BAN-ABORT:"

    def test_token_format(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        assert tok == "BAN-ABORT: blocked after 5 consecutive bans (last=https://yeti.com/p/1)"
        assert constants.BAN_ABORT_SENTINEL in tok

    def test_token_vocabulary_safe(self):
        """[C10] No earlier regex class may steal the sentinel: it must never
        carry timeout / launch / selector / traceback vocabulary."""
        tok = constants.ban_abort_token(3, "https://x/")
        lowered = tok.lower()
        for bad in ("timeout", "exceeded", "launch", "selector", "traceback"):
            assert bad not in lowered, bad

    def test_constants_module_imports_nothing(self):
        """Header constraint: constants.py must NEVER import from other
        agents-package modules (circular-import safety)."""
        src_path = os.path.join(ROOT, "webapp", "agents", "constants.py")
        with open(src_path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("agents", "webapp")), alias.name
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith(("agents", "webapp")), mod
                assert node.level == 0, "relative import in constants.py"


# ── classify_test_failure arm ([B5/C10] TOP placement) ─────────────────────


class TestClassifyBanAbortArm:
    def test_sentinel_zero_items_is_strategy_banned_abort(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        action, reason = rat.classify_test_failure(_report(tok), "http_requests")
        assert action == "strategy"
        assert "banned_abort" in reason

    def test_sentinel_with_items_still_strategy(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        action, reason = rat.classify_test_failure(
            _report(tok, extracted_items=3), "http_requests"
        )
        assert action == "strategy"
        assert "banned_abort" in reason

    def test_arm_sits_above_launch_and_selector_arms(self):
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        # A sentinel crash that ALSO carries launch/selector vocabulary must
        # still classify as the ban verdict — the arm fires before both.
        for tail in (
            "browserType.launch: Failed to launch chromium",
            "TimeoutError: Timeout waiting for selector '.price'",
        ):
            action, reason = rat.classify_test_failure(
                _report(f"{tok}\n{tail}"), "playwright"
            )
            assert action == "strategy", tail
            assert "banned_abort" in reason, tail

    def test_nested_script_checks_sentinel_fires(self):
        tok = constants.ban_abort_token(4, "https://yeti.com/p/2")
        rep = _report("", script_checks={"crash_error": tok})
        action, reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "strategy"
        assert "banned_abort" in reason

    def test_mapping_shape_byte_identical_without_sentinel(self):
        rep = _report(
            "",
            extracted_items=20,
            remediation={"target": "mapping", "fields": ["price"]},
        )
        action, reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "mapping"
        assert reason.startswith("field gap")

    def test_refine_shape_byte_identical_without_sentinel(self):
        rep = _report("", extracted_items=5)
        action, reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "refine"
        assert reason == "5 items, low quality"

    def test_zero_item_blocked_shape_unchanged_without_sentinel(self):
        rep = _report("Site returned blocked page (403) — could not extract")
        action, _reason = rat.classify_test_failure(rep, "http_requests")
        assert action == "strategy"


# ── router deterministic pre-read ([B5-belt]) ──────────────────────────────


class TestRouterBanPreRead:
    slug = "ban-preread-site"

    def _workspace_output(self, tmp_path: Path, banned_abort=None, raw=None):
        ws = tmp_path / "workspace" / self.slug
        ws.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            (ws / "output_20261207_000000_1.json").write_text(raw, encoding="utf-8")
            return
        payload = {
            "site": {"name": "t"},
            "products": [],
            "metadata": {
                "phase": "extraction",
                **(
                    {"banned_abort": banned_abort}
                    if banned_abort is not None
                    else {}
                ),
            },
        }
        (ws / "output_20261207_000000_1.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def test_injects_sentinel_into_clean_report(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(
            tmp_path,
            banned_abort={
                "consecutive_bans": 5,
                "last_url": "https://yeti.com/p/1",
                "last_status": 403,
            },
        )
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert constants.BAN_ABORT_SENTINEL in report.get("crash_error", "")
        assert "blocked after 5 consecutive bans" in report["crash_error"]

    def test_existing_sentinel_left_untouched(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(
            tmp_path,
            banned_abort={"consecutive_bans": 5, "last_url": "u", "last_status": 403},
        )
        tok = constants.ban_abort_token(5, "u")
        report = _report(f"tester wrote it first\n{tok}")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert report["crash_error"].startswith("tester wrote it first")

    def test_no_output_file_leaves_report_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": "ghost-slug"}, root=str(tmp_path))
        assert report["crash_error"] == ""

    def test_malformed_output_leaves_report_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(tmp_path, raw="{not json")
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert report["crash_error"] == ""

    def test_output_without_banned_abort_leaves_report_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
        self._workspace_output(tmp_path)
        report = _report("")
        rat._inject_ban_abort_token(report, {"site_slug": self.slug}, root=str(tmp_path))
        assert report["crash_error"] == ""

    def test_injection_precedes_classify_call_in_source(self):
        src_path = os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        inject_at = src.find("_inject_ban_abort_token(report, state)")
        classify_at = src.find("classify_test_failure(report, _strategy, state)")
        assert inject_at != -1, "router pre-read call missing"
        assert classify_at != -1
        assert inject_at < classify_at, "pre-read must run BEFORE the classify call"


# ── anti-bot downgrade exemption ([C11]) ───────────────────────────────────


class TestAntiBotDowngradeExemption:
    def test_carries_ban_abort_helper(self):
        tok = constants.ban_abort_token(5, "u")
        assert rat._carries_ban_abort(_report(tok), "") is True
        assert rat._carries_ban_abort(_report(""), tok) is True
        assert (
            rat._carries_ban_abort(_report("", script_checks={"crash_error": tok}), "")
            is True
        )
        assert rat._carries_ban_abort(_report(""), "") is False
        assert rat._carries_ban_abort(_report("playwright timed out"), "") is False

    def test_sentinel_strategy_verdict_survives_anti_bot_state(self):
        """_anti_bot + strategy verdict + sentinel → the exemption skips the
        downgrade: the router consults the strategy ladder."""
        tok = constants.ban_abort_token(5, "https://yeti.com/p/1")
        state = {
            "job_id": 0,
            "site_slug": "no-such-workspace-ban",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "anti_bot_detected": True,
            "scraper_analysis": {"strategy": "playwright"},
            "test_report": _report(tok),
        }
        assert rat.route_after_testing(state) == "scraper_analyzer"

    def test_without_sentinel_anti_bot_downgrade_still_fires(self):
        """Same shape WITHOUT the sentinel keeps today's routing: the
        strategy verdict is downgraded to a scraper fix → code_writer."""
        state = {
            "job_id": 0,
            "site_slug": "no-such-workspace-ban",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "anti_bot_detected": True,
            "scraper_analysis": {"strategy": "playwright"},
            "test_report": _report("playwright timed out after 300s on page load"),
        }
        assert rat.route_after_testing(state) == "code_writer"

    def test_downgrade_condition_wired_in_source(self):
        src_path = os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        downgrade_at = src.find("strategy switch downgraded to scraper fix")
        assert downgrade_at != -1
        # The exemption clause lives in the downgrade CONDITION (above the arm
        # body that rewrites the reason).
        clause = src[max(0, downgrade_at - 2500) : downgrade_at]
        assert "not _carries_ban_abort(report, _reason)" in clause, (
            "the anti-bot downgrade must exempt the ban-abort sentinel"
        )


# ── shell_tools.run_scraper lane stamps ([B5-primary]) ─────────────────────


def _banned_output_content(consecutive=5, last_url="https://yeti.com/p/1"):
    return json.dumps(
        {
            "site": {"name": "t"},
            "products": [],
            "metadata": {
                "phase": "extraction",
                "banned_abort": {
                    "consecutive_bans": consecutive,
                    "last_url": last_url,
                    "last_status": 403,
                },
            },
        }
    )


class _FakeScrapeResult:
    def __init__(self, data):
        self.ok = True
        self.error = ""
        self.error_class = ""
        self.transient = False
        self.unavailable = False
        self.server_error_class = ""
        self.data = data


@pytest.fixture()
def _tool_state(monkeypatch):
    from agents.tools import context as ctx

    state = {
        "job_id": 0,
        "url": "https://yeti.com/",
        "site_slug": "t",
        "input_mode": "url_list",
    }
    monkeypatch.setattr(ctx, "get_state", lambda: state)
    yield state
    ctx.clear_tool_context()


class TestShellToolsLaneStamps:
    def _run_scraper(self, monkeypatch):
        from agents.tools import shell_tools

        tools = {t.name: t for t in shell_tools.get_shell_tools()}
        return tools["run_scraper"].func

    def test_browser_lane_appends_sentinel(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        ws = tmp_path / "workspace" / "t"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n", encoding="utf-8")
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        monkeypatch.setattr(
            shell_tools,
            "post_scrape_with_retry",
            lambda url, payload, timeout=None, **kw: _FakeScrapeResult(
                {
                    "stdout": "BLOCKED after 5 consecutive bans — aborting crawl honestly",
                    "stderr": "",
                    "returncode": 2,
                    "duration": 3,
                    "output_content": _banned_output_content(),
                    "output_name": "output_1.json",
                }
            ),
        )
        result = self._run_scraper(monkeypatch)(
            scraper_path=str(ws / "scraper_draft.py"), cli_args="", timeout=600,
        )
        assert constants.BAN_ABORT_SENTINEL in result
        assert "blocked after 5 consecutive bans" in result
        assert "[exit code: 2]" in result

    def test_browser_lane_without_banned_abort_unchanged(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        ws = tmp_path / "workspace" / "t"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n", encoding="utf-8")
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        monkeypatch.setattr(
            shell_tools,
            "post_scrape_with_retry",
            lambda url, payload, timeout=None, **kw: _FakeScrapeResult(
                {
                    "stdout": "ok",
                    "stderr": "",
                    "returncode": 0,
                    "duration": 1,
                    "output_content": json.dumps(
                        {"products": [], "metadata": {"phase": "extraction"}}
                    ),
                    "output_name": "output_1.json",
                }
            ),
        )
        result = self._run_scraper(monkeypatch)(
            scraper_path=str(ws / "scraper_draft.py"), cli_args="", timeout=600,
        )
        assert constants.BAN_ABORT_SENTINEL not in result

    def test_browser_lane_malformed_output_content_safe(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        ws = tmp_path / "workspace" / "t"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "scraper_draft.py").write_text("# draft\n", encoding="utf-8")
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: True)
        monkeypatch.setattr(
            shell_tools,
            "post_scrape_with_retry",
            lambda url, payload, timeout=None, **kw: _FakeScrapeResult(
                {
                    "stdout": "ok",
                    "stderr": "",
                    "returncode": 0,
                    "duration": 1,
                    "output_content": "{malformed",
                    "output_name": "output_1.json",
                }
            ),
        )
        result = self._run_scraper(monkeypatch)(
            scraper_path=str(ws / "scraper_draft.py"), cli_args="", timeout=600,
        )
        assert "ok" in result
        assert constants.BAN_ABORT_SENTINEL not in result

    def test_http_lane_appends_sentinel(self, monkeypatch, tmp_path, _tool_state):
        from agents.tools import shell_tools

        run_dir = tmp_path / "http-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "scraper_draft.py").write_text(
            "\n".join(
                [
                    "import json, os, sys",
                    "from datetime import datetime, timezone",
                    "ts = datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S_%f')",
                    "here = os.path.dirname(os.path.abspath(__file__))",
                    "path = os.path.join(here, f'output_{ts}_{os.getpid()}.json')",
                    "json.dump(",
                    "    {'products': [], 'metadata': {'banned_abort': {",
                    "        'consecutive_bans': 5, 'last_url': 'https://yeti.com/p/1',",
                    "        'last_status': 403}}},",
                    "    open(path, 'w'),",
                    ")",
                    "print('BLOCKED after 5 consecutive bans — aborting crawl honestly')",
                    "sys.exit(2)",
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: False)
        tools = {
            t.name: t
            for t in shell_tools.get_shell_tools(project_root=str(run_dir))
        }
        result = tools["run_scraper"].func(
            scraper_path=str(run_dir / "scraper_draft.py"), cli_args="", timeout=120,
        )
        assert "[exit code: 2]" in result
        assert constants.BAN_ABORT_SENTINEL in result
        assert "blocked after 5 consecutive bans" in result

    def test_http_lane_clean_run_without_banned_abort_unchanged(
        self, monkeypatch, tmp_path, _tool_state
    ):
        from agents.tools import shell_tools

        run_dir = tmp_path / "http-run-clean"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "scraper_draft.py").write_text(
            "\n".join(
                [
                    "import json, os, sys, time",
                    "from datetime import datetime, timezone",
                    "time.sleep(0.05)",
                    "ts = datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S_%f')",
                    "here = os.path.dirname(os.path.abspath(__file__))",
                    "path = os.path.join(here, f'output_{ts}_{os.getpid()}.json')",
                    "json.dump({'products': [], 'metadata': {'phase': 'extraction'}}, open(path, 'w'))",
                    "print('done')",
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(shell_tools, "_scraper_needs_browser", lambda p: False)
        tools = {
            t.name: t
            for t in shell_tools.get_shell_tools(project_root=str(run_dir))
        }
        result = tools["run_scraper"].func(
            scraper_path=str(run_dir / "scraper_draft.py"), cli_args="", timeout=120,
        )
        assert constants.BAN_ABORT_SENTINEL not in result


# ── run_execution production-record stamp ([B4]) ───────────────────────────


class TestRunExecutionStamp:
    def test_stamp_token_from_output_metadata(self, tmp_path):
        from agents.nodes.run_execution import _banned_abort_stamp_token

        out = tmp_path / "output_1.json"
        out.write_text(
            json.dumps(
                {
                    "products": [],
                    "metadata": {
                        "banned_abort": {
                            "consecutive_bans": 5,
                            "last_url": "https://yeti.com/p/1",
                            "last_status": 403,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        tok = _banned_abort_stamp_token(str(out))
        assert constants.BAN_ABORT_SENTINEL in tok
        assert "blocked after 5 consecutive bans" in tok

    def test_stamp_token_absent_or_malformed_is_empty(self, tmp_path):
        from agents.nodes.run_execution import _banned_abort_stamp_token

        clean = tmp_path / "clean.json"
        clean.write_text(json.dumps({"products": [], "metadata": {}}), encoding="utf-8")
        assert _banned_abort_stamp_token(str(clean)) == ""
        bad = tmp_path / "bad.json"
        bad.write_text("{nope", encoding="utf-8")
        assert _banned_abort_stamp_token(str(bad)) == ""
        assert _banned_abort_stamp_token(str(tmp_path / "missing.json")) == ""


# ── template source pins (plan §2c RED anti-drift) ─────────────────────────

TEMPLATES = os.path.join(ROOT, "templates")

FORBIDDEN_UC_TOKENS = ("zipfile", "tempfile", "extension_zip")


def _template_src(name: str) -> str:
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
        return fh.read()


class TestTemplateBanBreakerPins:
    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_imports_ban_guard(self, name):
        src = _template_src(name)
        assert "from src.ban_guard import" in src, name

    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_constructs_breaker_in_phase2(self, name):
        src = _template_src(name)
        assert "BanBreaker(" in src, name

    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_writes_banned_abort_metadata(self, name):
        src = _template_src(name)
        assert "banned_abort" in src, name

    @pytest.mark.parametrize(
        "name",
        [
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ],
    )
    def test_aborts_with_clean_exit_two(self, name):
        src = _template_src(name)
        assert "sys.exit(2)" in src, name
        assert "consecutive bans" in src, name

    def test_uc_template_wires_classify_and_block_verdict(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        assert "classify_ban(" in src
        assert "DETECT_BLOCK_JS" in src  # block verdict source survives

    def test_uc_template_dead_threshold_removed(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        assert "BLOCK_RESET_THRESHOLD" not in src, (
            "the dead constant must be removed — the breaker replaces it"
        )

    def test_uc_template_keeps_wave91_forbidden_tokens_out(self):
        src = _template_src("undetected_chromedriver_scraper.py")
        for token in FORBIDDEN_UC_TOKENS:
            assert token not in src, token

    def test_templates_stay_syntactically_valid(self):
        for name in (
            "undetected_chromedriver_scraper.py",
            "requests_scraper.py",
            "http_navigation_scraper.py",
        ):
            ast.parse(_template_src(name))

    def test_requests_template_classifies_body_and_status(self):
        src = _template_src("requests_scraper.py")
        assert "classify_ban(" in src

    def test_nav_template_throttled_is_one_ban_event(self):
        src = _template_src("http_navigation_scraper.py")
        assert "classify_ban(" in src
        assert "throttled" in src
