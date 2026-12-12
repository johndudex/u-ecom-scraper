"""Shell execution tools for LangGraph agent nodes.

Provides ``run_bash`` for local commands and ``run_scraper`` for executing
generated scrapers.  Browser-based scrapers are dispatched to
browser_service via HTTP.  HTTP-based scrapers run locally as subprocesses.
"""

import json
import logging
import os
import re
import shlex
import subprocess
import time
from contextlib import contextmanager

import httpx
from langchain_core.tools import tool

from ..constants import SEED_STAGE_ABSENT_STAMP
from .browser_http import post_scrape_with_retry

logger = logging.getLogger(__name__)


def _ban_abort_token_from_content(content: str) -> str:
    """[wave-93 B5] Sentinel token for a ban-breaker abort, read from an
    output JSON string's ``metadata.banned_abort``.

    The scraper exits 2 cleanly with a partial artifact; this is what makes
    the exit VISIBLE to the tester LLM and (via its report) to the cascade's
    deterministic classifier — without it the run reads as a vague low-count
    FAIL and burns writer windows on code that is not wrong. Exception-safe:
    absent/malformed metadata yields "" (byte-identical tool result).
    """
    if not content:
        return ""
    try:
        data = json.loads(content)
        meta = (data.get("metadata") or {}) if isinstance(data, dict) else {}
        ba = meta.get("banned_abort") if isinstance(meta, dict) else None
        if not isinstance(ba, dict):
            return ""
        from agents.constants import ban_abort_token

        return ban_abort_token(
            int(ba.get("consecutive_bans") or 0),
            str(ba.get("last_url") or ""),
            last_status=int(ba.get("last_status") or 0),
        )
    except Exception:
        return ""


def _ban_abort_token_from_file(path: str) -> str:
    """[wave-93 B5] Same contract as ``_ban_abort_token_from_content`` for a
    locally-run draft's persisted output file (http lane). Never raises."""
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return _ban_abort_token_from_content(fh.read())
    except Exception:
        return ""

MAX_OUTPUT_CHARS = 10000
DEFAULT_TIMEOUT = 120

BROWSER_SERVICE_URL = os.environ.get(
    "BROWSER_SERVICE_URL", "http://browser_service:8001"
)
SCRAPER_HTTP_TIMEOUT = int(os.environ.get("SCRAPER_HTTP_TIMEOUT", "7200"))

# [job-81] Floor for browser-based scraper runs. Exported so the graph can
# derive the code_tester invocation window from the SAME constant — the
# tester's prompt mandates up to two blocking runs (discovery + sample), so
# its wall clock must be derived from this floor, not hand-tuned beside it.
BROWSER_RUN_TIMEOUT_FLOOR = int(os.environ.get("BROWSER_RUN_TIMEOUT_FLOOR", "600"))

# [wave-14 job-133] Floor for VERIFICATION-SCOPE browser runs: an explicit
# seed (--input/--urls) + --sample extracts from KNOWN URLs — no phase-1
# discovery walk — so the 600s discovery floor is dead weight. Job-133's
# writer burned a ~690s full-scope window on a 5-URL self-test; with the
# cheap floor the same self-test budgets ~180s and the honesty guard stops
# refusing runs that would actually fit the invoking agent's window.
VERIFICATION_RUN_TIMEOUT_FLOOR = int(
    os.environ.get("VERIFICATION_RUN_TIMEOUT_FLOOR", "180")
)

BROWSER_IMPORTS = {
    "seleniumbase",
    "undetected_chromedriver",
    "selenium",
    "playwright.sync_api",
    "playwright",
}


def _resolve_project_root(project_root: str | None = None) -> str:
    if project_root:
        return os.path.abspath(project_root)
    try:
        from django.conf import settings

        if hasattr(settings, "PROJECT_ROOT"):
            return str(settings.PROJECT_ROOT)
    except Exception:
        pass
    return os.getcwd()


def _get_browser_service_url() -> str:
    try:
        from django.conf import settings

        url = getattr(settings, "BROWSER_SERVICE_URL", "")
        if url:
            return url
    except Exception:
        pass
    return BROWSER_SERVICE_URL


def _probe_namespace_rename(cmd_args, output_name: str, output_content: str) -> str:
    """[wave-24 W24-2 hook 4] Zero-yield ``--discover-only`` artifacts must
    not occupy the ``output_*`` namespace downstream consumers glob.

    394: the probe's 0-URL output became the newest ``output_*.json`` and its
    zero rode into the verdict as a false HIGH. The deterministic probe
    already persists its own capture under ``probe_output_*`` (wave-22 C1);
    this extends the same namespace to the agent-tool persist path. Renames
    ONLY a provable zero: the run was invoked with ``--discover-only`` AND
    the artifact is tagged ``metadata.phase=discovery`` AND its measured
    yield is 0. Anything unparsable, untagged, or unmeasured is left alone —
    shape-based skipping is the consumer belt's job.
    """
    if "--discover-only" not in (cmd_args or []):
        return output_name
    try:
        data = json.loads(output_content)
    except (ValueError, TypeError):
        return output_name
    if not isinstance(data, dict):
        return output_name
    metadata = data.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("phase") != "discovery":
        return output_name
    coverage = metadata.get("discovery_coverage")
    yield_val = (
        coverage.get("discovered_urls")
        if isinstance(coverage, dict)
        else data.get("discovered_urls")
    )
    try:
        measured = int(yield_val)
    except (TypeError, ValueError):
        return output_name
    if measured > 0:
        return output_name
    logger.warning(
        "run_scraper: zero-yield --discover-only artifact %s parked in "
        "probe_output_ namespace (cannot outrank an earlier discovery pass)",
        output_name,
    )
    return "probe_" + output_name


def _scraper_needs_browser(scraper_path: str) -> bool:
    try:
        with open(scraper_path, encoding="utf-8") as fh:
            head = fh.read().lower()
        for imp in BROWSER_IMPORTS:
            if f"import {imp}" in head or f"from {imp}" in head:
                return True
    except Exception:
        pass
    return False


def _hygiene_input_seed(cmd_args: list, ws_dir: str, job_url: str) -> str:
    """[wave-14 job-133] Rewrite the seed file a run is about to consume with
    the shared full-host filter (``src/seed_urls.py``).

    The upstream writers (intake, FM sync, the re-run view) filter their own
    writes, but this is the LAST point before the subprocess reads the file —
    the belt that catches a writer this module's callers missed (e.g. the
    code-writer's navigation-derived seed, or a stale file left in the
    workspace by a previous job on the same slug). Returns a human-readable
    note for the log / tool result; "" when there was nothing to do.
    """
    seed_path = ""
    for _i, _arg in enumerate(cmd_args):
        if _arg == "--input" and _i + 1 < len(cmd_args):
            _val = cmd_args[_i + 1]
            seed_path = _val if os.path.isabs(_val) else os.path.join(ws_dir, _val)
            break
        if _arg == "--urls":
            # Bug C redirects this to --input when a sibling seed exists; if
            # it didn't, there is no seed file to filter.
            return ""
    if not seed_path:
        seed_path = os.path.join(ws_dir, "input_urls.json")
    if not seed_path or not os.path.isfile(seed_path):
        return ""
    try:
        import json

        from src.seed_urls import dropped_summary, filter_seed_payload

        with open(seed_path, encoding="utf-8") as _fh:
            payload = json.load(_fh)
        filtered, dropped = filter_seed_payload(payload, job_url)
        if not dropped:
            return ""
        with open(seed_path, "w", encoding="utf-8") as _fh:
            json.dump(filtered, _fh)
        _kept = (
            len(filtered.get("urls") or [])
            if isinstance(filtered, dict)
            else len(filtered)
        )
        return (
            f"seed hygiene: rewrote {os.path.basename(seed_path)} — "
            f"dropped {dropped_summary(dropped)}, kept {_kept}"
        )
    except Exception as exc:
        return f"seed hygiene skipped (unreadable seed file: {exc})"


def _format_result(result: dict) -> str:
    parts = []
    if result.get("stdout"):
        parts.append(result["stdout"])
    if result.get("stderr"):
        parts.append(result["stderr"])
    output = "\n".join(parts) if parts else "(no output)"

    # [QW-4] headroom.compress removed: it was a synchronous LLM call on the
    # agent's event path (P0 precondition for the async-cancellation refactor)
    # that re-phrased tool output non-deterministically. Deterministic
    # truncation only.
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n... (truncated)"
    if result.get("returncode", 0) != 0:
        output += f"\n[exit code: {result['returncode']}]"
    return output


def cross_workspace_paths(command: str, workspace_scope: str) -> list[str]:
    """Path tokens in ``command`` that reach OTHER jobs' workspaces.

    [wave-19 T1.8] 323/D2-twin: a tester ran free-form bash against the
    project root and globbed SEVEN other sites' workspaces, cross-
    contaminating its analysis with foreign artifacts. The filesystem tools
    honor ``workspace_scope``; this is the same contract for the widest read
    path, free-form bash.

    Flagged: ``workspace/<other-slug>``, ``workspace/*`` (touches unknown
    slugs), and ``workspace/..`` (escape). Clean: the job's own slug, any
    command that never mentions ``workspace/``. With NO scope set, nothing is
    ever flagged (ops/admin callers keep root access).
    """
    scope = (workspace_scope or "").strip()
    if not scope:
        return []
    bad: list[str] = []
    for token in re.findall(r"workspace/([^\s/\"';&|]+)", command or ""):
        if token != scope:
            bad.append(token)
    return bad


def _tester_listing_candidate(state: dict) -> tuple[str, str]:
    """[wave-32 E1b] The tester's ``SCRAPER_LISTING_URL`` injection candidate,
    F17-domain-guarded (mirrors run_execution's chain guard).

    [w6h W3 S2 R3/R4] If the graph armed ``tester_listing_fallback`` (the
    validated sample's own distinct same-domain src_url, stamped at a real
    salvage merge point), it outranks the chain primary for exactly ONE
    tester invocation — the seam that armed it consumes the override on the
    next exit, so a stale candidate can never outlive its evidence (job
    695: the chain primary was the harness-gated 404 while the sample had
    just extracted 5 rows from the corrected listing).

    Returns ``(candidate, drop_note)``. The candidate is [wave-61] the
    unified chain's primary for navigation/list_page jobs (see below); for
    the legacy branch it is the navigator's ``discovery.listing_url`` or —
    [rag-bone job 72] — the user's URL-shaped ``search_criteria``;
    [wave-58 1b, job 613] for a url_list job whose seeds
    are LISTING positions it is ``url_list_discovery_seed`` — a listing-seed
    url_list run IS a discovery run and the seed file drives nothing.
    '' when there is nothing to inject OR when the
    candidate sits off the job's registrable domain (F17 drops it at
    execution, so injecting it would test a listing execution can never use
    — 587's tester burned budget on exactly that). Multi-line criteria:
    the FIRST http(s) line — a mangled joined URL is a 404, not a listing
    (wave-40 T4). ``drop_note`` is ''
    unless a candidate was dropped; it becomes the run-scope note so the
    suppression is visible to the agent, not a silent side effect.

    [wave-61 R3 — pinned behavior change] navigation/list_page jobs resolve
    through the UNIFIED chain (``resolve_listing_candidate``: criteria →
    list_page job URL → promotion, demoted by the probe verdict) — the same
    candidate execution injects. The old promotion-first order let the
    tester bless a listing execution never seeded (job 653: 20/20 PASS on
    the promotion while execution starved on the PDP job URL). search_term
    and url_list keep the legacy branch below verbatim (T6c owns
    search_term; the url_list seed arm is wave-58-pinned).
    """
    # [w6h W3 S2] The armed override is pre-domain-guarded by construction
    # (the producer filters src_urls to the job's registrable domain), so it
    # short-circuits the chain outright — that is the entire point: the
    # chain primary IS the stale/gated candidate the evidence contradicts.
    _armed = str(state.get("tester_listing_fallback") or "").strip()
    if _armed:
        return _armed, ""
    if str(state.get("input_mode") or "") in ("navigation", "list_page"):
        try:
            from agents.nodes.run_execution import resolve_listing_candidate

            cand, _alt, _note = resolve_listing_candidate(state)
        except Exception:
            cand = ""
        # F17 already applied per-candidate inside the chain.
        return (cand or "").strip(), ""
    _nav = state.get("navigation_analysis") or {}
    _disc = (_nav.get("discovery") if isinstance(_nav, dict) else None) or {}
    cand = (_disc.get("listing_url") if isinstance(_disc, dict) else "") or ""
    if not cand:
        from src.seed_urls import first_criteria_url

        cand = first_criteria_url(state.get("search_criteria"))
    if not cand and str(state.get("input_mode") or "") == "url_list":
        try:
            from src.discovery_quality import url_list_discovery_seed

            cand = url_list_discovery_seed(
                state.get("input_urls"), state.get("url", ""))
        except Exception:
            cand = ""
    if not cand:
        return "", ""
    try:
        from agents.nodes.run_execution import _registrable_of

        _job_reg = _registrable_of(state.get("url", ""))
        _c_reg = _registrable_of(cand)
        if _job_reg and _c_reg and _c_reg != _job_reg:
            logger.warning(
                "run_scraper: F17 dropped cross-domain SCRAPER_LISTING_URL "
                "candidate %s (job domain %s)", cand[:70], _job_reg,
            )
            return "", (
                f"[run scope] DISCOVERY suppressed — SCRAPER_LISTING_URL "
                f"candidate {cand[:70]} is off the job's domain "
                f"({_job_reg}, F17)"
            )
    except Exception:
        pass
    return cand, ""


def get_shell_tools(
    project_root: str | None = None,
    allowed_dirs: list[str] | None = None,
    workspace_scope: str | None = None,
) -> list:
    cwd = _resolve_project_root(project_root)

    @tool
    def run_bash(command: str, timeout: int = DEFAULT_TIMEOUT) -> str:
        """Execute a shell command and return its output.

        The command runs inside the project root directory.  Both stdout and
        stderr are captured.  Output is truncated to 10 000 characters.

        Args:
            command: The shell command to execute.
            timeout: Maximum execution time in seconds (default 120).

        Returns:
            Combined stdout + stderr output, or an error message if the
            command times out or fails to execute.
        """
        logger.info("run_bash: %s", command[:200])
        if "pip install" in command or "pip3 install" in command:
            return ("Error: pip install is not allowed. All required packages are "
                    "pre-installed in the execution environment. Browser-based scrapers "
                    "run on browser_service which has Chrome, SeleniumBase, and Playwright. "
                    "Use run_scraper instead of run_bash for scraper execution.")
        # [wave-19 T1.8] This agent's reads are scoped to its OWN workspace.
        # Other jobs' artifacts are not evidence for this site (323/D2-twin:
        # a tester globbed 7 foreign workspaces and poisoned its analysis).
        _cross = cross_workspace_paths(command, workspace_scope or "")
        if _cross:
            return (
                f"Error: command touches other jobs' workspaces "
                f"({', '.join(_cross[:3])}). Stay inside workspace/{workspace_scope}/ — "
                "only THIS site's artifacts are evidence for THIS job."
            )
        try:
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
            )
            output = ""
            if result.stdout:
                output += result.stdout
            if result.stderr:
                output += ("\n" if output else "") + result.stderr

            if len(output) > MAX_OUTPUT_CHARS:
                output = output[:MAX_OUTPUT_CHARS] + f"\n... (truncated, {len(result.stdout or '') + len(result.stderr or '')} chars total)"

            if result.returncode != 0:
                output += f"\n[exit code: {result.returncode}]"

            return output or "(no output)"
        except subprocess.TimeoutExpired:
            return f"Command timed out after {timeout}s"
        except Exception as e:
            return f"Error executing command: {e}"

    @tool
    def run_scraper(
        scraper_path: str,
        cli_args: str = "",
        timeout: int = 300,
        extra_args: list | None = None,
    ) -> str:
        """Run a generated scraper and return its output.

        Automatically detects whether the scraper needs a browser (Playwright,
        SeleniumBase, etc.).  Browser-based scrapers are dispatched to
        browser_service which has Chrome + Xvfb.  HTTP-based scrapers run
        locally.

        Args:
            scraper_path: Path to the scraper Python file.
            cli_args: Additional CLI arguments as a string (e.g. "--sample --limit 5").
            timeout: Maximum execution time in seconds (default 300).
            extra_args: Internal — do not use.  Alias for ``cli_args`` accepted as a
                list.  Some LLM providers emit ``extra_args`` instead of ``cli_args``.
        """
        full_path = scraper_path if os.path.isabs(scraper_path) else os.path.join(cwd, scraper_path)
        # Respect the SCRAPER_EXECUTION_MODE feature flag (same switch as
        # run_execution) so the testing path and the final execution path can
        # never disagree on routing:
        #   "force_scrape" — always /scrape (rollback lane)
        #   "force_http"   — always in-process (forces the new HTTP model)
        #   "auto" (default) — sniff the scraper imports (unchanged behavior)
        try:
            from django.conf import settings

            exec_mode = getattr(settings, "SCRAPER_EXECUTION_MODE", "auto")
        except Exception:
            exec_mode = "auto"
        if exec_mode == "force_scrape":
            needs_browser = True
        elif exec_mode == "force_http":
            needs_browser = False
        else:
            needs_browser = _scraper_needs_browser(full_path)

        # Parse the CLI args EARLY: the verification-scope check below and the
        # Bug C guard both need them, and the floor depends on the scope.
        # (Previously parsed after the floor/guard blocks — the floor could
        # not know what kind of run it was flooring.)
        if extra_args and not cli_args:
            logger.info("run_scraper: remapping extra_args=%s → cli_args", extra_args)
            cmd_args = list(extra_args)
        else:
            cmd_args = shlex.split(cli_args) if cli_args else []

        # [wave-14 job-133] VERIFICATION SCOPE: an explicit seed (--input /
        # --urls) plus --sample means "extract from THESE known URLs" — no
        # phase-1 discovery walk. Job-133's writer self-test (--input 5 URLs,
        # --sample) was floored to the full 600s discovery budget and then
        # refused by the honesty guard (690s needed > window). Seed-scoped
        # runs get the cheap floor; discovery runs keep 600s.
        _verification_scope = "--sample" in cmd_args and (
            "--input" in cmd_args or "--urls" in cmd_args
        )

        # [wave-58 1b / job 613] Listing-seed candidacy is decided EARLY: a
        # url_list job whose seeds are LISTING positions is a DISCOVERY run
        # even at --sample scope — the seed file drives nothing — so it keeps
        # the 600s browser floor (a two-phase walk cannot fit the 180s
        # verification floor; job 312's SIGKILL-mid-phase class) and its
        # injection arm outranks the verification suppression below.
        _listing_ts, _f17_note = "", ""
        _listing_seeded = False
        try:
            from agents.tools.context import get_state as _get_state_early

            _ts_early = _get_state_early() or {}
            _listing_ts, _f17_note = _tester_listing_candidate(_ts_early)
            _listing_seeded = bool(_listing_ts) and str(
                _ts_early.get("input_mode") or ""
            ) == "url_list"
        except Exception:
            _listing_ts, _f17_note, _listing_seeded = "", "", False

        # Floor the timeout for browser-based scrapers. code_tester's LLM often
        # passes a tight timeout, but two-phase drafts run discovery AND sample
        # extraction in ONE process — pillowtalk: 124s discovery (5 pages) +
        # 5 PDP samples blew the old 240s floor, SIGKILL mid-phase (exit -1)
        # and a false strategy cascade (job 312; same class as lw.com's
        # ~160s-only-sample run that set the old floor). 600s covers a full
        # multi-page walk + samples with headroom; /scrape accepts up to 7200s
        # and the httpx margin (+60s) scales with it. The runner does NOT retry
        # timeouts, so the worst case is one bounded 660s wait. HTTP unaffected.
        _run_floor = (
            VERIFICATION_RUN_TIMEOUT_FLOOR
            if (_verification_scope and not _listing_seeded)
            else BROWSER_RUN_TIMEOUT_FLOOR
        )
        if needs_browser and timeout < _run_floor:
            logger.info(
                "run_scraper: flooring browser timeout %ds → %ds%s",
                timeout, _run_floor,
                " (verification scope)" if _verification_scope else "",
            )
            timeout = _run_floor

        # [job-81 N-B] Honesty guard: a blocking browser run that CANNOT finish
        # inside the invoking agent's remaining wall clock must not be launched
        # — job 81's tester launched a 600s-floored run with 370s of window
        # left, the invocation was abandoned mid-flight, and the run's result
        # was lost with it. Skip with an explicit marker the agent can report
        # truthfully (phases_tested=false) instead of a silent loss. No
        # deadline known (e.g. run_execution) → guard stays dormant.
        if needs_browser:
            try:
                from agents.tools.context import get_tool_deadline

                _deadline = get_tool_deadline()
            except Exception:
                _deadline = None
            if _deadline is not None:
                _remaining = _deadline - time.time()
                if _remaining < timeout + 90:  # run + httpx margin + staging
                    logger.warning(
                        "run_scraper: SKIPPING browser run — needs ~%ds but only "
                        "~%ds left before the agent wall clock (%.0fs)",
                        timeout, max(int(_remaining), 0), _remaining,
                    )
                    return (
                        f"SKIPPED: insufficient wall clock — this browser run "
                        f"needs ~{timeout}s but only ~{max(int(_remaining), 0)}s "
                        f"remain before the agent invocation's hard timeout. The "
                        f"phase was NOT tested. Do not retry it in this "
                        f"invocation; record honestly in the report which phases "
                        f"ran and which were skipped."
                        + (
                            " If you only need to verify extraction against "
                            "known URLs, a verification-scope run "
                            "(--input input_urls.json --sample) is budgeted "
                            f"at ~{VERIFICATION_RUN_TIMEOUT_FLOOR}s and may fit."
                            if not (_verification_scope or _listing_seeded)
                            else ""
                        )
                    )

        # Write a heartbeat SessionLog entry so the watchdog sees activity
        # during long scraper runs (UC Chrome + residential proxy can take 5+ min)
        _scrape_job_id = 0  # hoisted: also sent in the /scrape payload
        try:
            from agents.tools.context import get_state
            tool_state = get_state()
            job_id = (tool_state or {}).get("job_id", 0)
            _scrape_job_id = int(job_id or 0)
            if job_id:
                from scraper.models import SessionLog

                from agents.graph import _session_seq_alloc

                with _session_seq_alloc(job_id) as alloc:
                    SessionLog.objects.create(
                        job_id=job_id,
                        role=SessionLog.ROLE_SYSTEM,
                        agent="code-tester",
                        content=f"[RUN_SCRAPER] Starting: {scraper_path} {cli_args}",
                        seq=alloc(),
                    )
        except Exception:
            pass

        # Bug C guard (deterministic): if the caller passed --urls <single_url>
        # (the 1-item trap — always extracts exactly 1, fails the ≥3 ground-truth
        # gate, causes a false cascade), AND input_urls.json exists alongside the
        # scraper, redirect to --input input_urls.json so the test covers the
        # full sample set. The LLM code_tester ignores prompt-level prohibitions;
        # this guard is at the tool level so it CANNOT be bypassed.
        if "--urls" in cmd_args:
            _ws_dir = os.path.dirname(full_path)
            _iu = os.path.join(_ws_dir, "input_urls.json")
            if os.path.isfile(_iu):
                # Replace --urls <url> with --input input_urls.json
                _idx = cmd_args.index("--urls")
                # Remove --urls + its value (next arg if not a flag)
                cmd_args.pop(_idx)
                if _idx < len(cmd_args) and not cmd_args[_idx].startswith("--"):
                    cmd_args.pop(_idx)
                cmd_args.extend(["--input", "input_urls.json"])
                logger.info(
                    "run_scraper: Bug C guard — redirected --urls <single> to "
                    "--input input_urls.json (prevents the 1-item trap)"
                )

        # Job identity fetched ONCE — the seed hygiene and the discovery
        # injection below both read tool state.
        _ts: dict = {}
        try:
            from agents.tools.context import get_state

            _ts = get_state() or {}
        except Exception:
            _ts = {}

        # [wave-14 job-133] SEED HYGIENE (belt): the seed file this run is
        # about to consume is filtered with the same shared full-host rule as
        # intake — no matter which surface wrote it (intake, FM sync, the
        # re-run view, the writer's navigation-derived list, or a previous
        # job's leftovers), a poison link cannot reach the subprocess. Runs
        # BEFORE the extra_files staging in the browser branch, so the copy
        # browser_service receives is the filtered one.
        # [wave-93.4 A4] Honesty-stamp slots for the seed-staging arms below
        # (A1 url_list heal, A3 /tmp-seed normalization) — appended beside
        # _seed_note in both result assemblies. Kept OUTSIDE the hygiene
        # block: the hygiene call below stays byte-identical to HEAD (the
        # reorder was rejected by critique — hygiene never runs over the D3
        # materialization).
        _seed_stage_note = ""
        _seed_arg_note = ""
        _seed_note = ""
        if "--input" in cmd_args or "--urls" in cmd_args:
            _seed_note = _hygiene_input_seed(
                cmd_args,
                os.path.dirname(full_path),
                str(_ts.get("url") or ""),
            )
            if _seed_note:
                logger.info("run_scraper: %s", _seed_note)

        # [wave-93.2 D3] SEED MATERIALIZATION (navigation/list_page): the
        # tester's phase recipe prescribes `--input input_urls.json`, but for
        # a list_page job with an empty Site.input_urls NOTHING writes that
        # file (the intake FM fallback is url_list-only; setup_workspace
        # writes only when input_urls is non-empty; the writer's nav-derived
        # seed needs nav item links) — so the draft hit its graceful no-seed
        # gate and exited 0 with 0 URLs: the silent no-op the prod yeti run
        # died on. Materialize the seed here, deterministically, from the
        # SAME source of truth execution stages (the F17-guarded listing
        # candidate; a list_page job's own URL). search_term is deliberately
        # excluded (query-owned, seedless by design).
        try:
            _d3_mode = str(_ts.get("input_mode") or "")
            if "--input" in cmd_args:
                if _d3_mode in ("navigation", "list_page"):
                    _d3_idx = cmd_args.index("--input")
                    _d3_val = (
                        cmd_args[_d3_idx + 1]
                        if _d3_idx + 1 < len(cmd_args) else ""
                    )
                    _d3_ws = os.path.dirname(full_path)
                    _d3_seed = os.path.join(_d3_ws, "input_urls.json")
                    if (
                        _d3_val
                        and os.path.basename(_d3_val.strip()) == "input_urls.json"
                        and not os.path.isfile(_d3_seed)
                    ):
                        _d3_listing = str(_listing_ts or _ts.get("url") or "").strip()
                        if _d3_listing:
                            with open(_d3_seed, "w", encoding="utf-8") as _d3_fh:
                                json.dump({"urls": [_d3_listing]}, _d3_fh)
                            logger.info(
                                "run_scraper: D3 seed materialization — %s had no "
                                "input_urls.json; staged the listing candidate as "
                                "the seed (%s mode)",
                                _d3_ws, _d3_mode,
                            )
                elif _d3_mode == "url_list":
                    # [wave-93.4 A1] url_list sibling of D3 (prod 2579 cycles
                    # 3-4): the tester lane never healed the payload seed, so
                    # a missing/stale workspace input_urls.json crashed the
                    # draft (FileNotFoundError) or measured a foreign file.
                    # Execution heals this exact file (_stage_extra_files →
                    # _heal_url_list_seed, run_execution.py) — the tester now
                    # heals it from the SAME source of truth (state
                    # input_urls), REUSED verbatim: url_list-only gate, A4
                    # filter with unfiltered raw fallback (execution parity,
                    # wave-56b 592 lesson), overwrite-with-payload,
                    # no-guess-when-empty. search_term falls into neither arm
                    # (seedless by design); _listing_ts is NOT consulted here
                    # (it is the LISTING-shaped candidate behind
                    # SCRAPER_LISTING_URL, a different contract).
                    from agents.nodes.run_execution import _heal_url_list_seed

                    _d3_payload = _ts.get("input_urls")
                    _heal_url_list_seed(
                        full_path, _d3_mode, _d3_payload,
                        job_url=str(_ts.get("url") or ""),
                    )
                    _d3_staged = os.path.join(
                        os.path.dirname(full_path), "input_urls.json")
                    if os.path.isfile(_d3_staged) and any(
                        str(u or "").strip() for u in (_d3_payload or [])
                    ):
                        try:
                            with open(_d3_staged, encoding="utf-8") as _d3_fh:
                                _d3_n = len(
                                    json.load(_d3_fh).get("urls") or [])
                            _seed_stage_note = (
                                f"[seed staged] input_urls.json healed from "
                                f"the url_list payload ({_d3_n} urls)"
                            )
                        except Exception:
                            _seed_stage_note = (
                                "[seed staged] input_urls.json healed from "
                                "the url_list payload"
                            )
                    elif not os.path.isfile(_d3_staged):
                        # [wave-93.4 A4] Honesty stamp — the P1 harness class
                        # keys on the SEED_STAGE_ABSENT_STAMP prefix. Token-
                        # collision note [w934 master BUILDER NOTES 9]: this
                        # wording contains "empty", which site_history's
                        # _NON_WALL_ISSUE_TOKENS also carries. Effect is
                        # benign-to-CORRECT (a harness-absent row demoted from
                        # wall evidence is the desired direction); no behavior
                        # change — do not "fix" by rewording.
                        _seed_stage_note = (
                            f"{SEED_STAGE_ABSENT_STAMP} — no input_urls.json "
                            "could be staged (empty url_list payload, or the "
                            "heal's write failed); the run started with NO "
                            "seed (row scope still judged)"
                        )
        except Exception as _d3_exc:
            logger.warning("run_scraper: D3 seed materialization skipped: %s", _d3_exc)

        # [wave-73 fix-2 → wave-93.2 D3] Seed-arg normalization, now LANE-AWARE.
        # Local lane (cwd = project root): a relative seed resolves wrong, so it
        # is absolutized when the sibling exists (the wave-73 fix, unchanged —
        # the draft may run with a CWD that is not the scraper dir).
        # Browser lane: browser_service has NO workspace mount (an EMPTY
        # /app/workspace dir is baked by its Dockerfile), so the wave-73
        # worker-absolute /app/workspace/... path can NEVER resolve in the
        # subprocess — the prod yeti arg came through exactly that shape. The
        # staged sibling (extra_files → run_dir/<basename>) IS the browser
        # lane's seed: hand the draft the BARE filename so the template's
        # os.path.join(SCRIPT_DIR, ...) hits it. An absolute workspace path the
        # caller passed is normalized the same way; a URL value is untouched.
        _scraper_dir = os.path.dirname(full_path) or cwd
        for _i, _arg in enumerate(cmd_args):
            if _arg == "--input" and _i + 1 < len(cmd_args):
                _val = cmd_args[_i + 1]
                if "://" not in _val:
                    if needs_browser:
                        _seed_abs = (
                            _val if os.path.isabs(_val)
                            else os.path.join(_scraper_dir, _val)
                        )
                        if os.path.isfile(_seed_abs):
                            cmd_args[_i + 1] = os.path.basename(_seed_abs)
                        elif os.path.isfile(
                            os.path.join(_scraper_dir, "input_urls.json")
                        ):
                            # [wave-93.4 A3] prod-2579 cycle 4: the arg names
                            # a file browser_service can never see (outside
                            # the workspace / already reaped). The staged
                            # sibling IS this lane's seed — point the run at
                            # it and SAY so. Runs AFTER the D3 block, so the
                            # decision reads the freshest state. The local
                            # lane's absolutization branch below is untouched
                            # (its subprocess CAN resolve absolute paths).
                            _seed_arg_note = (
                                f"[seed staged] --input {_val!r} names no "
                                f"stageable file — normalized to the staged "
                                f"input_urls.json"
                            )
                            cmd_args[_i + 1] = "input_urls.json"
                    elif (
                        not os.path.isabs(_val)
                        and os.path.isfile(os.path.join(_scraper_dir, _val))
                    ):
                        cmd_args[_i + 1] = os.path.abspath(
                            os.path.join(_scraper_dir, _val))
                break

        # Discovery env overrides — computed ONCE for BOTH paths. (Previously
        # this block lived inside `if needs_browser:`, so the HTTP/local branch
        # below referenced an unassigned `env_overrides` → UnboundLocalError on
        # every http_requests/internal_api run — the known env_overrides bug.)
        env_overrides = None
        try:
            from agents.tools.context import is_anti_bot_detected

            # [wave-91] The uc transport arm comes FIRST: a uc-proven identity
            # stages UC mode (the UC template consumes the staged relay port),
            # never the cloak patch — the SAME flavor rule execution uses
            # (run_execution._stealth_browser_flavor). Without this arm the
            # anti-bot flag below (armed by the uc rung via the widened
            # STEALTH_METHOD_PREFIXES) would stage cloak over the uc draft.
            try:
                from agents.nodes.run_execution import _stealth_browser_flavor

                if _stealth_browser_flavor(_ts) == "uc":
                    env_overrides = {"STEALTH_BROWSER": "uc"}
                    logger.info("run_scraper: uc transport → STEALTH_BROWSER=uc")
            except Exception:
                pass
            if is_anti_bot_detected() and not (env_overrides or {}).get(
                "STEALTH_BROWSER"
            ):
                env_overrides = {"STEALTH_BROWSER": "cloak"}
                logger.info("run_scraper: anti-bot detected → STEALTH_BROWSER=cloak")
            # [wave-17 S4/S14] LISTING/recipe evidence — the same identity
            # staging run_execution does, for the tester's runs. Without this
            # the test run faces the listing unstealthed at "none" even when
            # the listing probe proved only a stealth browser rung opens it
            # (the prod-289 shape: PDP direct_http, listing browser-only).
            _sa = _ts.get("scraper_analysis") or {}
            _recipe = (
                _sa.get("access_recipe") if isinstance(_sa, dict) else None
            ) or {}
            if str(_recipe.get("stealth") or "") == "cloak" and not (
                env_overrides or {}
            ).get("STEALTH_BROWSER"):
                env_overrides = dict(env_overrides or {})
                env_overrides["STEALTH_BROWSER"] = "cloak"
                logger.info(
                    "run_scraper: access_recipe.stealth=cloak → STEALTH_BROWSER=cloak"
                )
            _rtier = str(_recipe.get("proxy_tier") or "")
            if _rtier in ("residential", "datacenter"):
                env_overrides = dict(env_overrides or {})
                env_overrides["SCRAPER_PROXY_TIER"] = _rtier
                logger.info(
                    "run_scraper: access_recipe tier %s → SCRAPER_PROXY_TIER=%s",
                    _rtier, _rtier,
                )
            # [wave-17 S17] The LISTING's measured tier for the tester's
            # Phase-1 runs — discovery faces the listing URL, whose working
            # identity can differ from the PDP's (crocs: residential vs
            # datacenter). Same-tier is not staged (template falls back to
            # SCRAPER_PROXY_TIER).
            _dtier = str(_recipe.get("discovery_proxy_tier") or "")
            if _dtier in ("residential", "datacenter") and _dtier != _rtier:
                env_overrides = dict(env_overrides or {})
                env_overrides["SCRAPER_DISCOVERY_PROXY_TIER"] = _dtier
                logger.info(
                    "run_scraper: access_recipe discovery tier %s → "
                    "SCRAPER_DISCOVERY_PROXY_TIER=%s",
                    _dtier, _dtier,
                )
            # [wave-66] Tester parity for the fingerprint tier's proxy exit:
            # the test run stages the SAME exit execution will. The shared
            # helper (run_execution._staged_fingerprint_exit_env) owns the
            # per-phase recipe read + the omit-when-unset / kill-switch
            # deferral MUSTs. Lazy import — run_execution imports this module's
            # siblings, so a module-level import would close a cycle.
            try:
                from agents.nodes.run_execution import (
                    _staged_fingerprint_exit_env,
                )

                _fp_exit_env = _staged_fingerprint_exit_env(_ts)
                if _fp_exit_env:
                    env_overrides = dict(env_overrides or {})
                    env_overrides.update(_fp_exit_env)
                    logger.info(
                        "run_scraper: recipe fingerprint exit %s → "
                        "SCRAPER_FINGERPRINT_TIER_EXIT=%s",
                        _fp_exit_env["SCRAPER_FINGERPRINT_TIER_EXIT"],
                        _fp_exit_env["SCRAPER_FINGERPRINT_TIER_EXIT"],
                    )
            except Exception:
                pass
            # [wave-15 3.5] Tester parity: the test run stages the SAME proxy
            # tier execution will, so a draft whose items only arrive on a
            # proxied tier is tested under that identity — not passed on a
            # lucky direct-IP window that execution then loses.
            from agents.tools.context import get_probe_method

            _pm = str(get_probe_method() or "")
            for _tier in ("residential", "datacenter"):
                if _pm.endswith(f"_{_tier}") and not (env_overrides or {}).get(
                    "SCRAPER_PROXY_TIER"
                ):
                    env_overrides = dict(env_overrides or {})
                    env_overrides["SCRAPER_PROXY_TIER"] = _tier
                    logger.info(
                        "run_scraper: probe method %s → SCRAPER_PROXY_TIER=%s",
                        _pm, _tier,
                    )
                    break
        except Exception:
            pass
        # DETERMINISTIC DISCOVERY: inject SCRAPER_LISTING_URL so the scraper's
        # main() env-var gate triggers Phase 1 discovery even during code_tester's
        # run (not just run_execution). Without this, code_tester falls into the
        # seed-file path (input_urls.json) → 1-5 items → route_after_testing
        # fails → cascade. The env var bypasses argparse stripping entirely.
        #
        # [wave-14 job-133] The injection is SCOPE-AWARE: a verification-scope
        # run (explicit seed + --sample) must stay a seed verification —
        # injecting a listing URL silently converts it into a full discovery
        # walk, which is exactly how job-133's 5-URL self-test became a ~690s
        # discovery charge. And whichever scope wins is REPORTED to the agent
        # in the tool result instead of being an invisible side effect.
        _scope_note = ""
        try:
            # [wave-32 E1b] the candidate is F17-domain-guarded — a cross-host
            # listing (587's loveamika-on-marimekko shape) must not reach the
            # tester's env when execution's F17 would drop it anyway.
            # ([wave-58 1b] computed early above so the floor could see it;
            # this arm ORDER is the fix: the listing-seed injection outranks
            # the verification suppression.)
            if _listing_seeded:
                env_overrides = dict(env_overrides or {})
                env_overrides["SCRAPER_LISTING_URL"] = _listing_ts
                _scope_note = (
                    "[run scope] DISCOVERY — the seeds are LISTING pages; "
                    f"SCRAPER_LISTING_URL injected → {_listing_ts}"
                )
            elif _verification_scope:
                _scope_note = (
                    "[run scope] VERIFICATION — the seed file drives this run; "
                    "SCRAPER_LISTING_URL discovery injection suppressed"
                )
            elif _f17_note and _ts.get("input_mode") in ("navigation", "list_page", "search_term"):
                _scope_note = _f17_note
            elif _listing_ts and _ts.get("input_mode") in ("navigation", "list_page", "search_term"):
                env_overrides = dict(env_overrides or {})
                env_overrides["SCRAPER_LISTING_URL"] = _listing_ts
                _scope_note = (
                    f"[run scope] DISCOVERY — SCRAPER_LISTING_URL injected → {_listing_ts}"
                )
        except Exception:
            pass
        if _scope_note:
            logger.info("run_scraper: %s", _scope_note)

        if needs_browser:
            logger.info("run_scraper: browser-based, dispatching to browser_service: %s", scraper_path)
            try:
                service_url = _get_browser_service_url()
                # Stateless /scrape: send the scraper SOURCE (not a path). Read
                # the local file the caller built (workspace/{slug}/scraper_draft.py).
                try:
                    with open(full_path, encoding="utf-8", errors="replace") as _f:
                        _source = _f.read()
                except OSError as exc:
                    return f"Error: could not read scraper source {full_path}: {exc}"
                # Read sibling files (input_urls.json, discovery_config.json) for staging
                _extra = {}
                _ws_dir = os.path.dirname(full_path)
                for _sf in ("input_urls.json", "discovery_config.json"):
                    _sp = os.path.join(_ws_dir, _sf)
                    if os.path.isfile(_sp):
                        try:
                            with open(_sp, encoding="utf-8", errors="replace") as _fh:
                                _extra[_sf] = _fh.read()
                        except OSError:
                            pass
                # [wave-93.4 A3b] Ship the seed the FINAL args name, whatever
                # it is called — normalization already made the arg
                # workspace-relative (or the caller named an existing sibling
                # like seeds2.json); without this the container run_dir
                # (browser_service has no workspace mount) can never resolve
                # it. Read-only, basename-only, never raises.
                try:
                    _ii = cmd_args.index("--input")
                    _iv = str(cmd_args[_ii + 1]).strip()
                    if _iv and "://" not in _iv and _iv not in _extra:
                        _ivp = os.path.join(_ws_dir, os.path.basename(_iv))
                        if os.path.isfile(_ivp):
                            with open(
                                _ivp, encoding="utf-8", errors="replace"
                            ) as _ifh:
                                _extra[os.path.basename(_iv)] = _ifh.read()
                except (ValueError, IndexError, OSError):
                    pass
                # W8: bounded retry on 429/502/503/504 + transport errors — a
                # bare raise_for_status() turned browser-service backpressure
                # into an opaque HTTPStatusError mid-test.
                with _dispatch_alive(timeout + 60):
                    _res = post_scrape_with_retry(
                        f"{service_url}/scrape",
                        {
                            "scraper_source": _source,
                            "scraper_name": os.path.basename(full_path),
                            "extra_files": _extra,
                            "args": cmd_args,
                            "timeout": timeout,
                            "env_overrides": env_overrides,
                            # [wave-33 C3] short probe — no crash-retry ladder
                            # (graph.py:7295 precedent); containment is C2/C3.
                            "max_retries": 1,
                            # [wave-14 job-133] Correlate browser_service-side
                            # run dirs/logs with the DB job (rid registry,
                            # orphan cleanup). Old peers ignore unknown fields.
                            "job_id": _scrape_job_id,
                        },
                        timeout=timeout + 60,
                    )
                # W8 migration: _res is a ScrapeResult (browser_http), not an
                # httpx.Response — .status_code here raised AttributeError on
                # EVERY browser-strategy dispatch (sephora job 51: scraper never
                # executed, CRASH verdict). error_class is the 404 bucket.
                if _res.error_class == "not_found":
                    return "Scraper rejected by browser_service (source invalid)"
                # [wave-16 B3] The gateway named an infra class on its 502/503
                # body (or was unreachable after the full ladder). Tell the
                # agent EXACTLY that, so the report blames infrastructure —
                # not the strategy (a switch against a dead gateway lies) and
                # not the code (a rewrite cannot fix a downed service).
                if _res.unavailable:
                    return (
                        "BROWSER_SERVICE_UNAVAILABLE: the browser-service "
                        "gateway itself cannot serve this run "
                        f"({_res.error or _res.error_class}). This is an "
                        "infrastructure outage, NOT a site or scraper problem "
                        "— do not strategy-switch and do not rewrite the "
                        "scraper; record the phase as not testable due to the "
                        "outage."
                    )
                if not _res.ok:
                    return (
                        f"Scraper run failed ({_res.error_class}): {_res.error}"
                        + (" — transient, safe to re-run" if _res.transient else "")
                    )
                result = _res.data
                # browser_service returns output CONTENT (no shared FS). Persist
                # it to the local workspace so downstream (route_after_testing
                # ground-truth, which reads workspace/{slug}/output_*.json) works.
                _output_content = result.get("output_content") or ""
                _output_name = result.get("output_name") or ""
                if _output_content and _output_name:
                    # [wave-24 W24-2 hook 4] a zero-yield --discover-only
                    # probe artifact never occupies the output_* namespace.
                    _output_name = _probe_namespace_rename(
                        cmd_args, _output_name, _output_content
                    )
                    _scraper_dir = os.path.dirname(full_path) or cwd
                    _local_output = os.path.join(_scraper_dir, _output_name)
                    try:
                        os.makedirs(_scraper_dir, exist_ok=True)
                        with open(_local_output, "w", encoding="utf-8") as _of:
                            _of.write(_output_content)
                        result["output_file"] = _local_output
                    except OSError as exc:
                        logger.warning("run_scraper: could not persist output locally: %s", exc)
                    # [A3] normalize formatted price strings ("$17.00") to
                    # numerics at persist time, same as run_execution — the
                    # tester's WRONG_VALUE pass and the deterministic checker
                    # then agree on every output they both read.
                    try:
                        from agents.nodes.run_execution import normalize_output_prices

                        _norm = normalize_output_prices(_local_output)
                        if _norm:
                            logger.info(
                                "run_scraper: normalized %d price string(s) to "
                                "numeric in %s", _norm, _output_name,
                            )
                    except Exception as _norm_exc:
                        logger.debug("run_scraper: price normalize skipped: %s", _norm_exc)
                output = _format_result(result)
                output += f"\n[ran on browser_service, duration: {result.get('duration', '?')}s]"
                if result.get("output_file"):
                    output += f"\n[output_file: {result['output_file']}]"
                if _scope_note:
                    output += f"\n{_scope_note}"
                if _seed_note:
                    output += f"\n[{_seed_note}]"
                # [wave-93.4 A4] Seed-staging honesty stamps (A1 heal, A3
                # normalization) — the absent wording is P1's harness-class
                # key (SEED_STAGE_ABSENT_STAMP prefix).
                if _seed_stage_note:
                    output += f"\n{_seed_stage_note}"
                if _seed_arg_note:
                    output += f"\n{_seed_arg_note}"
                # [wave-93 B5] The draft aborted its own crawl after N
                # consecutive bans (clean exit 2 + partial artifact). Surface
                # the sentinel so the tester's report can carry it and the
                # cascade's classifier sees a strategy verdict, not a code bug.
                _ban_token = _ban_abort_token_from_content(_output_content)
                if _ban_token:
                    output += f"\n{_ban_token}"
                return output
            except httpx.ConnectError:
                return f"Error: browser_service ({_get_browser_service_url()}) is unreachable"
            except httpx.TimeoutException:
                return f"Scraper timed out after {timeout + 60}s on browser_service"
            except Exception as exc:
                logger.error("run_scraper: browser_service dispatch failed: %s", exc)
                return f"Error dispatching to browser_service: {exc}"
        else:
            logger.info("run_scraper: http-based, running locally: %s", scraper_path)
            try:
                cmd = ["python3", full_path] + cmd_args
                # Inherit env + inject discovery env vars (same as browser path).
                # [wave-55 C1] Pin the import path like the browser lane does
                # (scraper_runner env, the job-317 lesson): PYTHONSAFEPATH kills
                # the script-dir auto-prepend and PYTHONPATH re-adds exactly what
                # drafts legitimately need — PROJECT_ROOT first, so ``src.*``
                # resolves the pipeline package and not a workspace-local shadow
                # sitting next to the draft. The browser lane already ran this
                # way; without it the two lanes disagreed on the same draft
                # (1215: 3 tester crashes, then a delivery from the writer's run).
                _run_dir = os.path.dirname(full_path) or cwd
                _run_env = dict(os.environ)
                _run_env["PYTHONSAFEPATH"] = "1"
                _run_env["PYTHONPATH"] = os.pathsep.join(
                    p for p in (
                        cwd,
                        _run_dir,
                        os.environ.get("PYTHONPATH", ""),
                    ) if p
                )
                _run_env.update(env_overrides or {})
                _run_start = time.time()
                with _dispatch_alive(timeout):
                    result = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        cwd=cwd,
                        env=_run_env,
                    )
                _out = _format_result({
                    "returncode": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                })
                # [wave-25 T2] Mirror the browser_service branch: normalize
                # formatted price strings in the output the scraper just wrote
                # next to itself (local FS — no persist step needed), so the
                # tester's read and the [A3] persist-time pass agree regardless
                # of strategy. Stale outputs are excluded by the mtime floor.
                _out_path, _norm_n = _normalize_local_output(
                    cwd, mtime_floor=_run_start
                )
                if _out_path:
                    _out += f"\n[output_file: {_out_path}]"
                    if _norm_n:
                        _out += (
                            f"\n[normalized {_norm_n} price string(s) to numeric "
                            "in the output]"
                        )
                if _scope_note:
                    _out += f"\n{_scope_note}"
                if _seed_note:
                    _out += f"\n[{_seed_note}]"
                # [wave-93.4 A4] Local-lane mirror of the seed-staging stamps
                # (parity with the browser-lane result assembly).
                if _seed_stage_note:
                    _out += f"\n{_seed_stage_note}"
                if _seed_arg_note:
                    _out += f"\n{_seed_arg_note}"
                # [wave-93 B5] Ban-breaker abort on the local lane: same
                # sentinel surface as the browser lane, read from the output
                # file the draft just wrote next to itself.
                _ban_token = _ban_abort_token_from_file(_out_path)
                if _ban_token:
                    _out += f"\n{_ban_token}"
                return _out
            except subprocess.TimeoutExpired as exc:
                # [wave-73 fix-3] The captured output IS the hang forensics —
                # Row 92 (revolve 1794) burned three writer windows with zero
                # stderr on disk because this handler dropped what
                # subprocess.run had already captured. Attach the tails.
                out_tail = (getattr(exc, "stdout", None) or "").strip()
                err_tail = (getattr(exc, "stderr", None) or "").strip()
                msg = f"Scraper timed out after {timeout}s"
                if out_tail:
                    msg += f"\n[stdout tail] {out_tail[-2000:]}"
                if err_tail:
                    msg += f"\n[stderr tail] {err_tail[-2000:]}"
                return msg
            except Exception as exc:
                return f"Error running scraper: {exc}"

    return [run_bash, run_scraper]


def _normalize_local_output(
    directory: str, mtime_floor: float | None = None
) -> tuple[str, int]:
    """[wave-25 T2] Normalize price strings in the output a locally-run scraper
    just wrote next to itself.

    The browser_service branch persists + normalizes the output before the
    agent ever sees it ([A3]); the local http branch skipped both, so the
    tester read raw ``"$17.00"`` strings, flagged WRONG_TYPE, and the writer
    burned a fix cycle converting prices the harness converts for free at
    persist time. Returns ``(output_path, rewritten_count)`` — ``("", 0)``
    when no fresh (mtime >= floor) output exists. Never raises.
    """
    try:
        from agents.nodes.run_execution import (
            _find_newest_output,
            normalize_output_prices,
        )

        path = _find_newest_output(directory, mtime_floor=mtime_floor)
        if not path:
            return "", 0
        return path, normalize_output_prices(path)
    except Exception as exc:
        logger.debug("run_scraper: local output normalize skipped: %s", exc)
        return "", 0


@contextmanager
def _dispatch_alive(timeout: int | None = None):
    """[jobs 79/80] ``[EXEC-ALIVE]`` heartbeat across run_scraper's blocking
    dispatch (browser_service POST / local subprocess).

    The pre-dispatch ``[RUN_SCRAPER] Starting`` row STARTS the watchdog's
    30-min silence clock — a 10-min browser run behind an otherwise-quiet
    phase then reads as a corpse (jobs 79/80 went silent at exactly that
    row). The dispatch is independently bounded (browser timeout floored at
    ``BROWSER_RUN_TIMEOUT_FLOOR`` + 60s httpx margin; subprocess ``timeout=``),
    so — same doctrine as run_execution's ``[EXEC-ALIVE]`` rows — these beats
    can only rescue a genuinely-live run, never mask a hang: the context ends
    when the dispatch returns and the beats stop with it.

    ``timeout`` [wave-14 job-133] — that bound, passed as the heartbeat's
    ``beat_budget``: the interval shrinks to bound/3 and the t=0 "started" row
    stamps the dispatch moment, so a death INSIDE the dispatch is provable
    from the row sequence (started → beats stop early) instead of being
    indistinguishable from "the 240s beat wasn't due yet".
    """
    _hb = None
    try:
        from agents.graph import _start_heartbeat
        from agents.tools.context import get_state

        _job_id = ((get_state() or {}).get("job_id") or 0)
        if _job_id:
            _hb = _start_heartbeat(
                _job_id, "run_scraper", interval=240, prefix="[EXEC-ALIVE]",
                beat_budget=timeout,
            )
    except Exception:
        _hb = None
    try:
        yield
    finally:
        if _hb is not None:
            try:
                from agents.graph import _stop_heartbeat

                _stop_heartbeat(_hb)
            except Exception:
                pass
