"""Main LangGraph assembly for the Universal Ecommerce Scraper.

Builds a ``StateGraph[ScrapeState]`` that orchestrates the full scraping
pipeline: command parsing → tracker check → workspace setup → site analysis →
product analysis → code generation → testing → execution → cleanup → skill
learning.

Each LLM-powered phase (site_analyzer, product_analyzer, code_writer,
code_tester, cleanup, skill_learner) is a ``create_react_agent`` subgraph
produced by the factories in ``subagents.py``.  Deterministic nodes come from
``nodes/`` and handle routing, validation, approval, and artifact management.

Human-in-the-loop is handled via ``langgraph.types.interrupt()`` inside
specific nodes (check_tracker, validate_analysis, validate_coverage,
field_confirmation, human_approval).  The graph pauses at these points and
resumes when the user provides input.

Note: ``pre_execution_approval`` was a second consecutive gate after
``field_confirmation`` (Wave 2 Cut 2 merged it into field_confirmation — the
item-count estimate now appears in field_confirmation's interrupt and an approve
there routes straight to run_execution). The node is no longer registered here.

The compiled graph is stateful — checkpointed to PostgreSQL via
``checkpointer.py`` — so jobs can be resumed after interrupts.

Usage::

    from webapp.agents.graph import build_scrape_graph

    graph = build_scrape_graph()
    result = graph.invoke({
        "url": "https://www.nike.com",
        "sample_only": True,
    })
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from typing import Any

import requests
from django.utils import timezone
from langchain_core.callbacks import BaseCallbackHandler, BaseCallbackManager
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

# [wave-67 L1] stdlib-only leaf; safe at import time (no Django models).
from scraper.lease_watch import ExecutionLeaseLostError

from src.field_mapping import union_output_fields
from src.seed_urls import first_criteria_url

from .constants import (
    FINAL_RETRY_SENTINEL,
    FINGERPRINT_METHOD_PREFIXES,
    MAX_TEST_RETRIES,
    STEALTH_METHOD_PREFIXES,
)
from .decisions import options_to_decisions
from .nodes import (
    check_tracker,
    field_confirmation,
    human_approval,
    normalize_fields,
    parse_command,
    route_after_testing,
    run_execution,
    setup_workspace,
    update_tracker_analysis,
    validate_analysis,
    validate_coverage,
)
from .nodes.listing_reuse_fallback import listing_reuse_fallback
from .nodes.run_execution import (
    _find_newest_output,
    _read_discovery_coverage,
    _substantive_item_count,
)
from .site_history import (
    registrable_domain,
    site_history_flip_signal,
    site_history_positive_signal,
)
from .state import ScrapeState
from .subagents import (
    build_cleanup_message,
    build_code_tester_message,
    build_code_writer_message,
    build_dagster_converter_message,
    # ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
    # build_navigation_agent_message,
    # ═══ END ARCHIVED ═══
    build_product_analyzer_message,
    build_site_analyzer_message,
    # [wave-67 L4] unused in-graph — kept as the patch seam: the post-terminal
    # run_skill_learning task resolves its collaborators through this module.
    build_skill_learner_message,  # noqa: F401
    create_cleanup_agent,
    create_code_tester,
    create_code_writer,
    create_dagster_converter,
    # ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
    # create_navigation_agent,
    # ═══ END ARCHIVED ═══
    create_product_analyzer,
    create_site_analyzer,
    create_skill_learner,  # noqa: F401
)
from .tools.context import (
    clear_tool_context,
    get_tool_deadline,  # noqa: F401 — load-bearing re-export (blocking tools/tests read it off this module)
    set_tool_context,
    set_tool_deadline,
)
from .tools.filesystem_tools import WRITER_LOOP_BREAKER_CLASSES
from .tools.probe_tools import fingerprint_profile as _fingerprint_profile

# [2026-11-05 gate RCA] This module can load under two names —
# ``agents.graph`` and ``webapp.agents.graph`` — as two DISTINCT module
# objects (``/app`` puts ``webapp.agents.*`` on sys.path as a namespace
# package; any webapp-named import — e.g. run_execution's function-level
# ``from webapp.agents.graph import _start_heartbeat`` — re-executes the
# whole file once the invocation_registry twin-package alias is in
# sys.modules). Two copies mean two ``tools.context`` stores, two
# ``create_react_agent`` fleets, two BaseTool cancel-guard patches (last
# patch wins) — a zombie latched under one name is invisible to the guard
# installed under the other. Gate run #2 surfaced this as 46
# nondeterministic latch failures. Same fix as invocation_registry.py:
# whichever identity imports FIRST owns the module object; the other name
# aliases it (``setdefault``, never assignment). The twin PACKAGE is
# aliased too and the child attribute set on it, because
# ``import webapp.agents.graph as x`` compiles to IMPORT_FROM lookups on
# the parent chain and the import system short-circuits a sys.modules hit
# WITHOUT importing the parents — alias the submodule alone and the twin
# import dies on a missing parent attribute.
_THIS = sys.modules[__name__]

if __name__ == "agents.graph":
    _TWIN_PKG_NAME = "webapp.agents"
else:
    _TWIN_PKG_NAME = "agents"
_TWIN_NAME = f"{_TWIN_PKG_NAME}.graph"

sys.modules.setdefault(_TWIN_NAME, _THIS)
_own_pkg = sys.modules[__package__]
_twin_pkg = sys.modules.setdefault(_TWIN_PKG_NAME, _own_pkg)
setattr(_twin_pkg, "graph", _THIS)

logger = logging.getLogger(__name__)

# Default per-agent recursion limit (langgraph counts each model+tool step).
# Raised from 100 -> 150: complex sites (e.g. AMN job-field mapping) legitimately
# exceed 100 steps.  Map entries above override per agent.  If an agent STILL
# exceeds its limit, GraphRecursionError is caught in services.py/tasks.py and
# converted to a human_approval (graceful pause) rather than failing the job.
AGENT_RECURSION_LIMIT = 150
API_MAX_RETRIES = 3
API_RETRY_DELAYS = [5, 15, 30]

# Debug toggle: when False, the post-generation scraper patches AND the
# analysis-level strategy overrides are SKIPPED, so `run_node --no-patches`
# shows the raw LLM output. Lets us prove a source-level fix makes a patch
# redundant before deleting the patch. Production default is True.
_PATCHES_ENABLED = True


def _scan_json_prefix(content: str, upto: int) -> tuple[list[str], bool]:
    """Track JSON structure over ``content[:upto]``.

    Returns ``(closers, in_string)`` where ``closers`` is the stack of still
    required closers (innermost first) and ``in_string`` says whether the scan
    ended inside an unterminated string literal.
    """
    stack: list[str] = []
    in_str = False
    esc = False
    for c in content[:upto]:
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c in "{[":
                stack.append("}" if c == "{" else "]")
            elif c in "}]":
                if stack:
                    stack.pop()
    return stack, in_str


def _trim_partial_json(head: str) -> str:
    """Trim a raw JSON prefix back to the end of its last COMPLETE element.

    Walks backward past any trailing whitespace/comma, then drops a dangling
    fragment — ``"key"`` with no value, ``"key":`` with no value, or an
    unterminated/invalid value (``"key": 25 offices``, ``"key": "unesc``) —
    repeatedly, so what remains is either empty or ends on a complete value.
    """
    while True:
        h = head.rstrip()
        if not h:
            return h
        if h.endswith(","):
            head = h[:-1]
            continue
        # find the character that ends the last syntactic unit
        m = len(h) - 1
        while m >= 0 and h[m] in " \t\r\n":
            m -= 1
        if m < 0:
            return ""
        # Case A: the last complete thing is a VALUE (ends with a non-separator)
        if h[m] not in ",:":
            return h
        # Case B: "key": with nothing after it — drop the whole pair
        if h[m] == ":":
            # walk back over the key's closing quote
            k = m - 1
            while k >= 0 and h[k] in " \t\r\n":
                k -= 1
            if k < 0:
                return ""
            if h[k] != '"':
                # not a simple string key (numeric/keyed var) — bail out safe
                return h[: m].rstrip().rstrip(",")
            # find the key's opening quote
            j = k - 1
            while j >= 0 and h[j] != '"':
                j -= 1
            head = h[:j]
            continue
        # h[m] == "," handled above; unreachable
        return h


def _balanced_close(content: str, err: json.JSONDecodeError) -> str:
    """Repair by closing the unclosed structure at the strict-parse error.

    Re-parse from the TOP, keeping the largest prefix that is structurally
    coherent, then append exactly the closers the bracket/quote stack demands.
    When the error lands inside a malformed string value (the sidley/job-10
    class: an unquoted scalar or an unescaped quote), the cut is rewound past
    the enclosing ``"key":`` pair so no half-written value survives.
    """
    cut = min(err.pos, len(content))
    stack, in_str = _scan_json_prefix(content, cut)
    if in_str:
        # Rewind to the opening quote of the malformed string...
        j = cut - 1
        while j >= 0 and content[j] != '"':
            j -= 1
        # ...and if that string is a VALUE (preceded by ':'), drop its key too.
        m = j - 1 if j > 0 else -1
        while m >= 0 and content[m] in " \t\r\n":
            m -= 1
        if m >= 0 and content[m] == ":":
            m2 = m - 1
            while m2 >= 0 and content[m2] in " \t\r\n":
                m2 -= 1
            if m2 >= 0 and content[m2] == '"':
                j = m2
        cut = j
        stack, _ = _scan_json_prefix(content, cut)
    head = _trim_partial_json(content[:cut])
    # re-derive the stack against the trimmed head (trimming may have removed
    # structure tokens, e.g. an opening quote of a dropped key)
    stack, _ = _scan_json_prefix(head, len(head))
    candidate = head + "".join(reversed(stack))
    # A trailing bare scalar (unquoted value — the sidley shape) parses but is
    # NOT the data the model wrote. Drop that pair and retry once so only
    # complete, correctly-quoted elements survive the salvage.
    if len(stack) == 1 and stack[0] == "}":
        # Does the final element end with a bare token that only parses
        # accidentally (``"bad": 25 offices with counts`` → parses as 25)?
        m = len(head) - 1
        while m >= 0 and head[m] in " \t\r\n":
            m -= 1
        # find the last key colon at the ROOT depth (inside the outermost
        # object only — deeper elements belong to their own closed objects)
        depth = 0
        in_s = False
        esc2 = False
        last_sep = -1
        for i2, c2 in enumerate(head[: m + 1]):
            if in_s:
                if esc2:
                    esc2 = False
                elif c2 == "\\":
                    esc2 = True
                elif c2 == '"':
                    in_s = False
            else:
                if c2 == '"':
                    in_s = True
                elif c2 in "{[":
                    depth += 1
                elif c2 in "}]":
                    depth -= 1
                elif c2 in ",:" and depth == 1:
                    last_sep = i2
        if last_sep >= 0 and head[last_sep] == ":":
            k2 = last_sep - 1
            while k2 >= 0 and head[k2] in " \t\r\n":
                k2 -= 1
            if k2 >= 0 and head[k2] == '"':
                j = k2 - 1
                while j >= 0 and head[j] != '"':
                    j -= 1
                head2 = _trim_partial_json(head[:j])
                stack2, _ = _scan_json_prefix(head2, len(head2))
                cand2 = head2 + "".join(reversed(stack2))
                try:
                    probe2 = json.loads(cand2)
                    if isinstance(probe2, dict) and probe2:
                        return cand2
                except Exception:
                    pass
    return candidate


def repair_json_text(content: str) -> tuple[str | None, str]:
    """In-memory artifact repair (pure function — no filesystem access).

    Runs the pass ladder described on ``_fix_json_artifact`` and returns
    ``(repaired_text, note)``; ``(None, "")`` when nothing repairs. Used both
    by the phase-exit repair and by the M4 copy-path guards, which must repair
    bytes in memory rather than mutating a workspace file.
    """
    # pass 0: already valid?
    try:
        json.loads(content)
        return content, ""
    except json.JSONDecodeError as e:
        err: json.JSONDecodeError | None = e
    # pass 0b: C1 — literal control chars, repaired losslessly
    try:
        parsed = json.loads(content, strict=False)
        return (
            json.dumps(parsed, indent=1, ensure_ascii=False),
            "pass 0b: repaired control characters (strict=False)",
        )
    except json.JSONDecodeError:
        pass
    # pass 1: bad escapes (C4)
    try:
        fixed = re.sub(r'(?<=[^\\])\\(?!["\\/bfnrtu])', r"\\\\", content)
        json.loads(fixed)
        return fixed, "pass 1: fixed bad escapes"
    except Exception:
        pass
    # pass 2: salvage the largest parseable leading object (C3 prefix)
    try:
        dec = json.JSONDecoder()
        obj, _end = dec.raw_decode(content)
        if isinstance(obj, dict) and obj:
            return (
                json.dumps(obj, indent=1, ensure_ascii=False),
                "pass 2: salvaged truncated object (valid prefix kept)",
            )
    except Exception:
        pass
    # pass 2b: balanced-closer salvage bounded by the error position (C2)
    if err is not None:
        try:
            candidate = _balanced_close(content, err)
            obj = json.loads(candidate)
            if isinstance(obj, dict) and obj:
                return (
                    json.dumps(obj, indent=1, ensure_ascii=False),
                    f"pass 2b: balanced-closer salvage (recovered {len(obj)} "
                    f"top-level keys; dropped content after char {err.pos})",
                )
        except Exception:
            pass
    # pass 3: coarse truncation sweep (last resort)
    try:
        step = max(1, len(content) // 200)
        for cut in range(len(content) - 1, 0, -step):
            head = content[:cut].rstrip().rstrip(",")
            for closer in ("}", "]}"):
                try:
                    obj = json.loads(head + closer)
                    if isinstance(obj, dict) and obj:
                        return (
                            json.dumps(obj, indent=1, ensure_ascii=False),
                            "pass 3: salvaged by truncation sweep",
                        )
                except Exception:
                    continue
    except Exception:
        pass
    return None, ""


def _fix_json_artifact(slug: str, filename: str) -> None:
    """Repair-on-write guard (job-10 lesson): a corrupt artifact silently
    became {} downstream and the writer lost the field map AND the verify
    note. Still-failing files are RENAMED *.corrupt so downstream sees
    missing (-> rerun path), never silently-empty.

    Passes (each logs which pass succeeded):
      0  valid as-is (strict)
      0b strict=False — C1 literal control chars, repaired losslessly
      1  bad-escape rewrite — C4
      2  raw_decode salvage of a leading object — C3 prefix
      2b balanced-closer bounded by the error position — C2 (sidley/job-10).
          The old pass 3 stepped from the END by len//200 trying only two
          hard-coded closers and recovered NOTHING on the real sidley file;
          the balanced closer recovers 9/10 top-level keys + all 36 field
          mappings there.
      3  coarse truncation sweep — last resort, unchanged
    """
    if not slug:
        return
    try:
        root = _get_project_root()
    except Exception:
        return
    path = os.path.join(root, "workspace", slug, filename)
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return

    try:
        json.loads(content)
        return  # valid as-is
    except json.JSONDecodeError:
        pass

    repaired, note = repair_json_text(content)
    if repaired is not None:
        # validate BEFORE writing — never persist a guess that doesn't parse
        json.loads(repaired)
        with open(path, "w", encoding="utf-8") as f:
            f.write(repaired)
        logger.warning("_fix_json_artifact: %s (%s)", note, path)
        return
    # unrepairable: rename so downstream treats as MISSING (rerun path)
    try:
        os.replace(path, path + ".corrupt")
        logger.error(
            "_fix_json_artifact: %s unrepairable — renamed .corrupt "
            "(downstream treats as missing)", path,
        )
    except OSError:
        pass


def _enforce_anti_bot_strategy(analysis: dict, slug: str, filename: str) -> dict:
    """For anti-bot sites, force the strategy fields to ``http_navigation`` (cloak).

    Bot protection (Akamai/Cloudflare/PerimeterX) guards **API endpoints too**,
    not just HTML pages — a discovered ``internal_api``/``http_requests`` strategy
    403/400s exactly like direct HTTP does (verified: calvklein's b2c-api returns
    400). So the only reliable strategy for an anti-bot site is a browser-backed
    one. ``http_navigation`` is the preferred anti-bot strategy because the
    browser_service ``/navigate`` endpoint supports ``stealth: "cloak"`` per call
    (CloakBrowser's C++ fingerprint patches defeat Akamai). The legacy
    ``playwright`` strategy is NOT in ``_bad`` — it stays for back-compat.

    KEPT after verify-then-delete: `run_node code_writer` showed code_writer picks
    ``internal_api`` for anti-bot sites even with the strengthened prompt, producing
    a non-working scraper. Generic — driven by the anti_bot signal, no site names.
    """
    if not isinstance(analysis, dict) or not slug:
        return analysis
    conn = analysis.get("connectivity") or {}
    anti_bot = analysis.get("anti_bot") or {}
    method = (conn.get("method_that_worked") if isinstance(conn, dict) else "") or ""
    detected = bool(
        (isinstance(anti_bot, dict) and anti_bot.get("detected"))
        or str(method).startswith(STEALTH_METHOD_PREFIXES)
    )
    # [wave-28/job-524 revolve] A fingerprint_* method_that_worked MEASURES the
    # working transport: plain-HTTP TLS was rejected, curl_cffi impersonation
    # answered with real content. The rewrite below would replace that
    # measured HTTP transport with a browser rung the probe never proved —
    # and which (revolve) the navigator watched die on VerifyHuman.jsp.
    # TLS-impersonated http_requests is a legitimate anti-bot strategy; leave it.
    if str(method).startswith(FINGERPRINT_METHOD_PREFIXES):
        return analysis
    if not detected:
        return analysis
    # Strategies that won't work behind bot protection → http_navigation (cloak).
    # NOTE: ``playwright`` is deliberately NOT in ``_bad`` — it is retained as a
    # legacy browser strategy. Only the explicitly-bad tokens (UC, HTTP/API) are
    # rewritten to ``http_navigation``, the new preferred anti-bot strategy
    # (the /navigate endpoint applies cloak server-side via ``stealth: "cloak"``).
    _bad = ("seleniumbase", "undetected", "stealth_browser", "uc_chrome",
            "internal_api", "http_requests", "requests", "api")
    _keys = ("scraping_mechanism", "scraping_method", "strategy",
             "recommended_strategy", "mechanism")
    changed = False

    def _rewrite(d: dict) -> None:
        nonlocal changed
        for k, v in list(d.items()):
            if isinstance(v, str) and any(t in v.lower() for t in _bad):
                d[k] = "http_navigation"
                changed = True

    _rewrite(analysis)
    mr = analysis.get("mechanism_reassessment")
    if isinstance(mr, dict):
        _rewrite(mr)
    if not changed:
        return analysis
    try:
        path = os.path.join(_get_project_root(), "workspace", slug, filename)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(analysis, f, indent=2, ensure_ascii=False)
        logger.info("_enforce_anti_bot_strategy: anti-bot → http_navigation in %s/%s", slug, filename)
    except Exception as exc:
        logger.warning("_enforce_anti_bot_strategy: %s", exc)
    return analysis


def _safe_splice_write(path: str, new_code: str) -> bool:
    """[W26-6/prod-418] Write a post-generation splice ONLY if it compiles.

    The enforcement hooks (_enforce_discovery_import, _patch_scraper_output_filter)
    splice text into the writer's draft; a splice that lands inside a
    parenthesized block ships a SyntaxError the next writer invocation must
    burn a window repairing (418/420). Verify, then write; on failure leave
    the file untouched and let the compile gate report the writer's OWN error.
    """
    try:
        compile(new_code, path, "exec")
    except SyntaxError as exc:
        logger.warning(
            "_safe_splice_write: %s rejected — spliced draft does not compile (%s); "
            "file left unchanged",
            path, exc,
        )
        return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_code)
    return True


def _insert_top_level_import(code: str, import_line: str) -> str:
    """Insert ``import_line`` after the last TOP-LEVEL import statement.

    AST-based (prod 418/420): ``rfind("\\nimport ")`` is paren-blind and can
    land inside a parenthesized import block (``from x import (``), producing
    a SyntaxError in the very artifact this hook protects. Falls back to
    head-of-file when there are no imports or the source does not parse.
    Callers must still compile-verify the result (_safe_splice_write).
    """
    import ast as _ast

    try:
        tree = _ast.parse(code)
    except SyntaxError:
        return import_line + "\n" + code
    last_end = 0
    for node in tree.body:
        if isinstance(node, (_ast.Import, _ast.ImportFrom)):
            last_end = max(last_end, getattr(node, "end_lineno", 0) or node.lineno)
    if last_end <= 0:
        return import_line + "\n" + code
    lines = code.split("\n")
    lines.insert(last_end, import_line)
    return "\n".join(lines)


def _cut_output_filter_blocks(code: str) -> str:
    """[wave-36 M1] Remove every previously injected output-filter block
    (stale-stamped OR legacy un-hashed). Line-based: marker comment line →
    ``except Exception:`` / ``pass`` terminator (+ one trailing blank)."""
    lines = code.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        if lines[i].lstrip().startswith("# _OUTPUT_FILTER_APPLIED"):
            j = i + 1
            while j < n and not (
                lines[j].strip() == "except Exception:"
                and j + 1 < n
                and lines[j + 1].strip() == "pass"
            ):
                j += 1
            if j + 1 < n:
                i = j + 2
                if i < n and lines[i].strip() == "":
                    i += 1  # swallow the injected trailing blank line
                continue
            # malformed block — keep the line and stop cutting this one
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _patch_scraper_output_filter(
    slug: str, content_type: str = "", target_fields: list | None = None
) -> None:
    """Insert a content-type-aware output filter in scraper_draft.py.

    Discovery can capture non-item pages (nav/category roots, soft-404s). This
    filter drops them before the output is written: keep items that have a
    ``title`` AND at least one of the content type's core fields. For ``product``
    that's price/availability (unchanged from the old price filter); for
    ``job_posting`` it's company/location; for ``article`` author/publish_date;
    unknown types keep every item with a title. GENERIC — field set comes from
    ``src.content_types.output_filter_fields``, no per-type hardcoding here.

    [wave-36] The caller passes the TWO-VOCABULARY union (resolved ∪ raw ∪
    custom — round-2 B1): the injected predicate runs inside the scraper
    process BEFORE any record-key rename, and prod drafts emit both key
    vocabularies, so a resolved-only predicate would drop 100% of
    chip-verbatim rows. The marker carries a content stamp
    (``_OUTPUT_FILTER_APPLIED:<sha1(fields)[:12]>``); a mismatch CUTS the stale
    block before inserting (presence-check re-patching double-injects → AND
    predicates → row loss, the exact F2 class). Ancient
    ``_OUTPUT_PRICE_FILTER_APPLIED`` drafts keep the leave-untouched bail.
    """
    if not slug:
        return
    try:
        root = _get_project_root()
    except Exception:
        return
    scraper_path = os.path.join(root, "workspace", slug, "scraper_draft.py")
    if not os.path.isfile(scraper_path):
        return
    try:
        with open(scraper_path, encoding="utf-8") as f:
            code = f.read()
        if target_fields:
            # Custom schema: keep items with ANY of the user's requested fields.
            # Don't require title/price (product-specific) — that would strip
            # every record on non-product sites (profiles, jobs, articles).
            fields = list(target_fields)
        else:
            from src.content_types import output_filter_fields

            fields = [f for f in output_filter_fields(content_type) if isinstance(f, str)]
        stamp = hashlib.sha1(repr(sorted(fields)).encode("utf-8")).hexdigest()[:12]
        wanted = f"_OUTPUT_FILTER_APPLIED:{stamp}"
        if (
            wanted in code
            and code.count("# _OUTPUT_FILTER_APPLIED") == 1
        ):
            return
        if "_OUTPUT_PRICE_FILTER_APPLIED" in code:
            return
        if target_fields:
            checks = " or ".join(f"_wv(p.get({f!r}))" for f in fields)
            cond = checks
            label = f"any of {','.join(fields)}"
        elif fields:
            checks = " or ".join(f"_wv(p.get({f!r}))" for f in fields)
            cond = f"p.get('title') and ({checks})"
            label = f"title+{','.join(fields)}"
        else:
            cond = "p.get('title')"
            label = "title"
            fields = ["title"]
        code = _cut_output_filter_blocks(code)
        # The injected block resolves the output key ITSELF: 5 of 9 template
        # families never define OUTPUT_KEY, and the old injected reference
        # NameError'd into the bare except → the filter silently no-oped
        # (job 10's exact blank-row mechanism). Resolution order: the
        # template's OUTPUT_KEY if defined, else the first list-of-dicts
        # value in `output` (the actual item array, whatever it's called).
        filter_code = (
            f"# _OUTPUT_FILTER_APPLIED:{stamp} — drop non-item pages (content-type aware)\n"
            f"_FILTER_FIELDS = {fields!r}\n"
            # [wave-50 T3] value semantics inside the generated code: typed
            # numeric zero is data (468), "" is not (1116's defaulted-currency
            # junk rows). Self-contained — the draft must not import src.*.
            "def _wv(v):\n"
            "    if isinstance(v, bool):\n"
            "        return v\n"
            "    if isinstance(v, (int, float)):\n"
            "        return True\n"
            "    return bool(v)\n"
            "try:\n"
            "    _OUTPUT_KEY = OUTPUT_KEY if 'OUTPUT_KEY' in dir() else next(\n"
            "        (k for k, v in output.items() if isinstance(v, list)\n"
            "         and v and isinstance(v[0], dict)), None)\n"
            "    if _OUTPUT_KEY:\n"
            "        _before = len(output[_OUTPUT_KEY])\n"
            f"        output[_OUTPUT_KEY] = [p for p in output[_OUTPUT_KEY] if {cond}]\n"
            "        _after = len(output[_OUTPUT_KEY])\n"
            "        if _before != _after:\n"
            f"            logger.info('output filter: %d → %d items (removed %d without {label})',\n"
            "                         _before, _after, _before - _after)\n"
            "except Exception:\n"
            "    pass\n"
            "\n"
        )
        # Insert before `json.dump(output` (fallback: json.dump( / output_filename)
        marker = "json.dump(output"
        idx = code.find(marker)
        if idx < 0:
            marker = "json.dump("
            idx = code.find(marker)
        if idx < 0:
            marker = "output_filename"
            idx = code.find(marker)
        if idx > 0:
            line_start = code.rfind("\n", 0, idx) + 1
            indent = code[line_start:idx]
            indented_filter = "\n".join(
                indent + line if line else line for line in filter_code.split("\n")
            )
            code = code[:line_start] + indented_filter + "\n" + code[line_start:]
            # [W26-6] compile-verify before writing — a marker inside a
            # bracket continuation would ship a SyntaxError.
            if _safe_splice_write(scraper_path, code):
                logger.info(
                    "_patch_scraper_output_filter: inserted filter (%s) for content_type=%s",
                    label, content_type or "(unknown)",
                )
        else:
            logger.warning("_patch_scraper_output_filter: could not find output write location")
    except Exception as exc:
        logger.warning("_patch_scraper_output_filter: %s", exc)


def _draft_base_order(code: str, draft_dir: str, project_root: str) -> list:
    """Order the bases a staged draft imports from, per the anchor it carries.

    [wave-55 C1] Python resolves ``import src`` by walking ``sys.path`` in
    order, and the first ``src`` package on it captures the name — an
    intervening ``src/__init__.py`` shadows the root's ``discovery.py`` even
    though a bare file-existence test at the root still sees one. Which entry
    leads is decided by the anchor line the draft carries:

    - the shipped templates insert ``PROJECT_ROOT`` (repo root) → root first;
    - the banned parent-relative insert (``dirname(__file__)/..`` or the
      ``SCRIPT_DIR`` alias) puts ``workspace/`` at ``sys.path[0]`` → workspace
      first, which is exactly the base a writer-minted ``workspace/src/`` sits
      on;
    - no detectable anchor → assume that same unsafe parent-first order, so a
      draft whose path setup we cannot read gets the conservative answer.
    """
    workspace = os.path.dirname(draft_dir) if draft_dir else ""
    if "sys.path.insert(0, PROJECT_ROOT)" in code:
        return [b for b in (project_root, workspace, draft_dir) if b]
    return [b for b in (workspace, project_root, draft_dir) if b]


def _src_module_resolves(
    module: str, draft_dir: str, project_root: str, bases: list | None = None
) -> bool:
    """Can a staged draft import *module*? Resolves it the way the interpreter
    would, not the way the worker's own ``sys.path`` does.

    [wave-55 C1] The injection runs in the celery worker, whose ``sys.path``
    is not the subprocess's — *bases* is the ordered import path the draft's
    own anchor line builds (``_draft_base_order``). Inside it, first-package-
    wins: at the first base carrying a regular ``src/`` package
    (``__init__.py``) the name is decided, and the answer is whether the rest
    of *module* exists INSIDE that package. A ``src/`` directory without an
    ``__init__.py`` is only a namespace portion — any regular package on any
    entry beats it — so it is consulted only when no regular package exists.

    Both failure directions are prod incidents: a ``workspace/src/`` clone
    that reads as resolvable re-arms the 30-job ModuleNotFoundError run (1183
    dollartree's terminal error_message IS that traceback), while the healthy
    pipeline package reading as a shadow strips the src.discovery backstop
    from every draft the writer ships.
    """
    parts = module.split(".")
    top = parts[0]
    if bases is None:
        bases = [b for b in (project_root, draft_dir) if b]

    def _resolves_from(base):
        target = os.path.join(base, *parts)
        return os.path.isfile(target + ".py") or os.path.isfile(
            os.path.join(target, "__init__.py")
        )

    regular = [b for b in bases if os.path.isfile(os.path.join(b, top, "__init__.py"))]
    if regular:
        return _resolves_from(regular[0])
    namespace = [b for b in bases if os.path.isdir(os.path.join(b, top))]
    if namespace:
        return _resolves_from(namespace[0])
    return False


def _enforce_discovery_import(slug: str) -> None:
    """Post-generation enforcement: ensure the generated scraper imports src.discovery.

    Modeled on _patch_scraper_output_filter (string-marker injection + idempotency
    sentinel). code_writer frequently drops the `from src.discovery import` line
    and hand-rolls inline pagination (verified across lw.com scraper-177/179/181).
    Prompt rules mandate keeping it but cannot reliably constrain codegen — this
    deterministic backstop catches the drift after generation and injects the
    import if missing.
    """
    if not slug:
        return
    try:
        draft_path = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
        if not os.path.isfile(draft_path):
            return
        with open(draft_path, encoding="utf-8") as f:
            code = f.read()

        # Already compliant?
        if "from src.discovery import" in code and "discover_item_urls(" in code:
            return

        # [wave-55 C1] Inject only what can actually resolve. The unconditional
        # injection turned a cosmetic workspace/src/ shadow into 27 prod
        # ModuleNotFoundError jobs (1183 dollartree's terminal error_message IS
        # that traceback): a draft that cannot import src.discovery keeps its
        # inline pagination — that one runs. The draft text decides the base
        # order: its own anchor line is what puts the root or the workspace in
        # front of the interpreter's search path.
        draft_dir = os.path.dirname(draft_path)
        project_root = _get_project_root()
        if not _src_module_resolves(
            "src.discovery",
            draft_dir,
            project_root,
            bases=_draft_base_order(code, draft_dir, project_root),
        ):
            logger.warning(
                "_enforce_discovery_import: src.discovery does not resolve for %s "
                "— leaving the draft's inline pagination in place instead of "
                "injecting an import that would crash at startup", slug,
            )
            return

        # Hand-rolled pagination detected (inline _click_load_more / _get_next_page_url)?
        has_inline_pagination = any(
            marker in code
            for marker in ("def _click_load_more", "def _get_next_page_url", "_click_load_more(page)")
        )

        if has_inline_pagination:
            logger.warning(
                "_enforce_discovery_import: %s has INLINE pagination (_click_load_more/"
                "_get_next_page_url defined) instead of src.discovery import — "
                "code_writer drifted from the template. Injecting the import as a "
                "backstop, but the inline code may still break.",
                slug,
            )

        # Inject the import after the last `from src.` or `from playwright` line
        # (top of file, column 0 — no indent needed).
        import_line = (
            "from src.discovery import discover_item_urls, config_for_load_more  "
            "# _DISCOVERY_IMPORT_APPLIED (enforced — do not remove)"
        )
        if "from src.discovery import" not in code:
            # [W26-6/prod-418] AST-based insertion after the last TOP-LEVEL
            # import — the old rfind landed inside parenthesized import
            # blocks and shipped a SyntaxError.
            code = _insert_top_level_import(code, import_line)
            logger.info("_enforce_discovery_import: injected src.discovery import into %s", slug)

        _safe_splice_write(draft_path, code)
    except Exception as exc:
        logger.warning("_enforce_discovery_import: %s", exc)


def _enforce_env_discovery_gate(slug: str) -> None:
    """Post-generation enforcement: ensure the SCRAPER_LISTING_URL env-var gate
    has its initializer lines.

    code_writer drops the ``_env_listing = os.environ.get("SCRAPER_LISTING_URL"…)``
    and ``_env_force = …`` assignments but KEEPS the consumer
    (``if/elif _env_listing or _env_force or args.fresh_discovery…``). Any
    ``--listing-url`` / ``--fresh-discovery`` / ``SCRAPER_LISTING_URL`` invocation
    then raises ``NameError`` before discovery runs (verified: lw.com scraper-187
    crashed at run_execution, exit code 1 in 0s). Invisible to code_tester
    because ``--sample`` takes a different branch — the classic scratch-vs-exec
    blind-spot. Modeled on _enforce_discovery_import.
    """
    if not slug:
        return
    try:
        draft_path = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
        if not os.path.isfile(draft_path):
            return
        with open(draft_path, encoding="utf-8") as f:
            code = f.read()

        # Already compliant?
        if "_ENV_GATE_APPLIED" in code or '_env_listing = os.environ.get("SCRAPER_LISTING_URL"' in code:
            return

        # Find the consumer: the if/elif that references _env_listing / _env_force.
        consumer_re = re.compile(r"(?m)^(\s*)(elif|if)\s+_env_listing\b.*:\s*$")
        m = consumer_re.search(code)
        if not m:
            return  # no env-gate consumer → nothing to enforce
        indent, kw = m.group(1), m.group(2)

        # If it's an `elif`, the initializers must be defined before the WHOLE
        # if/elif chain evaluates, so insert before the chain's leading `if`.
        insert_pos = m.start()
        if kw == "elif":
            chain_re = re.compile(r"(?m)^" + re.escape(indent) + r"if\b.*:\s*$")
            chain_matches = list(chain_re.finditer(code, 0, m.start()))
            if chain_matches:
                insert_pos = chain_matches[-1].start()

        init_lines = (
            f'{indent}_env_listing = os.environ.get("SCRAPER_LISTING_URL", "").strip()'
            "  # _ENV_GATE_APPLIED (enforced — do not remove)\n"
            f'{indent}_env_force = os.environ.get("SCRAPER_FORCE_DISCOVERY", "").strip().lower() in ("1", "true", "yes")\n'
        )
        code = code[:insert_pos] + init_lines + code[insert_pos:]
        with open(draft_path, "w", encoding="utf-8") as f:
            f.write(code)
        logger.info("_enforce_env_discovery_gate: injected env-var initializers into %s", slug)
    except Exception as exc:
        logger.warning("_enforce_env_discovery_gate: %s", exc)


def _warn_unaddressed_critical_fix(slug: str, scraper_analysis: dict) -> None:
    """Deterministic backstop for the critical_fix loop.

    After code_writer regenerates ``scraper_draft.py``, check whether any
    selector documented as non-existent in ``scraper_analysis.critical_fix``
    still appears in the generated code. If it does, log a prominent warning —
    the documented defect was not addressed and the next code_tester run will
    almost certainly crash the same way.

    This does NOT mutate the scraper (selector choice is the LLM's call); it
    surfaces the regression loudly so it is visible in logs and the code_review
    loop can act on it. GENERIC — runs for any site whose analyzer wrote a
    ``critical_fix`` block.
    """
    if not slug or not isinstance(scraper_analysis, dict):
        return
    critical_fix = scraper_analysis.get("critical_fix") or {}
    if not isinstance(critical_fix, dict) or not critical_fix:
        return
    try:
        root = _get_project_root()
    except Exception:
        return
    scraper_path = os.path.join(root, "workspace", slug, "scraper_draft.py")
    if not os.path.isfile(scraper_path):
        return
    try:
        with open(scraper_path, encoding="utf-8") as f:
            code = f.read()
        # Extract the FAILED selector from the crash message in `issue` — the
        # pattern is `selector 'X'` / `selector "X"` (Playwright/Selenium
        # wording). That selector is definitively broken on the page.
        import re as _re

        blob = " ".join(
            str(critical_fix.get(k, ""))
            for k in ("issue", "root_cause", "fix")
            if critical_fix.get(k)
        )
        # Mark selectors flagged as non-existent; the issue text usually reads
        # "DOES NOT EXIST" / "does not exist" near the broken selector.
        forbidden: list[str] = []
        for m in _re.finditer(r"selector\s*['\"]([^'\"]+)['\"]", blob, flags=_re.IGNORECASE):
            forbidden.append(m.group(1))
        # Dedupe while preserving order.
        seen: set[str] = set()
        forbidden = [s for s in forbidden if not (s in seen or seen.add(s))]
        if not forbidden:
            return
        offenders = [s for s in forbidden if s in code]
        if offenders:
            logger.warning(
                "_warn_unaddressed_critical_fix: %s STILL CONTAINS documented-"
                "non-existent selector(s) %s despite critical_fix — code_tester "
                "will likely crash again (slug=%s)",
                os.path.basename(scraper_path), offenders, slug,
            )
        else:
            logger.info(
                "_warn_unaddressed_critical_fix: OK — documented-non-existent "
                "selector(s) %s absent from regenerated scraper (slug=%s)",
                forbidden, slug,
            )
    except Exception as exc:
        logger.warning("_warn_unaddressed_critical_fix: %s", exc)




def _load_test_report(slug: str, min_mtime: float | None = None) -> dict | None:
    """Load the test report JSON from the agent's workspace folder.

    ``min_mtime`` (epoch seconds): when given, a report whose file mtime
    PREDATES it is rejected as stale — [job-81] a dead code_tester invocation
    must never adopt the PREVIOUS cycle's verdict (its "cascade exhausted"
    routing fired on a report written 70 minutes earlier while a fresh draft
    sat unjudged). The report for THIS attempt must have been written during
    THIS attempt.
    """
    if not slug:
        return None
    report_path = os.path.join("workspace", slug, "test_report.json")
    if not os.path.isfile(report_path):
        try:
            from django.conf import settings

            report_path = os.path.join(
                settings.PROJECT_ROOT, "workspace", slug, "test_report.json"
            )
        except Exception:
            pass
    if not os.path.isfile(report_path):
        return None
    if min_mtime is not None:
        try:
            _mtime = os.path.getmtime(report_path)
            if _mtime < min_mtime:
                logger.warning(
                    "_load_test_report: report mtime %.0f predates the current "
                    "test attempt (%.0f) — rejecting as stale",
                    _mtime, min_mtime,
                )
                return None
        except OSError:
            pass
    try:
        with open(report_path, encoding="utf-8") as f:
            data = json.loads(f.read())
        if isinstance(data, dict):
            # [wave-55 H9a] test_timestamp is a server-side stamp, not LLM
            # prose: the prompt used to ask the model to author an ISO-8601
            # time, so the field said whatever the model believed. The verdict
            # is the FILE — stamp it from the mtime the staleness gate already
            # trusts, overwriting whatever the report carried.
            try:
                from datetime import datetime
                from datetime import timezone as _tz

                data["test_timestamp"] = datetime.fromtimestamp(
                    os.path.getmtime(report_path), _tz.utc
                ).isoformat()
            except OSError as stamp_exc:
                logger.warning(
                    "_load_test_report: could not stamp test_timestamp from "
                    "%s mtime: %s",
                    report_path, stamp_exc,
                )
            return data
    except Exception as exc:
        logger.warning("_load_test_report: failed to parse %s: %s", report_path, exc)
    return None


def _attach_discovery_coverage(report: dict, slug: str) -> dict:
    """Deterministically attach the scraper's ``discovery_coverage`` to the test report.

    code_tester's LLM-written ``test_report.json`` does not reliably carry the
    ``discovery_coverage`` block the scraper emits in its output metadata. Read it
    from the test scrape's output file and inject it so the coverage-aware
    classifier (``route_after_testing._discovery_coverage_failure``) can see it.
    No-op when there is no output file or no block (url_list scrapers, Phase 1 not
    run) — keeps the gate dormant rather than erroring.
    """
    if not isinstance(report, dict) or not slug:
        return report
    try:
        from django.conf import settings

        root = settings.PROJECT_ROOT
    except Exception:
        root = "."
    workspace_dir = os.path.join(root, "workspace", slug)
    site_dir = os.path.join(root, "scrapers", slug)
    try:
        output_file = _find_newest_output(workspace_dir, site_dir, slug=slug)
    except Exception as exc:
        logger.debug("_attach_discovery_coverage: newest-output lookup failed: %s", exc)
        output_file = None
    if not output_file:
        return report
    try:
        cov = _read_discovery_coverage(output_file)
        # Guard: the newest output may be a --discover-only PROBE artifact, not
        # the real run's output. Pre-P0 (playwright closed-page bug) those
        # probes always wrote {found: 0, stop_reason: navigate_error}; picking
        # that up here downgraded healthy jobs via _COVERAGE_FAIL_STOP_REASONS.
        # [wave-24 W24-2] The phase TAG is authoritative: any output marked
        # metadata.phase == "discovery" is a --discover-only probe artifact —
        # its zero-coverage must never ride into the run's verdict (394: a
        # probe's empty_render block sailed past the old navigate_error-only
        # guard and read as a false HIGH over a proven 240-URL run). The
        # shape guard below stays for pre-tagging outputs.
        try:
            with open(output_file, errors="ignore") as _pf:
                _pdata = json.load(_pf)
        except Exception:
            _pdata = None
        if isinstance(_pdata, dict):
            from .nodes.route_after_testing import _is_discovery_output

            if _is_discovery_output(_pdata):
                logger.info(
                    "_attach_discovery_coverage: skipping --discover-only probe "
                    "artifact %s (metadata.phase=discovery)",
                    os.path.basename(output_file),
                )
                return report
        # A probe artifact is identifiable by empty products + a coverage block.
        if (
            isinstance(cov, dict)
            and int(cov.get("found") or 0) == 0
            and str(cov.get("stop_reason") or "") == "navigate_error"
        ):
            try:
                with open(output_file, errors="ignore") as _pf:
                    _pdata = json.load(_pf)
                if not (_pdata.get("products") or []):
                    logger.info(
                        "_attach_discovery_coverage: skipping empty discover-only "
                        "probe artifact %s (navigate_error/0 — pre-P0 probe shape)",
                        os.path.basename(output_file),
                    )
                    cov = None
            except Exception:
                pass
        if isinstance(cov, dict):
            report["discovery_coverage"] = cov
            logger.info(
                "_attach_discovery_coverage: attached (stop_reason=%s, found=%s, "
                "dims=%s/%s) from %s",
                cov.get("stop_reason"),
                cov.get("found"),
                cov.get("dimensions_iterated"),
                cov.get("dimensions_total"),
                os.path.basename(output_file),
            )
    except Exception as exc:
        logger.warning("_attach_discovery_coverage: failed to read %s: %s", output_file, exc)
    return report


def _attach_transient_render_evidence(report: dict, slug: str) -> dict:
    """Job-311: prove (or refute) a TRANSIENT site-side render block.

    The testing phase runs the draft several times. When the NEWEST output's
    discovery stopped with ``empty_render`` while an EARLIER output in the
    same phase carried real items, the draft+strategy demonstrably work and
    the empty run is a site-side soft-block window — not a wrong strategy.
    Attach that evidence so ``classify_test_failure`` re-tests the same draft
    instead of burning the strategy rung (job 311: by the time its strategy
    switch ran, the window had already passed — the post-mortem probe found
    12 URLs). No-op unless the newest output is a genuine empty_render.
    """
    if not isinstance(report, dict) or not slug or report.get("discovery_transient"):
        return report
    try:
        from django.conf import settings as _settings

        root = str(getattr(_settings, "PROJECT_ROOT", "."))
        ws_dir = os.path.join(root, "workspace", slug)
        outs = []
        for name in os.listdir(ws_dir) if os.path.isdir(ws_dir) else []:
            if name.startswith("output_") and name.endswith(".json"):
                p = os.path.join(ws_dir, name)
                try:
                    outs.append((os.path.getmtime(p), p))
                except OSError:
                    continue
        if not outs:
            return report
        outs.sort()
        _newest_path = outs[-1][1]
        newest_cov = {}
        try:
            from .nodes.run_execution import _read_discovery_coverage

            newest_cov = _read_discovery_coverage(_newest_path) or {}
        except Exception:
            newest_cov = {}
        if str(newest_cov.get("stop_reason") or "") != "empty_render":
            return report
        best_items = 0
        try:
            from .nodes.run_execution import _substantive_item_count

            for _mt, p in outs:
                best_items = max(best_items, _substantive_item_count(p))
        except Exception:
            best_items = 0
        if best_items <= 0:
            return report  # nothing ever worked — not transient evidence
        report["discovery_transient"] = {
            "suspected": True,
            "latest_stop_reason": "empty_render",
            "best_items": best_items,
            "outputs_seen": len(outs),
        }
        logger.warning(
            "_attach_transient_render_evidence: empty_render on newest output "
            "but an earlier output this phase carried %d items — transient "
            "render block suspected (job draft is NOT condemned)",
            best_items,
        )
    except Exception as exc:
        logger.debug("_attach_transient_render_evidence: skipped: %s", exc)
    return report


def _preserve_test_report(slug: str) -> None:
    """Copy test_report.json from LOCAL workspace to the File Master (scrapers analysis/)."""
    if not slug:
        return
    try:
        import src.artifacts as artifacts

        root = _get_project_root()
        src = os.path.join(root, "workspace", slug, "test_report.json")  # LOCAL
        if not os.path.isfile(src):
            return
        with open(src, "rb") as _f:
            _bytes = _f.read()
        dst_key = artifacts.scrapers_key(slug, "analysis", "test_report.json")
        artifacts.write(dst_key, _bytes)
        logger.info("_preserve_test_report: copied to %s", dst_key)
    except Exception as exc:
        logger.warning("_preserve_test_report: failed: %s", exc)


# [wave-32 D1] The writer's budget is counted in TOOL ROUNDS, not raw
# super-steps: langgraph's prebuilt loop burns ~3 super-steps per tool round
# (pre_model_hook + model + tool), so the old hard-coded 120 was only ~40
# rounds — 587's writer died on steps while its wall clock still had room.
# [wave-58 2a] 50 rounds → recursion_limit 152, and revolve 614 / wonderbly
# 616 inv2 both died mid-edit on "Recursion limit of 152 reached" (51 turns
# = 153 super-steps) with ZERO draft bytes — the step counter bound BELOW
# the wall clock it was never meant to outrun. 150 rounds (limit 452) puts
# GraphRecursionError far past anything the 1800-2700s wall clock can reach
# at the measured 15-160 s/turn: the wall clock is the backstop again.
# [wave-59 C5] 625 wonderbly still died on RecursionError BELOW its wall —
# the R2 window restoral (1800/2700) buys ~120 more turns than the 1200s
# pin did. 200 rounds (limit 602 ≈ 3070s at the measured 15 s/turn floor)
# keeps GraphRecursionError past the 2700s max wall for every window the
# operator can configure: the wall clock stays the backstop, the recursion
# floor stays theoretical. (Reclassification of fast-ceiling deaths was
# DROPPED in review — recursion-class stays recursion-class; wall-only
# keeps the T12 grant.)
_WRITER_ROUNDS = 200

AGENT_RECURSION_MAP: dict[str, int] = {
    "site_analyzer": 250,
    "product_analyzer": 200,
    # ARCHIVED: "navigation_agent": 200,
    "nav_skill_review": 60,
    "scraper_analyzer": 160,
    "code_writer": _WRITER_ROUNDS * 3 + 2,
    # ≈150 tool rounds (+2 margin). The REAL backstop is the wall clock
    # (WRITER_INVOKE_TIMEOUT — 1800s base extending to the WRITER_MAX_TIMEOUT
    # cap, never 900s) plus wave-32 C1's no-source termination; this number
    # only stops GraphRecursionError from firing mid-round — and [wave-58]
    # when it does fire anyway, `_writer_window_death` feeds the same ledger
    # the wall clock feeds.
    "code_tester": 120,
    # T1.7: dagster_converter was absent → ran at the default AGENT_RECURSION_LIMIT
    # (150) — which is how job 302 burned 34 LLM calls. Capped BELOW default like
    # its peers; the T0.2 wall is the real backstop.
    "dagster_converter": 120,
    "cleanup": 80,
    "skill_learner": 80,
}


class _ToolCallLogger(BaseCallbackHandler):
    """Write a SessionLog per tool call, in real time.

    Why this exists: agent tool calls are batch-persisted only AFTER
    ``agent.invoke()`` returns (``_persist_agent_logs``). During a long run
    (code_writer ~15 min) the only SessionLog entries are content-free heartbeats
    — the job *looks* idle/hung while actively working, which caused a healthy
    run to be misdiagnosed as a hang and cancelled. This callback writes a
    SessionLog on every ``on_tool_start`` so monitoring sees real progress
    (which tool, which args) as it happens, and can distinguish slow-but-working
    from a genuinely stuck LLM call. Generic — attached centrally in
    ``_agent_config`` so every agent benefits.
    """

    def __init__(self, job_id: int, agent_name: str) -> None:
        self.job_id = job_id
        self.agent_name = agent_name
        # [wave-30 W30-1] Monotonic activity stamp, read by the writer's
        # wall-clock waiter to distinguish "slow but working" from "stalled".
        # None until the FIRST tool fires: a writer still inside its opening
        # LLM turn has produced no observable work, so it must not buy an
        # extension — construction time is not activity. A float write is
        # atomic enough under the GIL; readers tolerate stale-by-one-call.
        self.last_activity: float | None = None
        # [wave-30 W30-6] In-memory trail of THIS invocation's real tool
        # calls. Return-value persistence (_persist_agent_logs) never sees
        # the calls of an abandoned invocation — it returns {"messages": []}
        # (job 569: ~42 real writer calls logged as zero, which read as "the
        # writer did nothing"). The abandon site in _invoke_agent_with_timeout
        # persists this list once, post-join.
        self.calls: list[dict] = []
        self.trail_persisted = False

    def on_tool_start(self, serialized, input_str, **kwargs) -> None:  # type: ignore[override]
        try:
            self.last_activity = time.monotonic()
            name = ""
            if isinstance(serialized, dict):
                name = serialized.get("name") or ""
            self.calls.append(
                {"name": name or "unknown", "args": str(input_str or "")[:140]}
            )
            from scraper.models import SessionLog

            # [wave-55 H9b] allocated under the job lock (see helper).
            with _session_seq_alloc(self.job_id) as alloc:
                SessionLog.objects.create(
                    job_id=self.job_id,
                    # P0-18: tool-call traces are NOT assistant messages. Writing
                    # them as ROLE_ASSISTANT polluted the agent-summary view (tool
                    # noise masqueraded as the agent's reasoning text). Use
                    # ROLE_SYSTEM so "assistant" means real LLM output only.
                    role=SessionLog.ROLE_SYSTEM,
                    agent=self.agent_name,
                    content=f"[TOOL] {name}: {(input_str or '')[:140]}",
                    seq=alloc(),
                )
        except Exception:
            # A logging callback must NEVER crash the agent it observes.
            pass


# ═══════════════════════════════════════════════════════════════════════════
# [wave-95 inner checkpoint-diet; line cites re-verified on langgraph 1.3.4 at
# wave-96 P4 — mechanism byte-identical] langgraph lends the PARENT graph's
# checkpointer to every subgraph through the task config's configurable
# (pregel/_algo.py:736/914/1093/1235 inject __pregel_checkpointer;
# pregel/main.py:873 _resolve_checkpointer prefers it over self.checkpointer).
# A react agent invoked with that key present runs as a CHECKPOINTED subgraph:
# every inner superstep re-serializes the cumulative inner message history
# into checkpoint_blobs (job-706: 620MB, quadratic in inner steps). Stripping
# exactly this ONE key makes _resolve_checkpointer fall back to
# self.checkpointer (None for our create_react_agent builds) → a plain
# in-memory run with zero checkpoint rows. Observability survives: SessionLog
# tool-calls (_ToolCallLogger), [MODEL] rows and [LLM-CACHE] lines are
# DB/log-side and independent of checkpoints. Resume reads only ever use the
# OUTER config (LangGraphService.get_config), so outer interrupt/resume is
# untouched.
# Deliberately NOT stripped (verified in langgraph 1.2.24 AND 1.3.4 source):
# - checkpoint_ns: REQUIRED index at _loop.py:396/436 (scratchpad
#   subgraph_counter) and _retry.py:627 (ParentCommand) — stripping it can
#   KeyError.
# - checkpoint_map / checkpoint_id: consulted only downstream of a non-None
#   checkpointer (_loop.py:443-444/469 region).
# - __pregel_task_id / __pregel_scratchpad: load-bearing — _loop.py:376
#   derives is_nested from __pregel_task_id PRESENCE; the scratchpad drives
#   the multi-invoke namespace extension. Never strip these.
# - thread_id: inert without a checkpointer; kept.
_INNER_CHECKPOINT_STRIP_KEYS: tuple[str, ...] = ("__pregel_checkpointer",)


def _agent_config(config: RunnableConfig, agent_name: str = "") -> RunnableConfig:
    """Create a config copy with a higher recursion limit for react agents.

    React agents make many tool-call rounds (each round = 1 recursion step).
    The default limit of 25 is too low for browsing-heavy agents like
    site_analyzer.  Per-agent limits are set in AGENT_RECURSION_MAP.

    Also attaches ``_ToolCallLogger`` (real-time tool-call SessionLog entries)
    when ``job_id`` is present in the config metadata, so long agent runs don't
    look idle. [progress-visibility fix]

    Also strips ``__pregel_checkpointer`` from configurable so inner react
    agents run checkpoint-free (see _INNER_CHECKPOINT_STRIP_KEYS). [wave-95]
    """
    limit = AGENT_RECURSION_MAP.get(agent_name, AGENT_RECURSION_LIMIT)
    agent_cfg = {**config}
    # [wave-95 inner checkpoint-diet] `{**config}` is SHALLOW: agent_cfg
    # ["configurable"] is the PARENT task's configurable dict object — the same
    # dict every sibling consumer of this node config reads. Rebuild a NEW
    # dict; never mutate in place, or the outer graph would lose the
    # checkpointer it needs for its own supersteps + resume.
    _cfg = agent_cfg.get("configurable")
    if isinstance(_cfg, dict) and any(
        k in _cfg for k in _INNER_CHECKPOINT_STRIP_KEYS
    ):
        agent_cfg["configurable"] = {
            k: v for k, v in _cfg.items() if k not in _INNER_CHECKPOINT_STRIP_KEYS
        }
    agent_cfg["recursion_limit"] = limit
    # Real-time tool-call logging: job_id is placed in config metadata by
    # LangGraphService.get_config, so it propagates to every node. Attaching
    # here (not per-invoke-site) covers all agents in one place.
    job_id = (config.get("metadata") or {}).get("job_id") if isinstance(config, dict) else None
    if job_id:
        # P0-18: Canonicalize the agent name to the hyphenated display form
        # (matching _persist_agent_logs). Without this, _ToolCallLogger writes
        # underscore names (code_writer) while _persist_agent_logs writes
        # hyphen names (code-writer) — splitting every agent into two DB
        # buckets. AGENT_PROMPT_MAP maps underscore → hyphen stem.
        from .subagents import AGENT_PROMPT_MAP
        _display_name = AGENT_PROMPT_MAP.get(agent_name, agent_name)
        cb = _ToolCallLogger(int(job_id), _display_name)
        # Circuit-breaker observation: records per-LLM-call success/failure so
        # a stalling model trips the breaker (llm_breaker) and traffic routes
        # to ZAI_FALLBACK_MODEL. Attached here so every agent's LLM calls feed it.
        from .llm_breaker import CircuitBreakerCallback

        cb_breaker = CircuitBreakerCallback()
        existing = agent_cfg.get("callbacks")
        # config["callbacks"] can be: None, a list of handlers, OR a
        # BaseCallbackManager (langgraph passes one; it's NOT iterable — calling
        # list() on it raises TypeError). Normalise to a flat handler list so
        # langgraph's run-tracking handlers are preserved alongside ours.
        if existing is None:
            agent_cfg["callbacks"] = [cb, cb_breaker]
        elif isinstance(existing, list):
            agent_cfg["callbacks"] = [*existing, cb, cb_breaker]
        elif isinstance(existing, BaseCallbackManager):
            agent_cfg["callbacks"] = [*existing.handlers, cb, cb_breaker]
        else:
            agent_cfg["callbacks"] = [existing, cb, cb_breaker]
    return agent_cfg


# ═══════════════════════════════════════════════════════════════════════════
# Agent wrapper nodes — bridge between deterministic graph and react agents
# ═══════════════════════════════════════════════════════════════════════════

PHASE_MAP: dict[str, str] = {
    "site_analyzer": "site_analysis",
    # ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
    # "navigation_explore": "navigation_explore",
    # "navigation_agent": "navigation_agent",
    # "navigation_synthesize": "navigation_synthesize",
    # ═══ END ARCHIVED ═══
    # Must stay the ENUM TOKEN (Step.phase choices + sync API Phase schema) —
    # the display string "Browser Navigation" (pre-0035) wrote schema-invalid
    # values to Step.phase and forked a duplicate row from the seeded one.
    "browser_traverse": "browser_traverse",
    "nav_skill_review": "navigation_skill_review",
    "product_analyzer": "product_analysis",
    "scraper_analyzer": "scraper_analysis",
    "code_writer": "code_generation",
    "code_tester": "testing",
    "cleanup": "cleanup",
    "skill_learner": "skill_learning",
    "dagster_converter": "dagster_converter",
    "store_job_listings": "store_job_listings",
}


import threading  # noqa: E402 — late import deliberate (import-order contract)


class _HeartbeatHandle:
    """Per-invocation heartbeat state.

    Holds a stop flag + the live timers so ``_stop_heartbeat`` can cancel
    EVERY rescheduled timer (not just the initial one) AND signal ``_beat`` to
    stop rescheduling. Per-invocation (not a module-global list) so the
    concurrency=2 worker's two in-flight jobs don't clobber each other's timers.
    """

    __slots__ = ("stop", "timers", "beats")

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.timers: list = []
        self.beats = 0


# M4: hard cap on the self-rescheduling chain. Even with the F5 try/finally
# at every call site, a future copy-pasted site (the pattern has already been
# pasted five times) or a worker-level kill could leave the chain immortal —
# job 333's leaked timer wrote DB rows every 5 minutes for days. 60 beats at
# the default 300s interval ≈ 5h; at the execution interval (240s) ≈ 4h.
_HEARTBEAT_MAX_BEATS = 60


def _start_heartbeat(
    job_id: int, agent_name: str, interval: int = 300,
    prefix: str = "[HEARTBEAT]",
    beat_budget: int | None = None,
) -> _HeartbeatHandle:
    """Start a background heartbeat that writes a SessionLog entry every
    ``interval`` seconds during long agent executions.

    The watchdog kills jobs with no SessionLog activity for 15+ minutes.
    LLM agents (code_writer, site_analyzer, etc.) are blocking calls that
    can run 15+ minutes without producing SessionLog entries. This heartbeat
    keeps the watchdog informed.

    ``prefix`` selects the watchdog treatment: ``[HEARTBEAT]`` rows are
    EXCLUDED from the stuck-job activity check (a leaked timer chain must
    not mask a dead agent — see cleanup_stuck_jobs), while run_execution
    passes ``[EXEC-ALIVE]`` so its rows COUNT: execution liveness is
    independently bounded (EXECUTION_STALL_TIMEOUT/EXECUTION_TIMEOUT and
    the /scrape timeouts), so an [EXEC-ALIVE] row can only rescue a
    genuinely-live 30+ min scrape — never mask a hang. Without this, a
    healthy long scrape whose only signal is heartbeats gets SIGKILLed
    as "crashed" the moment the watchdog is revived.

    ``beat_budget`` [wave-14 job-133] — the phase's own deadline in seconds
    (e.g. run_scraper's floored browser-dispatch bound). When given, the
    interval shrinks to ``max(30, beat_budget // 3)`` (never LONGER than the
    caller's ``interval``) so at least two beats land INSIDE the bounded
    window. A death mid-dispatch is then provable from the row sequence
    ("started" row present, later beats absent) instead of being
    indistinguishable from "the first beat wasn't due yet".

    The FIRST beat fires synchronously at t=0 and writes a "started" row:
    it stamps the dispatch moment, so postmortems can tell "dispatch began
    and the process died inside the run" from "the run never started".

    Returns a ``_HeartbeatHandle`` that must be passed to ``_stop_heartbeat``
    when the agent finishes. The handle's stop flag is what actually ends the
    chain — ``_beat`` checks it before rescheduling, so cancellation is reliable
    even if a beat fires mid-cancel.

    M4 belt-and-braces: the chain self-terminates after _HEARTBEAT_MAX_BEATS
    beats OR when the job reaches a terminal status — so no leak path can
    run forever even if _stop_heartbeat is never called.
    """
    handle = _HeartbeatHandle()

    if beat_budget is not None and beat_budget > 0:
        interval = min(interval, max(30, beat_budget // 3))

    def _beat() -> None:
        if handle.stop.is_set():
            return
        # M4: self-cap — an immortal chain is worse than a missing heartbeat.
        handle.beats += 1
        if handle.beats > _HEARTBEAT_MAX_BEATS:
            logger.warning(
                "heartbeat for job %s (%s) exceeded %d beats — self-terminating",
                job_id, agent_name, _HEARTBEAT_MAX_BEATS,
            )
            return
        _first = handle.beats == 1
        _job_terminal = False
        try:
            from scraper.models import ScrapeJob, SessionLog

            _job_terminal = job_id in () or ScrapeJob.objects.filter(
                pk=job_id, status__in=(
                    ScrapeJob.STATUS_COMPLETED, ScrapeJob.STATUS_FAILED,
                    ScrapeJob.STATUS_CANCELLED, ScrapeJob.STATUS_CAPTCHA_BLOCKED,
                    ScrapeJob.STATUS_AKAMAI_BLOCKED,
                ),
            ).exists()
            if not _job_terminal:
                # [wave-55 H9b] allocated under the job lock (see helper) —
                # this Timer thread races the agent loop's batch flush.
                with _session_seq_alloc(job_id) as alloc:
                    _content = (
                        f"{prefix} Agent {agent_name} started (beat every {interval}s)"
                        if _first
                        else f"{prefix} Agent {agent_name} still running..."
                    )
                    SessionLog.objects.create(
                        job_id=job_id,
                        role=SessionLog.ROLE_SYSTEM,
                        agent=agent_name,
                        content=_content,
                        seq=alloc(),
                    )
        except Exception as exc:
            # [wave-14 job-133] A silently-swallowed beat failure made the
            # heartbeat's OWN health unobservable — "beat didn't fire" and
            # "beat's DB write failed" were indistinguishable in postmortems.
            logger.warning(
                "heartbeat for job %s (%s) beat %d failed: %s",
                job_id, agent_name, handle.beats, exc,
            )
        if handle.stop.is_set() or _job_terminal:
            return
        # Re-check before rescheduling — _stop_heartbeat may have fired while
        # the SessionLog write was in flight.
        if handle.stop.is_set():
            return
        timer = threading.Timer(interval, _beat)
        timer.daemon = True
        handle.timers.append(timer)
        timer.start()

    _beat()  # t=0 beat — stamps the start moment synchronously
    return handle


def _stop_heartbeat(handle: _HeartbeatHandle | None) -> None:
    """Stop the heartbeat: set the stop flag (any in-flight ``_beat`` won't
    reschedule) and cancel every live timer.

    The old version cancelled only the INITIAL timer and then ``clear()``-ed a
    shared module-global list — which (a) left the self-rescheduled timers
    firing forever (an immortal chain that masked agent hangs from the watchdog
    AND was ~30% of all SessionLog writes), and (b) under concurrency=2 let one
    job's stop clear another job's timers. The per-handle stop flag fixes both.
    """
    if handle is None:
        return
    handle.stop.set()
    for t in handle.timers:
        try:
            t.cancel()
        except Exception:
            pass
    handle.timers.clear()


def _notify_phase(job_id: int, node_name: str, status: str) -> None:
    phase = PHASE_MAP.get(node_name, node_name)
    try:
        from django.utils import timezone
        from scraper.models import ScrapeJob, Step

        job = ScrapeJob.objects.get(pk=job_id)
        step, _ = Step.objects.get_or_create(job=job, phase=phase)
        step.status = status
        # Latest-attempt span: a "running" (re)start opens a fresh span, so a
        # retried phase shows its LAST run's duration instead of the union of
        # every attempt (the job-46 double-booking bug — "118m" that was
        # really two attempts summed). done/failed/skipped close the span;
        # a running with no prior start still gets one (backstop).
        if status == "running":
            step.started_at = timezone.now()
            step.completed_at = None
        elif not step.started_at:
            step.started_at = timezone.now()
        if status in ("done", "failed", "skipped"):
            step.completed_at = timezone.now()
        step.save()
    except Exception as exc:
        logger.warning("_notify_phase(%s, %s): %s", node_name, status, exc)

    try:
        from scraper.services import LangGraphService

        LangGraphService._publish_redis(
            job_id, {"type": "step", "phase": phase, "status": status}
        )
    except Exception:
        pass
    # Partner event (async_api.yaml JobPhaseUpdated) — the single phase
    # choke point, so every phase transition fans out. Best-effort: emit's
    # own gate skips non-partner jobs. (job is re-fetched: the Step block
    # above may have failed before assigning it.)
    try:
        from scraper.events import emit as _emit
        from scraper.models import ScrapeJob

        pjob = ScrapeJob.objects.filter(pk=job_id).first()
        if pjob is not None:
            _emit(pjob, "job.phase.updated",
                  {"phase": phase, "phase_status": status})
    except Exception:
        pass


# [wave-55 H9b] SessionLog seq allocation. The writers used to read
# ``SessionLog.objects.filter(job_id=...).count()`` — a count of SURVIVING
# rows, not the highest number handed out — so two writers that read it
# together (the heartbeat Timer thread vs the agent loop's batch flush) wrote
# the same seq, and the job log, which pages on ``seq__gt=since_seq``
# (views.py:1434), never delivered the row that landed behind the cursor.
_SESSION_SEQ_LOCK = threading.Lock()


@contextmanager
def _session_seq_alloc(job_id: int):
    """Serialize SessionLog writes for one job; yields a seq allocator.

    Usage — every writer creates its rows INSIDE the block, so a concurrent
    writer cannot observe a seq until the rows holding it are committed:

        with _session_seq_alloc(job_id) as alloc:
            SessionLog.objects.create(..., seq=alloc())

    The number comes from ``max(seq) + 1`` under the job-row lock (a deleted
    row rewinds a count(), never a high-water mark); the process-local lock
    makes the read-then-write pair atomic for the in-process racers the
    heartbeat and the batch flush actually are. Threads outside this process
    are serialized by the SELECT ... FOR UPDATE (a no-op on SQLite, where the
    process lock is the whole story). When there is no lockable row or no
    reachable DB (a stand-in manager in a unit test, a purged job) the helper
    degrades to the process lock alone — the audit's racers were threads of
    one worker anyway — and never to a shared counter.
    """
    from django.db import transaction
    from django.db.models import Max
    from scraper.models import ScrapeJob, SessionLog

    with _SESSION_SEQ_LOCK:
        candidate = transaction.atomic()
        txn = None
        try:
            candidate.__enter__()
            ScrapeJob.objects.select_for_update().only("pk").get(pk=job_id)
            txn = candidate
        except Exception:
            try:
                candidate.__exit__(None, None, None)
            except Exception:
                pass
        try:
            last = (
                SessionLog.objects.filter(job_id=job_id).aggregate(
                    _top=Max("seq")
                )["_top"]
                or 0
            )
        except Exception:
            # A stand-in manager (unit fakes) answers only filter/count/
            # create; real Django answers aggregate() or raises a DB error.
            # Either way alloc() still counts up under the lock.
            try:
                last = SessionLog.objects.filter(job_id=job_id).count()
            except Exception:
                last = 0
        next_seq = last + 1

        def alloc() -> int:
            nonlocal next_seq
            seq = next_seq
            next_seq += 1
            return seq

        try:
            yield alloc
        finally:
            if txn is not None:
                txn.__exit__(None, None, None)


def _log_event_row(job_id: int, agent: str, content: str) -> None:
    """One SessionLog row for a deterministic phase event (no agent loop).

    [jobs 83/88 RCA] browser_traverse — whose result IS the discovery
    contract every downstream phase leans on (working_url, listing_url,
    rendering_verified, items_per_page) — used to emit ZERO log rows, so
    neither RCA could be read from the job log at all.
    """
    try:
        from scraper.models import SessionLog

        # [wave-55 H9b] allocated under the job lock (see helper).
        with _session_seq_alloc(job_id) as alloc:
            SessionLog.objects.create(
                job_id=job_id,
                role=SessionLog.ROLE_SYSTEM,
                agent=agent,
                content=content[:4000],
                seq=alloc(),
            )
    except Exception:
        pass


def _loop_breaker_row(breaker_class: str, breaker_err: str) -> str:
    """[w6h W3] Payload of the ``[LOOP-BREAKER]`` SessionLog row (the
    ``"[LOOP-BREAKER] "`` prefix is part of the emission site, not this
    builder, so the grep-anchor lives where the row is emitted).

    A breaker-killed writer window must be VISIBLE by class: 695's five
    dead windows surfaced only as bare ``[MODEL] ok=0`` rows (the breaker
    classes deliberately unmatched by _writer_window_death — non-strikes),
    so the RCA needed md5 archaeology over [TOOL] rows to even name what
    killed W1. This row names the class and the salvage contract (telemetry
    only — routing is owned by the existing draft-exists arm, which already
    hands breaker deaths to the tester).
    """
    return (
        f"{breaker_class} terminated the writer window "
        f"({str(breaker_err)[:160]}) — draft-protection proceeds to test"
    )


def _validated_sample_evidence(
    root: str, slug: str, job_url: str
) -> tuple[int, str]:
    """[w6h W3 S2 R3] Read the salvage's OWN sample output as evidence.

    Called ONLY at real salvage merge points (converge finisher /
    escalation / strike-2 draft-finisher — the sites that just ran the
    draft's verification sample). Returns ``(count, fallback_url)``:

    - ``count`` — rows in the newest output file; 0 when there is nothing
      readable (no salvage output → no evidence → the guard cannot arm).
    - ``fallback_url`` — the sample's DISTINCT same-domain ``src_url``, ''
      when absent, cross-domain (F17 parity), or ambiguous (several
      distinct values).

    Sourcing rules (both load-bearing for job 695):
    - via ``_find_newest_output`` over ``workspace/{slug}/`` ONLY — the
      finisher's sample lands there by construction (SCRIPT_DIR); the
      ``scrapers/`` tree holds PRIOR jobs' outputs whose bigger row counts
      would dominate F16's substantive-first ranking and stamp stale
      evidence. ``mtime_floor=0.0`` bypasses the File-Master fallback so a
      missing workspace read can never fetch stale remote content.
    - the URL comes from the sample output itself — NEVER from
      ``_distinct_same_domain_listing``/navigation promotions (695's
      persisted promotion was a stale slab-chair PDP while the sample had
      just extracted 5 rows from the corrected listing).
    """
    try:
        out = _find_newest_output(
            os.path.join(root, "workspace", slug), mtime_floor=0.0
        )
        if not out or not os.path.isfile(out):
            return 0, ""
        with open(out, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except Exception:
        return 0, ""
    rows: list = []
    if isinstance(data, dict):
        for val in data.values():
            if isinstance(val, list) and val and isinstance(val[0], dict):
                rows = val
                break
    if not rows:
        return 0, ""
    try:
        from .nodes.run_execution import _registrable_of

        job_reg = _registrable_of(job_url or "")
    except Exception:
        job_reg = ""
    distinct: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        u = str(row.get("src_url") or "").strip()
        if not u:
            continue
        if job_reg and (_registrable_of(u) or "") != job_reg:
            continue
        if u not in distinct:
            distinct.append(u)
    return len(rows), (distinct[0] if len(distinct) == 1 else "")


def _s2_tester_exit(update: dict, state: dict, report: Any) -> None:
    """[w6h W3 S2 R2/R4] The tester-exit half of the validated-sample
    evidence guard — the STATE-MUTATING seam (the router returns plain
    strings and cannot write state, so arming/consumption live here, on
    every ``_invoke_code_tester`` exit).

    Two arms, mutually exclusive:

    - CONSUME (once-only, R2): this invocation ran WITH the override armed
      — its runs were the contradicted-empty retest. Consume the stamp and
      the override whatever the retest concluded, so a stale stamp can
      mis-route at most that single cycle and the retest cannot re-arm
      itself.
    - ARM: a live stamp + the guard's OWN reason (an env-gated empty
      contradicted by the validated sample — re-derived through
      ``classify_test_failure`` so arming keys on the exact condition the
      router acts on, never on just any retest) + a sourced fallback URL →
      arm ``tester_listing_fallback`` for the NEXT tester invocation. The
      stamp itself is left untouched here: the router's guard still fires
      on it this cycle.
    """
    try:
        state = state or {}
        if str(state.get("tester_listing_fallback") or "").strip():
            update["tester_listing_fallback"] = ""
            if int(state.get("draft_sample_validated_count") or 0) > 0:
                update["draft_sample_validated_count"] = 0
                update["draft_sample_fallback_url"] = ""
                _log_event_row(
                    state.get("job_id", 0), "code_tester",
                    "[S2-STAMP-CONSUMED] armed contradicted-empty retest "
                    "ran; validated-sample evidence consumed (one-shot)",
                )
            return
        stamp = int(state.get("draft_sample_validated_count") or 0)
        if stamp <= 0 or not isinstance(report, dict):
            return
        from .nodes.route_after_testing import classify_test_failure

        _sa = state.get("scraper_analysis")
        strat = (_sa.get("strategy") or "") if isinstance(_sa, dict) else ""
        action, reason = classify_test_failure(report, strat, state)
        if action != "retest" or "validated sample" not in reason:
            return
        fallback = str(state.get("draft_sample_fallback_url") or "").strip()
        if not fallback:
            return
        update["tester_listing_fallback"] = fallback
        _log_event_row(
            state.get("job_id", 0), "code_tester",
            f"[S2-FALLBACK-ARMED] gated empty contradicted by validated "
            f"sample ({stamp} rows) — arming once-only listing override "
            f"{fallback[:80]}",
        )
    except Exception:
        pass


def _log_writer_embed_row(agent: object, job_id: Any) -> None:
    """[wave-25e E0] One ``[WRITER-EMBED]`` SessionLog row per writer
    invocation that carried a template embed.

    The sizes were measured at agent-BUILD time (``subagents._build_agent``
    sets ``_embed_stats``); this node-side write pairs them with the job so
    embed-size telemetry accrues from the job log alone — the baseline E2's
    flip is judged against. Best-effort: telemetry never changes the flow.
    """
    try:
        stats = getattr(agent, "_embed_stats", None)
        if not stats:
            return
        _log_event_row(
            job_id, "code_writer",
            "[WRITER-EMBED] mode={mode} template={template} "
            "embed={embed_chars:,} system_prompt={system_prompt_chars:,} chars"
            .format(**stats),
        )
    except Exception:
        pass


def _budget_setting(name: str, default: int) -> int:
    """Budget/timeout constant, env-overridable via Django settings.

    Lets the Phase-1 gate tune per-agent budgets from measured per-step latency
    WITHOUT a code change. The structural mismatch to fix: PRODUCT_ANALYSIS_BUDGET
    (recursion steps) × ~per-step latency can exceed _AGENT_INVOKE_TIMEOUT (the
    wall-clock cap), so the wall-clock abandons mid-budget → empty result →
    budget-escalation cascade. Tuning lowers the budget to fit, NOT raises the
    wall-clock (which would widen the leaked-thread window).
    """
    try:
        from django.conf import settings

        return int(getattr(settings, name, default))
    except Exception:
        return default


SITE_ANALYSIS_BUDGET = _budget_setting("SITE_ANALYSIS_BUDGET", 10)
SITE_ANALYSIS_BUDGET_EXTENDED = _budget_setting("SITE_ANALYSIS_BUDGET_EXTENDED", 20)
SITE_ANALYSIS_MAX_BUDGET = _budget_setting("SITE_ANALYSIS_MAX_BUDGET", 50)
PRODUCT_ANALYSIS_BUDGET = _budget_setting("PRODUCT_ANALYSIS_BUDGET", 50)
PRODUCT_ANALYSIS_BUDGET_EXTENDED = _budget_setting("PRODUCT_ANALYSIS_BUDGET_EXTENDED", 70)
PRODUCT_ANALYSIS_MAX_BUDGET = _budget_setting("PRODUCT_ANALYSIS_MAX_BUDGET", 70)
MAX_OUTER_RETRIES = _budget_setting("MAX_OUTER_RETRIES", 2)

MAX_RETRY_SUMMARY_CHARS = 8000


def _read_json_artifact(root: str, slug: str, filename: str) -> dict[str, Any]:
    path = os.path.join(root, "workspace", slug, filename)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _get_project_root() -> str:
    try:
        from django.conf import settings

        if hasattr(settings, "PROJECT_ROOT"):
            return str(settings.PROJECT_ROOT)
    except Exception:
        pass
    return os.getcwd()


def _archive_existing_scraper(slug: str) -> str | None:
    """Archive the current scraper.py before cleanup overwrites it.

    Returns the archive KEY (or None if there was nothing to archive) so the
    caller can restore the prior good scraper on a failed run. Artifacts live in
    the File Master (cross-service); keys are logical ``scrapers/{slug}/...``.
    """
    if not slug:
        return None
    try:
        from datetime import datetime
        from datetime import timezone as dt_timezone

        import src.artifacts as artifacts

        prod_key = artifacts.scrapers_key(slug, "scraper.py")
        if not artifacts.exists(prod_key):
            return None
        ts = datetime.now(dt_timezone.utc).strftime("%Y-%m-%d_%H%M%S")
        archive_name = f"scraper-{slug}-{ts}.py"
        archive_key = artifacts.scrapers_key(slug, archive_name)
        artifacts.write(archive_key, artifacts.read(prod_key))
        logger.info("_archive_existing_scraper: archived → %s", archive_name)
        return archive_key
    except Exception as exc:
        logger.warning("_archive_existing_scraper: failed: %s", exc)
        return None


def _record_writer_memory(state: dict, *, outcome: str) -> None:
    """[wave-29 B1/B2] Best-effort per-site writer-memory capture.

    Failure entries land at the cleanup junction (next to
    _archive_failure_evidence — both read the same workspace report the next
    job's setup would otherwise wipe); success entries at the skill_learner
    junction (SUCCESS-only guard already applied by the caller). Notes are
    composed ONLY from deterministic report fields (crash class, exception
    name, remediation target, item count) — never free LLM text — and
    sanitize_note bans URLs mechanically. Memory is advisory: this helper
    NEVER raises (a failed write must not fail a job).
    """
    try:
        slug = str(state.get("site_slug") or "")
        job_id = int(state.get("job_id") or 0)
        if not slug or job_id <= 0:
            return
        import src.writer_memory as wmem

        report: dict = {}
        try:
            report_path = os.path.join(
                _get_project_root(), "workspace", slug, "test_report.json"
            )
            if os.path.isfile(report_path):
                with open(report_path, encoding="utf-8") as _f:
                    _loaded = json.load(_f)
                if isinstance(_loaded, dict):
                    report = _loaded
        except Exception as exc:
            logger.debug("_record_writer_memory: report read skipped: %s", exc)

        strategy = str((state.get("scraper_analysis") or {}).get("strategy") or "")
        item_count = state.get("product_count")
        probe_method = str(
            ((state.get("probe_result") or {}).get("connectivity") or {}).get(
                "method_that_worked"
            )
            or ""
        )
        platform = str((state.get("site_analysis") or {}).get("platform") or "")

        # [wave-56 F4] books 579: cleanup stamped outcome=success over a
        # zero-item run (the false SUCCESS rode through the gates). Zero rows
        # is not a success — the entry lands as an honest zero-yield failure
        # so cross-job memory and the retry fingerprint never celebrate an
        # empty extraction.
        _zero_yield_success = outcome == "success" and not (item_count or 0)
        if _zero_yield_success:
            outcome = "failure"
        failure_class = wmem.derive_failure_class(report) if outcome != "success" else None
        if outcome == "success":
            note = f"completed with {item_count or 0} items via {strategy or 'unknown strategy'}"
        elif _zero_yield_success:
            note = f"zero-yield execution: 0 items via {strategy or 'unknown strategy'}"
        else:
            parts = wmem.fingerprint_parts(report)
            exc = parts.get("exception") or ""
            detail = exc or ", ".join(parts.get("issue_types") or []) or failure_class
            target = parts.get("target") or ""
            note = f"{failure_class}: {detail}" + (f" (target {target})" if target else "")
        wmem.upsert_memory(
            slug,
            entry={
                "job_id": job_id,
                "outcome": outcome,
                "strategy": strategy,
                "item_count": item_count or 0,
                "failure_class": failure_class,
                "remediation_fp": wmem.structural_fingerprint(report),
                "fp_parts": wmem.fingerprint_parts(report),
                "probe_method": probe_method,
                "note": note,
            },
            probe_fingerprint={"method": probe_method, "platform": platform},
        )
        logger.info(
            "_record_writer_memory: %s entry for %s (job %s)", outcome, slug, job_id
        )
    except Exception as exc:
        logger.warning("_record_writer_memory: skipped (%s)", exc)


def _archive_failure_evidence(slug: str, job_id: int, execution_status: str) -> None:
    """[pillowtalk gap → jobs 71/76 RCA] Keep a FAILED job's test report.

    On non-SUCCESS, copy ``workspace/{slug}/test_report.json`` to the File
    Master as ``scrapers/{slug}/analysis/test_report-{job_id}.json`` — the
    workspace is wiped by the next job's setup, and both job-71/job-76
    post-mortems had to reconstruct the cascade from truncated session logs
    because the report was gone. Corrupt-guarded like every FM publish.
    SUCCESS skips (the tracker flow already publishes the report).
    """
    if not slug or execution_status == "SUCCESS":
        return
    try:
        import src.artifacts as artifacts

        from .tools.filesystem_tools import guard_json_bytes

        root = _get_project_root()
        report = os.path.join(root, "workspace", slug, "test_report.json")
        if not os.path.isfile(report):
            return
        with open(report, "rb") as _f:
            _bytes = _f.read()
        _guarded, _note = guard_json_bytes(_bytes)
        if _guarded is None:
            logger.error(
                "_archive_failure_evidence: test_report.json is corrupt and "
                "unrepairable (%s) — SKIPPED (job %s)", _note, job_id,
            )
            return
        if _note:
            logger.warning(
                "_archive_failure_evidence: test_report.json was corrupt — "
                "archiving REPAIRED version (%s, job %s)", _note, job_id,
            )
        artifacts.write(
            artifacts.scrapers_key(slug, "analysis", f"test_report-{job_id}.json"),
            _guarded,
        )
        logger.info(
            "_archive_failure_evidence: test_report.json → scrapers/%s/analysis/ "
            "(job %s, execution_status=%s)", slug, job_id, execution_status,
        )
    except Exception as exc:
        logger.warning("_archive_failure_evidence: failed: %s", exc)


def _promotion_item_count(output_file: str | None, raw_count) -> int | None:
    """The count the promotion decision should see: substantive, fallback raw.

    [wave-68 690 RCA] The job-77 zero-yield promotion guard keyed on the RAW
    execution count — 690's "SUCCESS" carried 30 title-only rows (every row
    bookkeeping-only, exactly what finalize recorded as pc=0), sailed past
    the guard, and the known-broken draft CLOBBERED the site's good
    production scraper. Promotion now reads the same ground truth finalize
    does (``scraper.tasks._override_count_items`` → ``has_substantive_field``,
    wave-49 F1, written-fetch-failure invariant included): raw 30 /
    substantive 0 must read as ZERO so the guard holds the good scraper.

    Any surprise (missing file, unparsable JSON, no rows list, import
    failure) → the legacy raw count.
    """
    if not output_file or not os.path.isfile(output_file):
        return raw_count
    try:
        import json as _json

        from scraper.tasks import _override_count_items

        with open(output_file, encoding="utf-8") as fh:
            data = _json.load(fh)
        rows = None
        for key in (
            "products", "jobs", "articles", "results", "items", "threads", "pages",
        ):
            val = data.get(key) if isinstance(data, dict) else None
            if isinstance(val, list):
                rows = val
                break
        if rows is None:
            return raw_count
        return _override_count_items(rows)
    except Exception:
        return raw_count


def _promote_scraper(
    slug: str, job_id: int, execution_status: str, archive_key: str | None,
    product_count: int | None = None,
) -> str | None:
    """Deterministic, failure-safe scraper finalization (replaces the LLM cp).

    1. Always copy this job's LOCAL ``workspace/{slug}/scraper_draft.py`` to a
       per-job File Master key ``scrapers/{slug}/jobs/scraper-{job_id}.py``
       (attributed, survives later jobs).
    2. Promote to production ``scrapers/{slug}/scraper.py`` ONLY on SUCCESS. On
       non-success, leave production untouched and restore the prior good scraper
       from the archive key (defends against any stray clobber).
       [job-77] SUCCESS with an explicit 0-item count does NOT promote either —
       execution ran, extracted nothing, and the dead draft still became the
       site's production scraper.py (verified byte-identical in prod FM). A
       scraper that extracts nothing under execution conditions must not stand
       in for a working one. Unknown count (None) keeps the legacy behavior.

    Returns the per-job scraper KEY (or None if no draft was produced). The draft
    read is local (workspace stays on the worker); all scrapers/ writes go to FM.
    """
    if not slug:
        return None
    try:
        import src.artifacts as artifacts

        root = _get_project_root()
        draft = os.path.join(root, "workspace", slug, "scraper_draft.py")  # LOCAL
        per_job_key = artifacts.scrapers_key(slug, "jobs", f"scraper-{job_id}.py")
        prod_key = artifacts.scrapers_key(slug, "scraper.py")

        promoted = None
        if os.path.isfile(draft):
            with open(draft, "rb") as _f:
                _draft_bytes = _f.read()
            artifacts.write(per_job_key, _draft_bytes)
            promoted = per_job_key
            logger.info("_promote_scraper: per-job copy → jobs/scraper-%s.py", job_id)

        if execution_status == "SUCCESS" and product_count == 0:
            logger.warning(
                "_promote_scraper: SUCCESS but 0 items extracted — NOT promoting "
                "a zero-yield draft to production scraper.py (job %s) [job-77]",
                job_id,
            )
        elif execution_status == "SUCCESS":
            if promoted:
                artifacts.write(prod_key, artifacts.read(per_job_key))
                logger.info(
                    "_promote_scraper: SUCCESS → promoted to scraper.py (job %s)", job_id
                )
        else:
            # Non-success: do NOT promote the (possibly broken) draft. Restore
            # the prior good production scraper if anything clobbered it.
            if archive_key and artifacts.exists(archive_key) and artifacts.exists(prod_key):
                artifacts.write(prod_key, artifacts.read(archive_key))
                logger.info(
                    "_promote_scraper: non-SUCCESS → restored scraper.py from archive (job %s)",
                    job_id,
                )
            logger.info(
                "_promote_scraper: non-SUCCESS (execution_status=%s) → production "
                "scraper.py left as-is (job %s)",
                execution_status, job_id,
            )
        # Partner events (async_api.yaml): scraper_ready fires IN-GRAPH at
        # promotion on SUCCESS (not reconciler-late — the spec's artifact
        # ordering places it between sample and output). Best-effort;
        # emit's gate skips non-partner jobs; dedupe keeps retries once.
        if promoted and execution_status == "SUCCESS":
            try:
                from scraper.events import emit as _emit
                from scraper.models import ScrapeJob

                pjob = ScrapeJob.objects.filter(pk=job_id).first()
                if pjob is not None:
                    _emit(pjob, "job.scraper_ready", {},
                          dedupe_key="scraper_ready")
                    _emit(pjob, "job.artifact.available",
                          {"kind": "scraper_code",
                           "url": f"/api/v1/jobs/{job_id}/scraper-code",
                           "key": promoted},
                          dedupe_key=f"artifact:scraper_code:{job_id}")
            except Exception as exc:
                logger.warning("_promote_scraper: emit: %s", exc)

        # [wave-58 3c] A receipt for EVERY outcome. Until now the reasons a
        # completed job has no production scraper.py lived only in log lines —
        # a non-SUCCESS run, a zero-yield SUCCESS (job-77), or a run whose
        # writer died before any draft existed all ended with
        # scrapers/{slug}/scraper.py untouched and NOTHING on disk saying why.
        # The receipt rides ALONGSIDE the gate above, never instead of it.
        try:
            if execution_status == "SUCCESS" and product_count == 0:
                _reason = (
                    "SUCCESS but 0 items extracted — zero-yield draft not "
                    "promoted to production [job-77]"
                )
                _promoted_flag = False
            elif promoted and execution_status == "SUCCESS":
                _reason = "promoted to scraper.py"
                _promoted_flag = True
            elif not os.path.isfile(draft):
                _reason = (
                    f"no draft on disk (workspace/{slug}/scraper_draft.py "
                    f"missing) — nothing to promote"
                )
                _promoted_flag = False
            elif execution_status == "SUCCESS":
                _reason = "no draft was produced this run"
                _promoted_flag = False
            else:
                _reason = (
                    f"execution_status={execution_status} — production "
                    f"scraper.py left as-is"
                )
                _promoted_flag = False
            artifacts.write(
                artifacts.scrapers_key(
                    slug, "jobs", f"scraper-{job_id}.promotion.json"),
                json.dumps(
                    {
                        "job_id": job_id,
                        "promoted": _promoted_flag,
                        "reason": _reason,
                        "execution_status": execution_status,
                        "product_count": product_count,
                        "scraper_key": promoted or "",
                    },
                    default=str,
                ).encode("utf-8"),
            )
            logger.info(
                "_promote_scraper: receipt → jobs/scraper-%s.promotion.json "
                "(promoted=%s, job %s)", job_id, _promoted_flag, job_id,
            )
        except Exception as exc:
            logger.warning("_promote_scraper: receipt write failed: %s", exc)
        return promoted
    except Exception as exc:
        logger.warning("_promote_scraper: failed: %s", exc)
        return None


def _extract_previous_findings(
    result: dict, max_chars: int = MAX_RETRY_SUMMARY_CHARS
) -> str:
    messages = result.get("messages", [])
    parts: list[str] = []
    total_len = 0

    for msg in messages:
        content = ""
        prefix = ""

        if isinstance(msg, AIMessage):
            text = getattr(msg, "content", "")
            if text and isinstance(text, str) and len(text.strip()) > 20:
                prefix = "[Agent]"
                content = text.strip()
        elif isinstance(msg, ToolMessage):
            text = str(getattr(msg, "content", ""))
            if any(
                marker in text
                for marker in [
                    '"jsonlds"',
                    '"platformMarkers"',
                    '"algolia"',
                    '"appId"',
                    '"@type"',
                    '"jsonld_extraction"',
                ]
            ):
                prefix = "[Data]"
                content = text.strip()

        if not content or not prefix:
            continue

        chunk = f"{prefix}: {content[:2000]}"
        if total_len + len(chunk) > max_chars:
            remaining = max_chars - total_len
            if remaining > 100:
                parts.append(chunk[:remaining] + "\n[...truncated]")
            break
        parts.append(chunk)
        total_len += len(chunk)

    return "\n\n".join(parts) if parts else "(no findings extracted from previous run)"


_PLAYWRIGHT_RESULT_HEADERS = [
    "### Ran Playwright code",
    "### Page State",
    "### Result",
    "### Clicked element",
    "### Navigated to",
    "### Browser console",
]


def _summarize_tool_args(tool_name: str, args: dict) -> str:
    if "navigate" in tool_name:
        return f"Navigate to {str(args.get('url', ''))[:80]}"
    if "snapshot" in tool_name:
        return "Accessibility snapshot"
    if "evaluate" in tool_name:
        script = str(args.get("script", args.get("expression", "")))
        return f"Evaluate: {script[:120]}" if script else "Evaluate JS"
    if "click" in tool_name:
        return f"Click {str(args.get('element', args.get('selector', '')))[:80]}"
    if "type" in tool_name and "browser" in tool_name:
        return f"Type into {str(args.get('element', ''))[:60]}"
    if "wait_for" in tool_name:
        return f"Wait for {str(args.get('selector', args.get('time', '')))[:60]}"
    if tool_name == "learn_skill":
        return f"Learn skill {args.get('skill_name', '')}: {str(args.get('title', ''))[:60]}"
    if tool_name == "create_new_skill":
        return f"Create skill {args.get('name', '')}: {str(args.get('description', ''))[:60]}"
    if tool_name == "write_file":
        path = str(args.get("path", ""))
        content = str(args.get("content", ""))
        return f"Write {path} ({len(content)} chars)"
    if tool_name == "read_file":
        # [wave-32 A4] Position matters: 587's read-spiral produced dozens of
        # identical "Read workspace/..." rows — indistinguishable in the log.
        path = str(args.get("path", ""))
        try:
            line = int(args.get("line") or 0)
            offset = int(args.get("offset") or 0)
            num = int(args.get("num_lines") or 0)
        except (TypeError, ValueError):
            line = offset = num = 0
        if line:
            return f"Read {path} line={line} num_lines={num or 400}"
        if offset:
            return f"Read {path} offset={offset}"
        return f"Read {path}"
    if tool_name == "edit_file":
        # [wave-32 A4] A 60-char prefix of old_string proves WHICH edit site —
        # the zombie edit_file-after-verdict (prod 395) was unattributable.
        old = str(args.get("old_string", ""))
        return f"Edit {str(args.get('path', ''))} old={old[:60]!r}"
    if tool_name == "search_files":
        return f"Search files: {str(args.get('pattern', ''))[:60]}"
    if tool_name == "search_content":
        return f"Search content: {str(args.get('pattern', ''))[:60]}"
    if "load_skill" in tool_name:
        # [wave-29 A2] The tool kwarg is skill_name (skill_tools.py) — the old
        # args.get('name') left every ToolCallLog row blank, breaking the
        # load_skill-usage baseline/metric (plan S0.1).
        skill = args.get("skill_name") or args.get("name") or ""
        return f"Load skill: {str(skill)}"
    if "list_skills" in tool_name:
        return "List available skills"
    if "web_fetch" in tool_name:
        return f"Fetch {str(args.get('url', ''))[:80]}"
    if "run_bash" in tool_name:
        cmd = str(args.get("command", ""))
        return f"Run: {cmd[:120]}"
    if "network_request" in tool_name:
        return f"Network request {str(args.get('requestId', ''))[:30]}"
    if "network_requests" in tool_name:
        return "List network requests"
    if "tabs" in tool_name:
        return "List browser tabs"
    json_args = json.dumps(args, default=str)
    return json_args[:150] if json_args != "{}" else tool_name


def _clean_result_summary(raw: str, max_len: int = 300) -> str:
    text = raw
    for header in _PLAYWRIGHT_RESULT_HEADERS:
        text = text.replace(header, "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    cleaned = " ".join(lines)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "..."
    return cleaned


def _accessibility_goto(state: ScrapeState, update: dict[str, Any] | None = None) -> Command:
    """Pick the next node after check_accessibility based on input_mode.

    For navigation/list_page/search_term jobs, route directly to browser_traverse
    and set ``skip_site_analysis``. site_analyzer's output is never consumed by
    the browser path (browser_traverse reads url/page_type/search_criteria only),
    so running it wastes ~5 minutes. url_list jobs still go through site_analyzer,
    where site_analysis informs product/content analysis.
    """
    input_mode = state.get("input_mode", "url_list")
    if input_mode in ("navigation", "list_page", "search_term"):
        logger.info(
            "check_accessibility: input_mode=%s → browser_traverse "
            "(skipping site_analyzer)",
            input_mode,
        )
        upd: dict[str, Any] = dict(update or {})
        upd["skip_site_analysis"] = True
        return Command(update=upd, goto="browser_traverse")
    if update:
        return Command(update=update, goto="site_analyzer")
    return Command(goto="site_analyzer")


def _jsonld_product_entity(blocks: Any, page_url: str) -> bool:
    """[wave-34 T34-2] True when a probe payload's JSON-LD says the page IS a
    product page: a top-level ``Product`` entity, or a ``@graph`` Product node
    whose own url/@id/offers.url canonicalizes to this page.

    A ``Product`` merely embedded in an ItemList's itemListElement is nested
    inside the ItemList block, so it never satisfies the top-level arm —
    listing grids don't flip. The one grid shape that DOES surface top-level
    Products (one block per card) emits several distinct foreign-canonical
    entities; that signature is rejected explicitly.
    """
    if not isinstance(blocks, list) or not page_url:
        return False
    try:
        from urllib.parse import urlparse as _up

        _p = _up(page_url)
        page_host = (_p.hostname or "").lower()
        page_path = _p.path.rstrip("/") or "/"
    except Exception:
        return False

    def _types_of(value: Any) -> list:
        if isinstance(value, str):
            return [value]
        return list(value) if isinstance(value, list) else []

    def _canonical_product(node: Any) -> bool:
        if not isinstance(node, dict) or "Product" not in _types_of(node.get("@type")):
            return False
        for ref in _refs_of(node):
            if not isinstance(ref, str) or "://" not in ref:
                continue
            try:
                _r = _up(ref)
            except Exception:
                continue
            if (_r.hostname or "").lower() == page_host and (
                _r.path.rstrip("/") or "/"
            ) == page_path:
                return True
        return False

    def _refs_of(node: dict) -> list[Any]:
        refs: list[Any] = [node.get("url"), node.get("@id")]
        offers = node.get("offers")
        if isinstance(offers, dict):
            refs.append(offers.get("url"))
        elif isinstance(offers, list):
            refs.extend(o.get("url") for o in offers if isinstance(o, dict))
        return refs

    def _has_absolute_refs(node: dict) -> bool:
        return any(
            isinstance(r, str) and "://" in r for r in _refs_of(node)
        )

    top_products = [
        b for b in blocks
        if isinstance(b, dict) and "Product" in _types_of(b.get("@type"))
    ]
    if top_products:
        # [wave-34 critique] A lone top-level Product must either canonicalize
        # to this page or carry NO absolute refs at all (a minimal PDP-LD with
        # nothing to contradict). A single Product block whose refs point at a
        # DIFFERENT url is one card of a lazy grid — never flip.
        if len(top_products) == 1:
            _b = top_products[0]
            return _canonical_product(_b) or not _has_absolute_refs(_b)
        if any(_canonical_product(b) for b in top_products):
            return True
        # Multiple Product blocks, none canonical — PDP only when they don't
        # look like a card grid (grid = ≥2 distinct foreign entity urls).
        distinct_foreign = {
            (b.get("url") or b.get("@id") or "")
            for b in top_products
            if not _canonical_product(b)
        }
        return len(distinct_foreign) < 2

    for block in blocks:
        if not isinstance(block, dict):
            continue
        graph = block.get("@graph")
        if isinstance(graph, list) and any(
            _canonical_product(n) for n in graph
        ):
            return True
    return False


def _write_flip_input_urls(state: ScrapeState, urls: list[str]) -> bool:
    """[wave-34 T34-2] Materialize ``workspace/{slug}/input_urls.json`` for a
    PDP-flipped job. setup_workspace already ran (list_page back then), so the
    url_list seed file the execution path stages and the scraper falls back to
    would otherwise not exist. Returns False on any failure — the caller must
    then fail OPEN (keep list_page) rather than flip to a url_list job with
    no seed file."""
    slug = state.get("site_slug") or ""
    if not slug or not urls:
        return False
    try:
        from django.conf import settings

        root = getattr(settings, "PROJECT_ROOT", "")
        if not root:
            return False
        ws_dir = os.path.join(root, "workspace", slug)
        os.makedirs(ws_dir, exist_ok=True)
        with open(
            os.path.join(ws_dir, "input_urls.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump({"urls": urls}, fh, indent=2, ensure_ascii=False)
        logger.info(
            "check_accessibility: wrote %d flipped seed URL(s) to %s",
            len(urls), os.path.join(ws_dir, "input_urls.json"),
        )
        return True
    except Exception as exc:
        logger.warning("check_accessibility: input_urls.json write failed: %s", exc)
        return False


def _pdp_listing_swap(
    state: ScrapeState,
    url: str,
    data: dict[str, Any],
    listing_probe: dict[str, Any] | None,
) -> tuple[dict[str, Any], str] | None:
    """[wave-39] PDP-seed listing swap — the demote's smarter sibling.

    A list_page job whose seed URL is a product page BUT that also names a
    same-host listing (search_criteria) is a discovery job pointed at the
    wrong start URL, not a one-item job (prod retry batch 719-737: every
    intake/status Retry row collapsed to 1 item because the wave-34 demote
    ignored the listing sitting in search_criteria). Returns
    ``(state_updates, note)`` to swap the discovery seed to the listing, or
    None to fall through to the wave-34 demote.

    Evidence-gated: the advisory listing probe must have REACHED the listing
    (not blocked, with a transport verdict) and the listing must not itself
    be a product page. Fail-closed in the swap direction — any missing
    evidence demotes exactly as before.
    """
    if (state.get("input_mode") or "").lower() != "list_page":
        return None
    if not _jsonld_product_entity(data.get("jsonld"), url):
        return None
    _criteria = first_criteria_url(state.get("search_criteria"))
    if not _criteria.startswith(("http://", "https://")):
        return None
    if listing_probe is None or listing_probe.get("blocked"):
        return None
    if not (
        listing_probe.get("method_that_worked")
        or listing_probe.get("needs_browser") is not None
    ):
        return None
    try:
        from urllib.parse import urlparse as _urlparse

        _seed_host = (_urlparse(url).hostname or "").lower()
        _crit_host = (_urlparse(_criteria).hostname or "").lower()
    except Exception:
        return None
    if not _seed_host or _crit_host != _seed_host:
        return None
    if _jsonld_product_entity(listing_probe.get("jsonld"), _criteria):
        return None
    _note = (
        f"[INTAKE-PDP-SWAP] seed {url[:200]} is a product page; discovery "
        f"seed swapped to listing {_criteria[:200]} (listing probe "
        f"method={listing_probe.get('method_that_worked') or 'browser'})"
    )
    return {"url": _criteria, "product_url": _criteria}, _note


def check_accessibility(state: ScrapeState, config: RunnableConfig) -> Command:
    """Probe the target URL with LLM-based captcha verification.

    On fresh start: runs probe + LLM captcha check on each escalation method.
    If all methods hit captcha, ends the job immediately.
    If captcha-free method found, saves probe data and routes to site_analyzer.

    On resume (skip flags set): skips probe and routes to the appropriate node.
    """
    job_id = state.get("job_id", 0)

    if state.get("skip_site_analysis"):
        if state.get("skip_product_analysis"):
            # [wave-81 A5] Lane-3 (surgical patch) is TESTER-FIRST: the old
            # scraper runs against the new ask, fails, and produces the
            # remediation/feedback that arms the fix cycle. This arm sits
            # BEFORE the skip_code check so a rerun's diff-driven
            # skip_code=True can never bypass the tester.
            if state.get("triage_lane") == "3_patch":
                logger.info(
                    "check_accessibility: lane-3 patch rerun → code_tester "
                    "first (tester runs the restored production scraper)"
                )
                return Command(
                    update={"skip_site_analysis": True},
                    goto="code_tester",
                )
            if state.get("skip_code_generation"):
                return Command(goto="code_tester")
            if state.get("scraper_analysis"):
                return Command(goto="code_writer")
            return Command(goto="scraper_analyzer")
        # [wave-82 G3/A12] A nav-changed rerun RE-WALKS navigation: the
        # archived navigation_analysis.json describes the OLD walk, and
        # run_execution stages its env from state["navigation_analysis"] —
        # validate_analysis against an empty/stale walk is today's bug (the
        # validator judges against nothing and the stale urls would ship).
        # Fires on the STAMPED state flag only (graph.py never re-derives the
        # diff — one definition lives in check_tracker), for nav-family modes
        # (url_list reruns keep validate_analysis — a criteria edit is not a
        # walk). skip_site_analysis is already True in this branch, so the
        # bare sibling-arm shape needs no update dict.
        if (
            state.get("nav_changed")
            and state.get("input_mode") in ("navigation", "list_page", "search_term")
        ):
            logger.info(
                "check_accessibility: nav-changed rerun (input_mode=%s) → "
                "browser_traverse re-walk (stale navigation_analysis would "
                "ship the OLD urls)",
                state.get("input_mode"),
            )
            return Command(goto="browser_traverse")
        return Command(goto="validate_analysis")

    url = state.get("product_url", "") or state.get("url", "")
    _notify_phase(job_id, "accessibility_check", "running")

    logger.info("check_accessibility: probing %s (job %s)", url[:100], job_id)

    # [wave-73 fix-5] The admission gate walked this exact ladder seconds ago
    # and stashed it when it did not convict — consume it instead of paying
    # the re-walk (~75s of hopeless-site wall time per job on Row 92's
    # evidence). Freshness TTL guards the handoff; a miss re-probes as today.
    data = None
    try:
        from .tools.probe_tools import take_admission_probe

        data = take_admission_probe(url, job_id)
    except Exception:
        data = None
    if data:
        logger.info(
            "check_accessibility: [PROBE-HANDOFF] job %s reuses the admission "
            "gate's ladder (%d rung(s)) — no re-probe",
            job_id, len(data.get("rung_outcomes") or []),
        )
    else:
        try:
            from .tools.probe_tools import run_probe_with_captcha_check

            data = run_probe_with_captcha_check(url, render_js=True, job_id=job_id)
        except Exception as exc:
            logger.warning("check_accessibility: probe failed, continuing: %s", exc)
            _notify_phase(job_id, "accessibility_check", "done")
            return _accessibility_goto(state)

    if data.get("probe_failed"):
        # [wave-55 H1] Honest all-fail tail: every rung came back empty and
        # NO rung showed a captcha page, so this is not a wall — the job
        # fails as a plain, retryable failure carrying the per-rung census
        # (check_accessibility used to stamp these rows captcha_blocked,
        # which silently deleted 27 hosts from the retryable backlog).
        error_msg = data.get("error") or (
            f"[PROBE-FAILED 0/{len(data.get('methods_tried', []))} captcha] "
            "all probe methods failed"
        )
        status_label = "probe_failed"
        logger.warning(
            "check_accessibility: %s for job %s — %s",
            status_label,
            job_id,
            error_msg[:200],
        )

        try:
            from scraper.models import ScrapeJob

            ScrapeJob.objects.filter(pk=job_id).update(
                status=ScrapeJob.STATUS_FAILED,
                error_message=error_msg[:2000],
                completed_at=timezone.now(),
            )
        except Exception as exc:
            logger.warning("check_accessibility: failed to update job status: %s", exc)

        _notify_phase(job_id, "accessibility_check", "done")
        data.setdefault("probed_url", url)
        return Command(
            update={
                "error_message": error_msg,
                "probe_result": data,
                "probe_url": url,
            },
            goto=END,
        )

    # [wave-55 H1] A captcha/akamai verdict needs evidence: at least one rung
    # must have actually returned a captcha page (captcha_hits), or the rungs
    # must have reported Akamai. Producers that predate the census (hand-built
    # probe dicts) keep the legacy verdict rather than sailing through the
    # gate on a missing key.
    _captcha_hits = int(data.get("captcha_hits") or 0)
    _captcha_verdict = bool(data.get("captcha_detected")) and (
        _captcha_hits > 0 or "captcha_hits" not in data
    )
    if _captcha_verdict or data.get("akamai_detected"):
        methods = data.get("methods_tried", [])
        captcha_type = data.get("captcha_type", "unknown")
        reasoning = data.get("captcha_reasoning", "")
        is_akamai = data.get("akamai_detected", False)
        if is_akamai:
            # [wave-55 H1 residual] akamai_detected is ">=1 rung saw an
            # Akamai page", not "every rung did" — the old "All {n} probe
            # methods ... blocked by Akamai" over-claimed a mixed 2-akamai +
            # 13x403 run into a total wall. State the census the ladder
            # measured, split out the captcha rungs (disjoint from the
            # akamai ones) and the ordinary no-content remainder. Producers
            # predating the census carry no akamai_method_count; they keep
            # the all-methods reading rather than a count we do not have.
            _akamai_hits = (
                int(data.get("akamai_method_count") or 0)
                if "akamai_method_count" in data
                else len(methods)
            )
            _akamai_rest = max(len(methods) - _akamai_hits - _captcha_hits, 0)
            error_msg = (
                f"Akamai Bot Manager protection detected on {url}. "
                f"{_akamai_hits}/{len(methods)} probe methods returned "
                f"Akamai pages"
            )
            if _captcha_hits:
                error_msg += f", {_captcha_hits} returned captcha pages"
            if _akamai_rest:
                error_msg += (
                    f", {_akamai_rest} returned no content and no captcha page"
                )
            error_msg += ". Site skipped."
        else:
            error_msg = (
                f"Captcha detected: {captcha_type}. "
                f"{_captcha_hits}/{len(methods)} probe methods returned captcha "
                f"pages. Methods tried: {', '.join(methods)}. "
                f"{reasoning}"
            )
        status_label = "akamai_blocked" if is_akamai else "captcha_blocked"
        logger.warning(
            "check_accessibility: %s for job %s — %s",
            status_label,
            job_id,
            error_msg[:200],
        )

        try:
            from scraper.models import ScrapeJob

            job_status = (
                ScrapeJob.STATUS_AKAMAI_BLOCKED
                if is_akamai
                else ScrapeJob.STATUS_CAPTCHA_BLOCKED
            )
            ScrapeJob.objects.filter(pk=job_id).update(
                status=job_status,
                error_message=error_msg[:2000],
                completed_at=timezone.now(),
            )
        except Exception as exc:
            logger.warning("check_accessibility: failed to update job status: %s", exc)

        _notify_phase(job_id, "accessibility_check", "done")
        # T3.7: tag WHICH url the probe actually hit — downstream analyzers
        # otherwise assume the job URL and build on a false anchor when the
        # probe resolved elsewhere (redirects, listing candidates).
        data.setdefault("probed_url", url)
        return Command(
            update={
                "error_message": error_msg,
                "probe_result": data,
                "probe_url": url,
            },
            goto=END,
        )

    _notify_phase(job_id, "accessibility_check", "done")

    # [wave-17 S4] Advisory listing probe. The ladder above measured the SAMPLE
    # PDP; discovery-mode jobs also need to know whether the LISTING URL (the
    # endpoint Phase-1 discovery actually fetches) accepts a transport. Purely
    # advisory — any outcome here continues the job; it only arms the strategy
    # with measured evidence instead of hope.
    listing_probe: dict[str, Any] | None = None
    _input_mode = (state.get("input_mode") or "").lower()
    _criteria = first_criteria_url(state.get("search_criteria"))
    if (
        _input_mode in ("navigation", "list_page", "search_term")
        and _criteria.startswith(("http://", "https://"))
    ):
        try:
            from urllib.parse import urlparse as _urlparse

            from .tools.probe_tools import run_listing_probe_advisory

            _probed_host = (_urlparse(url).hostname or "").lower()
            _listing_host = (_urlparse(_criteria).hostname or "").lower()
            if _probed_host and _listing_host and _probed_host == _listing_host:
                logger.info(
                    "check_accessibility: advisory listing probe on %s (job %s)",
                    _criteria[:100], job_id,
                )
                listing_probe = run_listing_probe_advisory(
                    _criteria, data, job_id=job_id
                )
                logger.info(
                    "check_accessibility: listing probe verdict method=%s "
                    "needs_browser=%s blocked=%s (job %s)",
                    listing_probe.get("method_that_worked") or "NONE",
                    listing_probe.get("needs_browser"),
                    listing_probe.get("blocked"),
                    job_id,
                )
            else:
                logger.info(
                    "check_accessibility: search_criteria is not same-host — "
                    "listing probe skipped (job %s)", job_id,
                )
        except Exception as exc:
            # Advisory by contract: a listing-probe bug must never end a job.
            logger.warning(
                "check_accessibility: listing probe failed (advisory, continuing): %s",
                exc,
            )

    # [wave-34 T34-2] PDP-seed honesty. A list_page job whose seed URL is
    # itself a product page cannot serve as a listing start: discovery from a
    # PDP harvests recommendation carousels (frequently cross-domain by
    # design — prod 622 vinted, and 614/620/625/626 all rode PDP seeds into
    # the contamination guard). When the probe's own JSON-LD says the seed is
    # a Product, demote the job to url_list with the seed as its single item —
    # the honest reading of the intake. navigation/search_term keep their
    # modes: there the seed is a starting hint and the user asked for
    # discovery, not for this one page.
    _flip_updates: dict[str, Any] = {}
    if _input_mode == "list_page" and _jsonld_product_entity(
        data.get("jsonld"), url
    ):
        # [wave-39] A PDP seed with a same-host listing on the job is a
        # discovery job pointed at the wrong start URL, not a one-item job:
        # swap the seed to the listing (evidence-gated — see helper). Only
        # when no usable listing exists does the wave-34 demote apply.
        _swap = _pdp_listing_swap(state, url, data, listing_probe)
        if _swap is not None:
            _swap_updates, _swap_note = _swap
            logger.info("check_accessibility: %s (job %s)", _swap_note, job_id)
            if job_id:
                try:
                    from scraper.models import ScrapeJob

                    _job = ScrapeJob.objects.filter(pk=job_id).first()
                    if _job is not None:
                        _job.url = _swap_updates["url"]
                        _job.notes = (
                            (_job.notes + "\n") if _job.notes else ""
                        ) + _swap_note
                        _job.save(update_fields=["url", "notes"])
                except Exception as exc:
                    logger.warning(
                        "check_accessibility: PDP-swap job update failed: %s", exc
                    )
            _flip_updates = _swap_updates
        # [wave-34 critique] fail OPEN: if the seed file cannot be written,
        # keep list_page — a flipped job without input_urls.json is a
        # guaranteed downstream fail (writer prompt asserts the file,
        # run_execution stages it).
        elif _write_flip_input_urls(state, [url]):
            _flip_updates = {
                "input_mode": "url_list",
                "input_urls": [url],
                "pdp_seed_flip": True,
            }
            _note = (
                f"[INTAKE-PDP] seed {url[:200]} is a product page (probe JSON-LD "
                "Product); input_mode list_page → url_list with the seed as its "
                "single item"
            )
            logger.info("check_accessibility: %s (job %s)", _note, job_id)
            if job_id:
                try:
                    from scraper.models import ScrapeJob

                    _job = ScrapeJob.objects.filter(pk=job_id).first()
                    if _job is not None:
                        _job.notes = (
                            (_job.notes + "\n") if _job.notes else ""
                        ) + _note
                        _job.save(update_fields=["notes"])
                except Exception as exc:
                    logger.warning(
                        "check_accessibility: PDP-flip note write failed: %s", exc
                    )

    method = data.get("method", "unknown")
    proxy_tier = data.get("proxy_tier", "none")

    agent_probe_result: dict[str, Any] = {
        # T3.7: the analyzer message reads this so it can state which URL the
        # connectivity evidence actually came from.
        "probed_url": url,
        "connectivity": {
            "method_that_worked": method,
            "http_method": data.get("http_method"),
            "browser_method": data.get("browser_method"),
            "proxy_tier": proxy_tier,
            # T0.4: keep the RAW measured verdict alongside the prompt-text
            # alias, plus which fingerprint profile won — the recipe (and the
            # Tier-2 fingerprint reroute) must not re-guess what the probe
            # already knew.
            "needs_browser": bool(data.get("needs_browser", True)),
            "js_rendering_needed": data.get("needs_browser", True),
            "fingerprint_profile": _fingerprint_profile(method),
            "anti_bot_detected": bool(data.get("blocked", False)),
            "spa_detected": bool(data.get("spa_detected", False)),
            "spa_framework": data.get("spa_framework", ""),
            # [wave-92] additive observability copies (§3e): WHY this method
            # won — a single-shot win that never sustained is unverifiable.
            # Absent server keys (older browser_service) → False/0 honestly.
            "sustained_ok": bool(data.get("sustained_ok", False)),
            "sustained_fetches": int(data.get("sustained_fetches") or 0),
        },
        "platform": "unknown",
        "captcha_verified": True,
    }

    _persist_probe_summary(job_id, url, agent_probe_result, data)

    probe_state: dict[str, Any] = {
        "probe_result": agent_probe_result,
        "probe_url": url,
    }
    if listing_probe is not None:
        agent_probe_result["listing_connectivity"] = listing_probe
        probe_state["listing_connectivity"] = listing_probe

    from .tools.context import update_probe_result

    update_probe_result(data)

    if _flip_updates:
        # Routing must see the flipped input_mode (url_list → site_analyzer,
        # not browser_traverse) — the graph state gets it via probe_state.
        probe_state.update(_flip_updates)
        return _accessibility_goto({**state, **_flip_updates}, probe_state)
    return _accessibility_goto(state, probe_state)


def _env_int(name: str, default: int) -> int:
    """Read an int from the environment, falling back on absence/garbage."""
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


# T0.2: the wall sat INSIDE the healthy range for the one agent that needs it
# (glm-5-turbo code_writer ~700-900s) and was un-configurable; the value is now
# env-tunable so a measured p95 per agent can drive it without a code change.
_AGENT_INVOKE_TIMEOUT = _env_int("AGENT_INVOKE_TIMEOUT", 900)  # seconds — hard
    # wall-clock cap per agent.invoke(). glm-5-turbo needs ~700-900s for
    # code_writer (read template + generate ~500 lines + self-test + fix).


def _tester_invoke_timeout() -> int:
    """[job-81 N-A] The code_tester's wall clock, derived from its own contract.

    The tester's prompt MANDATES up to two blocking browser runs (phase-1
    discovery + phase-2 sample), and run_scraper floors every browser run at
    BROWSER_RUN_TIMEOUT_FLOOR (+60s httpx margin). The flat 900s
    AGENT_INVOKE_TIMEOUT cannot contain that mandated work: job 81's two ~510s
    runs left 370s of window mid-cascade — abandonment was structural, not a
    slow-site anomaly. Derive the window from the tool budget the prompt tells
    the tester to spend: 2 × floored run + LLM/analysis margin. Healthy runs
    that finish early are untouched; AGENT_INVOKE_TIMEOUT stays the floor, so
    raising it via env still wins. NOT a cap on the work — a backstop sized to
    the work.
    """
    from .tools.shell_tools import BROWSER_RUN_TIMEOUT_FLOOR

    return max(
        _AGENT_INVOKE_TIMEOUT,
        2 * (BROWSER_RUN_TIMEOUT_FLOOR + 60) + 300,
    )


# [wave-30 W30-1] Phases whose sync waiter may extend on fresh tool activity.
# code_writer only — every other phase keeps the plain blocking join so their
# behavior is bit-identical (job 81's tester window is sized to its mandated
# browser runs; extension would blur that contract).
_ACTIVITY_EXTENDABLE_PHASES = frozenset({"code_writer"})

# [wave-67 L3] Grace the abandon arm waits after latching a zombie, so the
# latch can kill it at its NEXT tool boundary (the refusal propagates out of
# agent.invoke and the thread exits) before the pipeline moves on. Bounded —
# a zombie parked mid-LLM-call outlives the grace and still leaks (daemon,
# reclaimed at task time limit). Prod 1307: the abandoned window's in-flight
# run_scraper consumed the live writer's draft-run cap.
try:
    _ZOMBIE_JOIN_GRACE_S = float(os.environ.get("ZOMBIE_JOIN_GRACE_S", "60"))
except ValueError:
    _ZOMBIE_JOIN_GRACE_S = 60.0  # [wave-67 review m4] a malformed value must
    # never crash the agents.graph import — i.e. every worker and web process
    logger.warning("ZOMBIE_JOIN_GRACE_S is not a number — using 60s")


def _writer_invoke_timeout() -> int:
    """[wave-30 W30-1] The code_writer's wall clock, per the tester idiom.

    Prod 569: the writer passed no timeout → the module default
    (AGENT_INVOKE_TIMEOUT, 1800 in prod) ≈ 11-12 turns at the measured
    145-161 s/turn = exactly one draft cycle with zero slack; both
    invocations died mid-fix and the consecutive-death counter failed a job
    whose writer was productively working. The writer gets its own env knob,
    floored at the module default (raising it via AGENT_INVOKE_TIMEOUT still
    wins for every phase).
    """
    return max(_AGENT_INVOKE_TIMEOUT, _env_int("WRITER_INVOKE_TIMEOUT", 0))


# [wave-56 F6] The minimum wall clock the code_tester must be able to receive
# once the writer has spent a window on the clock. Job 575: three writer
# abandonments drained the task budget, the tester's 1800s request clamped to
# 887s, and its FIRST LLM turn never returned — no test_report.json, no
# diagnostics, nothing for any repair machinery to read.
TESTER_WINDOW_FLOOR_S = 900.0


def _writer_post_death_timeout(
    state: ScrapeState, agent_cfg: dict | None = None
) -> int:
    """[wave-56 F6] The writer's window, capped after a wall-clock death so a
    usable draft still gets a viable tester window.

    The generic phase clamp can only divide what is left; it cannot reserve.
    Once ``writer_wall_clock_timeouts`` >= 1 (a death with a usable draft —
    which falls through to testing), the writer's NEXT window is capped at
    remaining budget minus the tester floor. Below the floor there is no
    viable tester window regardless — the base window is returned (a literal
    0 would fire the join(0) WallClockTimeout arm and count a PHONY writer
    death); the generic clamp owns the honest refusal. No deadline and no
    prior deaths leave the base window byte-identical.
    """
    base = _writer_invoke_timeout()
    try:
        if int(state.get("writer_wall_clock_timeouts") or 0) < 1:
            return base
        _jd = ((agent_cfg or {}).get("configurable") or {}).get("task_deadline")
        if not _jd:
            return base
        if hasattr(_jd, "timestamp"):
            _jd = float(_jd.timestamp())
        remaining = float(_jd) - time.time() - JOB_BUDGET_FINALIZE_MARGIN
        if remaining <= TESTER_WINDOW_FLOOR_S:
            return base
        return int(min(float(base), remaining - TESTER_WINDOW_FLOOR_S))
    except Exception:
        return base


def _writer_max_timeout() -> int:
    """[wave-30 W30-1] The activity-extension ceiling (env
    ``WRITER_MAX_TIMEOUT``, default 2700).

    Sized so a healthy-but-slow fix cycle (job 569's inv-2 needed ~300-600s
    past the base window) fits, while a hostile job still cannot consume the
    whole task budget (12600s usable) across writer + finisher + tester.
    Verbatim env — a test harness setting 2 means 2.
    """
    return _env_int("WRITER_MAX_TIMEOUT", 2700)


def _writer_window_death(err: str, err_class: str = "") -> bool:
    """[wave-58 2c] Did this writer invocation die against its WINDOW?

    The F7 ledger (`writer_wall_clock_timeouts`) was fed by the literal
    ``"wall-clock timeout" in err`` — so a GraphRecursionError death (614/616
    inv2: 153 super-steps, zero draft bytes, a full window burned) never
    reached it. A window death is a window death: wall-clock OR recursion.
    Provider errors (429, gateway) are NOT window deaths — they have their
    own park arm.
    """
    if not err:
        return False
    if err_class == "GraphRecursionError" or "Recursion limit of" in err:
        return True
    return err_class == "WallClockTimeout" or "wall-clock timeout" in err


def _writer_recursion_death(err: str, err_class: str = "") -> bool:
    """[wave-58 2c/S3] The recursion-only slice of `_writer_window_death`.

    A recursion death means the writer could not converge within its TURN
    budget — more wall-clock cannot fix that, only more turns, and more
    turns are exactly what failed. The two ledgers are therefore separate:
    `writer_recursion_deaths` feeds the F7 ceiling (a loop is as expensive
    as a hang) but NEVER the T12 progress-escalation grant.
    """
    if not err:
        return False
    return err_class == "GraphRecursionError" or "Recursion limit of" in err


def _writer_extension_ceiling(state: dict | None = None) -> int:
    """[wave-56b F7 → wave-58 two-strike] The writer's extension ceiling.

    F7 retired the ceiling after ONE death; wonderbly 616 then proved the
    price: inv2 died mid-edit, and inv3 — with no draft at all — ran at the
    1800 BASE while the operator's configured ceiling (WRITER_MAX_TIMEOUT=
    2700) was never tried once. One death retires the GROWTH past the
    configured max, not the max itself: the next invocation still gets the
    full configured ceiling. The SECOND death is the degraded-window signal
    F7 was built for (job 580 paid 2700s on both hangs; a second strike
    restores the fail-fast base clock with no slack — the zombie-burn
    protection). A healthy writer (deaths == 0) keeps the full env-tunable
    ceiling byte-identically.

    [wave-58 2c] BOTH window-death ledgers count toward the strike total:
    a recursion death burns the window exactly like a timeout, so
    616-inv2-class recursion deaths buy the fail-fast second strike too.

    [wave-59 C4] step-budget deaths join the strike total — a window spent
    to langgraph's remaining_steps ceiling burns exactly like a hang. The
    ledger only began surviving graph state once the key was declared
    (state.py, wave-59); before that it read 0 on every pass.
    """
    ceiling = _writer_max_timeout()
    try:
        _strikes = (
            int((state or {}).get("writer_wall_clock_timeouts") or 0)
            + int((state or {}).get("writer_recursion_deaths") or 0)
            + int((state or {}).get("writer_step_budget_deaths") or 0)
        )
        if _strikes >= 2:
            ceiling = min(ceiling, _writer_invoke_timeout())
    except Exception:
        pass
    return ceiling


def _writer_canary_payload() -> dict:
    """[wave-52 candidate 8] The writer-shaped canary request body.

    MUST reproduce the writer's prefill scale: small calls sail through Z.AI
    windows (cleanup's 1.8-5.5K-char calls 200-OK'd seconds after the
    writer's ~25K-token prefills died), so a `ping` canary would read GREEN
    through a live window — the exact false-green that burned 521. Synthetic
    but DIVERSE filler (random words), 58K system + user tail + 9 tools,
    streaming with max_tokens=8: healthy TTFB 4-8s, window deaths ~61s.
    """
    import random
    import string as _string

    rnd = random.Random(7)
    words = [
        "".join(rnd.choices(_string.ascii_lowercase, k=rnd.randint(3, 9)))
        for _ in range(2000)
    ]
    para = " ".join(rnd.choices(words, k=18000))
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"canary_tool_{i}",
                "description": "Tool for scraping tasks. " + para[i * 50:(i * 50) + 400],
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        }
        for i in range(9)
    ]
    try:
        from django.conf import settings as _s

        model = getattr(_s, "ZAI_MAIN_MODEL", "glm-5.3-flash")
    except Exception:
        model = "glm-5.3-flash"
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": para[:58000]},
            {"role": "user", "content": "Write the scraper. " + para[58000:]},
        ],
        "tools": tools,
        "max_tokens": 8,
        "stream": True,
    }


def _writer_canary_ttfb(payload: dict, timeout: float = 75.0) -> float:
    """Measure real TTFB of one writer-shaped canary. Raises on connection
    failure (the window's ~61s middlebox reset surfaces as an exception)."""
    import httpx

    base = os.getenv("ZAI_BASE_URL", "https://api.z.ai/api/coding/paas/v4/")
    key = os.getenv("ZAI_API_KEY", "")
    t0 = time.time()
    with httpx.stream(
        "POST",
        base.rstrip("/") + "/chat/completions",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=timeout,
    ) as resp:
        got = 0
        for chunk in resp.iter_text():
            got += len(chunk)
            if got > 50:
                break
    return time.time() - t0


def _writer_gate_skipped_for(agent) -> tuple[bool, str]:
    """[wave-68 D7] Should the window gate be SKIPPED for this writer?

    The canary hard-hits Z.AI (``_writer_canary_ttfb`` resolves ZAI_BASE_URL
    directly) and its red/green semantics are Z.AI window semantics. A writer
    whose EFFECTIVE model routes elsewhere — ``litellm/`` through the proxy,
    any non-Z.AI base — will never hit that window, and the gate would stall
    the job up to WRITER_WINDOW_GATE_SLEEP × cycles for nothing. Returns
    (skip, effective_model_or_empty). Unknown identity (no _model_identity —
    pre-wave-68 agent shapes) → (False, ""): fail toward the status quo, the
    gate keeps applying.
    """
    ident = getattr(agent, "_model_identity", None) or {}
    effective = str(ident.get("effective", "") or "")
    if not effective:
        return False, ""
    from .llm import _provider_for

    routed_base, _, _ = _provider_for(effective)
    zai_base = os.getenv("ZAI_BASE_URL", "https://api.z.ai/api/coding/paas/v4/")
    if routed_base.rstrip("/") != zai_base.rstrip("/"):
        return True, effective
    return False, ""


def _writer_window_gate(job_id: int, agent=None) -> bool:
    """[wave-52 candidate 8] Wait out a live Z.AI window BEFORE burning a
    writer invocation on it.

    Four writers died the same way (521/524/525/526): fire-time gate green,
    window opened MID-JOB, both stretched invocations exhausted inside a
    10-30 min window. This gate re-checks at invocation time — every writer
    node entry (the scraper_analyzer bounce re-enters here too) canaries
    first; while red it sleeps WRITER_WINDOW_GATE_SLEEP (default 300s) up to
    WRITER_WINDOW_GATE_MAX_CYCLES-1 times, then proceeds regardless (the
    gate must never hang the worker unbounded — bounded waiting, then let
    the classified-retry stretch ride what remains). Any gate-internal
    failure fails OPEN: waiting is a best-effort optimization, never a new
    way to kill a job.

    [8b] Each cycle BURSTS WRITER_WINDOW_GATE_BURST (default 3) back-to-back
    canaries and requires ALL green: a single green request cannot see a
    request-rate throttle (529's canaries passed silently seconds before
    the invocation's request burst tripped the account-level rate cap).

    [wave-68 D7] ``agent`` — when the writer's EFFECTIVE model routes away
    from Z.AI the canary is inapplicable and the gate returns immediately
    (see _writer_gate_skipped_for).
    """
    if agent is not None:
        skip, why = _writer_gate_skipped_for(agent)
        if skip:
            logger.info(
                "writer window gate: SKIPPED — writer %s routes away from "
                "Z.AI, canary inapplicable (job %s)", why, job_id,
            )
            return True
    try:
        payload = _writer_canary_payload()
    except Exception as exc:
        logger.warning(
            "writer window gate: canary unavailable (%s) — fail-open (job %s)",
            exc, job_id,
        )
        return True
    max_cycles = _env_int("WRITER_WINDOW_GATE_MAX_CYCLES", 3)
    sleep_s = _env_int("WRITER_WINDOW_GATE_SLEEP", 300)
    ttfb_max = float(os.getenv("WRITER_WINDOW_GATE_TTFB_MAX", "45"))
    # [wave-52 8b, job-529] Burst: N back-to-back canaries, ALL must pass.
    # A single green request cannot see a request-rate throttle — both of
    # 529's canaries passed silently, then the invocation's request burst
    # tripped the account-level rate cap immediately after.
    burst = max(1, _env_int("WRITER_WINDOW_GATE_BURST", 3))
    for attempt in range(1, max_cycles + 1):
        red = None
        for i in range(burst):
            try:
                ttfb = _writer_canary_ttfb(payload)
                if ttfb >= ttfb_max:
                    red = f"slow ttfb={ttfb:.1f}s"
                    break
            except Exception as exc:
                red = type(exc).__name__
                break
        if red is None:
            if attempt > 1:
                logger.info(
                    "writer window gate: GREEN burst of %d after %d wait(s) (job %s)",
                    burst, attempt - 1, job_id,
                )
            return True
        logger.warning(
            "writer window gate: %s on burst request %d/%d — window open "
            "(job %s)", red, i + 1, burst, job_id,
        )
        if attempt < max_cycles:
            logger.warning(
                "writer window gate: sleeping %ds before re-canary "
                "(attempt %d/%d, job %s)",
                sleep_s, attempt, max_cycles, job_id,
            )
            time.sleep(sleep_s)
    logger.error(
        "writer window gate: still RED after %d cycles — proceeding anyway, "
        "bounded (job %s)", max_cycles, job_id,
    )
    return True


def _writer_progress_escalation_enabled() -> bool:
    """[wave-40 T12] Opt-in switch for the writer progress escalation.

    Prod 765 (nike.in): the writer was CONVERGING — cycle-3 tested PASS with
    36/36 extraction verified — and the 2-strike wall-clock abort fired first,
    so a stale draft went to execution (n=0) and a zombie writer finished the
    PASS draft into a workspace that was then deleted.

    Budget history is why this is opt-in: wave-23-era budget bumps ballooned
    the writer's context and were REVERTED
    (docs/code-writer-context-ballooning.md). The escape hatch therefore ships
    OFF and must be switched on deliberately with ``WRITER_PROGRESS_ESCALATION=1``
    as a controlled prod experiment — never as a code-path accident (same idiom
    as route_after_testing's ``SCRAPER_FAST_FAIL`` guard).
    """
    return str(os.environ.get("WRITER_PROGRESS_ESCALATION", "0")).strip().lower() in (
        "1", "true", "yes", "on",
    )


def _writer_escalation_window(
    state: ScrapeState, job_deadline: float | None, now: float | None = None
) -> int | None:
    """[wave-40 T12] The ONE capped, budget-clamped extra writer window.

    Returns the wall-clock seconds to hand a converging writer, or None when
    the hatch must stay shut. Every arm below is a refusal — the grant needs
    ALL of:

    - ``WRITER_PROGRESS_ESCALATION=1`` (default OFF; with the flag off this
      helper is a constant None and every caller is byte-identical to today);
    - **two WALL-CLOCK strikes on the ledger and zero recursion strikes**
      ([wave-58 S3] — recursion deaths feed the F7 ceiling, never this
      grant);
    - **verifiable progress**, per the tester's own stamps — the draft
      fingerprint of the last TESTED cycle is present
      (``last_tested_draft_fp``), the draft did not mutate while the tester
      ran, and the no-op-fix counter is 0;
    - the latch is unset (``writer_escalation_used`` False) — the grant is
      spent at most ONCE per job, so a second strike never escalates.

    **Gate signal is the fingerprint, NOT ``tested_draft_sha256``**: the sha
    is stamped only at execution launch (run_execution), so on exactly the
    765 shape — the abort fired before execution ever ran — the sha is empty
    and a sha gate could never fire on its own motivation job. The tester
    stamps the fingerprint on every converging test cycle.

    The granted window is the writer's wall clock
    (:func:`_writer_invoke_timeout`) DOUBLED, then clamped through the REAL
    :func:`_effective_timeout` so it can never run past the job's remaining
    budget minus the finalize margin. A clamp that leaves nothing (the job is
    already inside the finalize reserve) refuses the grant.
    """
    if not _writer_progress_escalation_enabled():
        return None
    # [wave-58 guardian change 2 / S3] the grant is bought by WALL-CLOCK
    # strikes ONLY, and only at the two-strike threshold: recursion deaths
    # feed the F7 ceiling, never the grant (a writer that cannot converge
    # even in more turns does not get twice the window). The caller passes a
    # ledger view with this invocation's stamps merged in, so the strike that
    # just landed is visible here.
    if int(state.get("writer_wall_clock_timeouts") or 0) < 2:
        return None
    if int(state.get("writer_recursion_deaths") or 0):
        return None
    if not str(state.get("last_tested_draft_fp") or ""):
        return None
    if bool(state.get("draft_mutated_during_test")):
        return None
    if int(state.get("noop_fix_cycles") or 0) != 0:
        return None
    if bool(state.get("writer_escalation_used")):
        return None
    window = 2.0 * float(_writer_invoke_timeout())
    if now is None:
        now = time.time()
    elif hasattr(now, "timestamp"):  # tolerate a datetime from a test harness
        now = float(now.timestamp())
    if job_deadline is not None and hasattr(job_deadline, "timestamp"):
        job_deadline = float(job_deadline.timestamp())
    # [wave-66 F2a] the grant reserves the tester's floor — a window that
    # cannot leave it behind is refused here (never granted-then-clamped).
    effective, _clamp_reason = _effective_timeout(
        window, job_deadline, float(now), reserve_s=TESTER_WINDOW_FLOOR_S
    )
    if effective <= 0:
        # Only the finalize margin (or less) is left — a window here would
        # collide with finalize itself. Refuse.
        return None
    return int(effective)


def _embed_full_max_chars() -> int:
    """[wave-32 D5] Draft size above which the writer's embed is worth
    eliding (settings ``CODE_WRITER_EMBED_FULL_MAX_CHARS``, default 40_000 —
    the head+tail budget)."""
    from django.conf import settings as _settings

    return int(
        getattr(_settings, "CODE_WRITER_EMBED_FULL_MAX_CHARS", 40_000) or 40_000
    )


def _writer_activity_fresh_s() -> int:
    """[wave-30 W30-1] Max tool-activity silence the writer's waiter tolerates
    before declaring the invocation stalled (env
    ``WRITER_ACTIVITY_FRESH_S``, default 600).

    600, not 300: revolve prod showed single LLM turns up to 482s (job 569
    inv-2, 06:23→06:31). A 300s freshness would have killed the extension
    mid-turn. 600 still bounds a genuinely stuck writer to one silence
    window past its last tool call.
    """
    return max(30, _env_int("WRITER_ACTIVITY_FRESH_S", 600))


def _find_activity_logger(agent_cfg) -> _ToolCallLogger | None:
    """Extract this invocation's ``_ToolCallLogger`` from the agent config.

    ``callbacks`` may be a flat handler list (the ``_agent_config`` norm) or a
    langchain ``BaseCallbackManager`` (NOT iterable — use ``.handlers``).
    None when neither carries a logger: callers fall back to the plain join.
    """
    cbs = (agent_cfg or {}).get("callbacks")
    if cbs is None:
        return None
    if not isinstance(cbs, (list, tuple)):
        cbs = getattr(cbs, "handlers", None)
    if not isinstance(cbs, (list, tuple)):
        return None
    for h in cbs:
        # Duck-typed on the one attribute the extension reads, so test
        # doubles (and any future logger split) don't need inheritance.
        if isinstance(h, _ToolCallLogger) or (
            hasattr(h, "last_activity")
        ):
            return h
    return None


# [wave-56b EDIT-OR-DIE] The writer's read-only tool set. nordstrom 581 died
# "identical draft twice" after 125 read-only tool calls and ZERO edits
# post-cycle-0 — the writer read itself in circles while the retry slot kept
# asking for a fix and the context window truncated to 7 msgs/turn.
_WRITER_READ_ONLY_TOOLS = frozenset({"read_file", "search_content", "search_files"})
_WRITER_MUTATOR_TOOLS = frozenset({"edit_file", "write_file"})
_WRITER_SPIRAL_WARN_READS = 25
_WRITER_SPIRAL_ABORT_READS = 50


def _writer_read_only_spiral(calls) -> str:
    """Classify the writer's read-only spiral: "ok" / "warn" / "abort".

    Read-only volume with NO mutator is the spiral: warn at >= 25 reads (a
    force-edit directive goes into the retry slot), abort at >= 50 (the
    identical draft is certain — escalate the strike instead of spending
    another cycle on it). Any edit_file/write_file resets: a writer that
    edits is not spinning, whatever its read count.
    """
    try:
        _reads = 0
        _mutated = 0
        for c in calls or []:
            _name = str((c or {}).get("name") or "")
            if _name in _WRITER_READ_ONLY_TOOLS:
                _reads += 1
            elif _name in _WRITER_MUTATOR_TOOLS:
                _mutated += 1
        if _mutated:
            return "ok"
        if _reads >= _WRITER_SPIRAL_ABORT_READS:
            return "abort"
        if _reads >= _WRITER_SPIRAL_WARN_READS:
            return "warn"
        return "ok"
    except Exception:
        return "ok"


def _writer_spiral_directive(reads: int, edits: int) -> str:
    """The job-visible force-edit directive for a read-only spiral."""
    return (
        f"[WRITER READ-SPIRAL] {reads} read-only tool calls, {edits} edits "
        "this window — reading is not fixing. Stop reading and make a "
        "concrete edit_file/write_file change to the draft NOW; a window "
        "with zero edits ends this job."
    )


def _join_with_activity_extension(
    thread,
    *,
    base_timeout: float,
    activity: _ToolCallLogger,
    fresh_s: int,
    max_timeout: float,
    clock=time.monotonic,
    job_deadline: float | None = None,
    poll_s: float = 5.0,
    reserve_s: float = 0.0,
) -> float:
    """[wave-30 W30-1] Poll-join with activity-aware extension (sync path).

    Replaces the single blocking ``thread.join(timeout)`` for extendable
    phases: while the thread runs, each poll extends the deadline when the
    last tool-activity stamp is fresher than ``fresh_s`` — bounded by
    ``max_timeout`` (the cap) and, when known, the task-scoped job deadline
    minus the finalize margin (the clamp always wins). A never-stamped
    logger holds the base window; a stale one dies on it. Returns the wall
    seconds actually waited so the abandonment log tells the truth.

    Extension semantics: a fresh stamp can push the deadline to
    ``now + fresh_s`` but never SHRINK it and never past the cap — so one
    legitimate fresh stamp at t=0 buys at most ``fresh_s`` of tail, never a
    slide to the cap.

    [wave-56b F6b] ``reserve_s`` reserves wall clock for the phase that
    FOLLOWS this one (the tester floor): the job-deadline break and the
    extension hard bound both move in by that many seconds, so a
    continuously-fresh writer log can no longer hold the job until the
    tester's guaranteed window is gone. Only meaningful together with
    ``job_deadline`` (no deadline = nothing to reserve from).
    """
    start = clock()
    deadline = start + float(base_timeout)
    cap = start + float(max_timeout)
    hard = (
        float(job_deadline) - JOB_BUDGET_FINALIZE_MARGIN - float(reserve_s)
        if job_deadline
        else None
    )
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        thread.join(timeout=min(remaining, poll_s))
        if not thread.is_alive():
            break
        # Task-scoped budget wins over any extension: an extension may never
        # push into the finalize margin (mirrors _effective_timeout).
        # [wave-56b F6b] ...nor into the reserved successor window.
        if job_deadline and clock() + JOB_BUDGET_FINALIZE_MARGIN + float(reserve_s) >= job_deadline:
            break
        last = getattr(activity, "last_activity", None)
        if last is not None and (clock() - last) <= float(fresh_s):
            deadline = max(
                deadline, min(cap, clock() + float(fresh_s), hard)
                if hard is not None
                else min(cap, clock() + float(fresh_s))
            )
    return clock() - start


# [wave-15 PR-2b/W15-C] Per-phase async allowlist. DEFAULT EMPTY — no phase
# runs ainvoke-under-loop until the canary earns it: set
# AGENT_ASYNC_PHASES="code_writer" (comma-separated) to opt a phase in, and
# flip the default only after a local e2e shows a full code_writer phase
# under async. LLM_ASYNC_EXECUTION remains the explicit ALL-phases override
# (rollback lever); docker-compose no longer passes it, so only an operator
# env can turn it on.
_ASYNC_PHASES: frozenset = frozenset()


def _async_phase_allowlist() -> set:
    """Phases opted into the async invoke path: the shipped default
    (``_ASYNC_PHASES``, empty) union the ``AGENT_ASYNC_PHASES`` entries."""
    raw = (os.environ.get("AGENT_ASYNC_PHASES") or "").strip().lower()
    env_phases = {p.strip() for p in raw.split(",") if p.strip()}
    return set(_ASYNC_PHASES) | env_phases


def _async_execution_enabled(phase: str = "") -> bool:
    """Per-phase kill-switch for async cancellation (Per-Phase Execution Contract).

    True (for THIS phase) → ``_invoke_agent_with_timeout`` runs
    ``agent.ainvoke`` under ``asyncio.wait_for`` in a manually managed loop: on
    timeout, ``CancelledError`` propagates into the react loop and the async
    httpx client CLOSES the in-flight z.ai socket — the work actually stops
    (vs the sync path's daemon-thread abandon-then-leak that held the socket +
    ~180K-char context until the Celery time_limit SIGKILLed the worker). This
    is the contract's real cancellation.

    Resolution order: ``LLM_ASYNC_EXECUTION`` (explicit all-phases override,
    default False) wins; otherwise THIS ``phase`` must be named in
    ``AGENT_ASYNC_PHASES``. With neither set the answer is False for every
    phase — the allowlist ships empty.

    Cancellation bounds: a timeout during the LLM call cancels cleanly (async
    httpx closes the socket); a timeout during a SYNC tool (run_in_executor)
    cancels the awaiting task immediately, but that tool's executor thread
    keeps running to completion and is only reaped at process exit (bounded by
    the per-tool guards). The loop is closed WITHOUT
    ``shutdown_default_executor`` so the thread is NOT joined — the phase
    still ends on its deadline (see ``_shutdown_loop_no_executor_join``).
    """
    try:
        from django.conf import settings

        if bool(getattr(settings, "LLM_ASYNC_EXECUTION", False)):
            return True
    except Exception:
        pass
    return bool(phase) and phase in _async_phase_allowlist()


def _shutdown_loop_no_executor_join(loop) -> None:
    """Close a loop the way ``asyncio.Runner`` does — MINUS the executor join.

    Cancels leftover tasks, drains them, shuts down async generators (the
    streaming path's ``_astream``), then closes. Deliberately skips
    ``shutdown_default_executor``: joining it is exactly what made the async
    wall clock soft (see ``_invoke_agent_async``).
    """
    import asyncio

    try:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(
                asyncio.gather(*pending, return_exceptions=True)
            )
        loop.run_until_complete(loop.shutdown_asyncgens())
    finally:
        try:
            asyncio.set_event_loop(None)
        except Exception:
            pass
        loop.close()


def _with_model_identity(result, agent):
    """[wave-68 D6.1] Copy the build-time model identity onto the result dict
    so ``_persist_agent_logs`` can emit the [MODEL] telemetry row on BOTH the
    success and every dead path (a dead invoke has no messages to read
    identity from). One chokepoint — its 12 call sites stay untouched."""
    if isinstance(result, dict) and "_model_identity" not in result:
        ident = getattr(agent, "_model_identity", None)
        if ident:
            result["_model_identity"] = dict(ident)
    return result


def _invoke_agent_async(agent, messages, agent_cfg, phase, job_id, timeout):
    """Run ``agent.ainvoke`` under ``asyncio.wait_for`` in a fresh event loop.

    The graph runs synchronously today (graph.invoke from the Celery task), so
    there is no running event loop when this node executes — a fresh loop is
    safe. On timeout the ``wait_for`` cancels the ainvoke await; for an
    in-flight LLM call the CancelledError reaches the async httpx client which
    closes the z.ai socket (verified cancellable). Returns ``{"messages": []}``
    on timeout (callers treat as budget-exhausted), ``{"_error": ...}`` on
    other errors — matching the sync path's contract.
    """
    import asyncio
    import time as _time

    from .tools.context import (
        mark_invocation_cancelled,
        new_invocation_id,
        stamp_invocation,
        unstamp_invocation,
    )

    t0 = _time.monotonic()

    # [wave-24 W24-1] Per-invocation disarm id, stamped on the event-loop
    # thread: asyncio tasks copy the creating context, and the sync tools
    # ainvoke dispatches run under that copied context — so a tool orphaned
    # by the timeout cancel is disarmed by id, not by the re-armable global.
    invocation_id = new_invocation_id()
    _stamp_token = stamp_invocation(invocation_id)

    async def _run():
        return await asyncio.wait_for(
            agent.ainvoke({"messages": messages}, agent_cfg), timeout=timeout
        )

    # [wave-15 PR-2b/W15-B] Manual loop management — NOT ``asyncio.run``:
    # asyncio.run closes the loop with ``shutdown_default_executor()``, which
    # JOINS the default executor's threads. A sync tool still in flight (a
    # 600s run_scraper, a slow pre_model_hook) would hold the phase past its
    # deadline — measured: 2s deadline + 6s tool → 6.01s wall (sync path:
    # 2.00s). The old gate comment called that "the same shape as today's
    # thread abandon" — it was not: the wall clock was soft. Skipping the
    # executor join keeps the deadline honest; the abandoned tool's thread
    # finishes in the background and is reaped at process exit, the same
    # eventual bound as the sync path's leak.
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        result = loop.run_until_complete(_run())
    except asyncio.TimeoutError:
        logger.error(
            "_invoke_agent_with_timeout[%s]: ainvoke exceeded %ds wall-clock "
            "— cancelled (socket closed), returning empty (job %s)",
            phase, timeout, job_id,
        )
        # [wave-14 job-133] The container's stdout log is not the job log —
        # postmortems read SessionLog. Record the invoke death as activity
        # (it IS activity: the phase's window ended).
        _log_event_row(
            job_id, phase,
            f"[INVOKE-TIMEOUT] {phase} exceeded {timeout}s wall-clock — "
            f"invocation cancelled, phase did not complete",
        )
        # [job-329 wall] async cancellation kills the LLM await, but a sync
        # tool already in an executor thread cannot be interrupted — latch the
        # tool-context cancel so its NEXT tool call refuses (same disarm the
        # sync path applies to its abandoned thread).
        mark_invocation_cancelled(phase, invocation_id=invocation_id)
        # [wave-40 T11] An abandoned sync tool keeps walking in the executor —
        # it must stay counted against workspace disposal.
        _register_abandoned_walk(job_id, phase)
        # T0.3: the dead invocation must be DISTINGUISHABLE from a healthy
        # budget-exhausted return — both paths used to be bare {"messages": []}
        # and `_error` was read by nobody, so a wall-clock death was invisible
        # downstream (25% of code_writer's wall was these silent deaths).
        # [wave-32 A3] async twin: no _waited variable here — derive the real
        # wait from t0 so the payload names BOTH windows (the literal phrase
        # stays: all consumers are substring matches).
        _waited = _time.monotonic() - t0
        return _with_model_identity(
            {"messages": [],
             "_error": (f"wall-clock timeout after {timeout:.0f}s base "
                        f"(thread stopped at {_waited:.0f}s)"),
             "_error_class": "WallClockTimeout",
             "_waited_s": round(_waited, 1)},
            agent,
        )
    except ExecutionLeaseLostError:
        # [wave-67 L1] async twin of the sync arm's re-raise: a superseded
        # run unwinds the graph instead of returning an _error dict.
        raise
    except Exception as exc:
        import traceback

        logger.error(
            "_invoke_agent_with_timeout[%s]: ainvoke raised after %.0fms: %s: %s (job %s)",
            phase, (_time.monotonic() - t0) * 1000,
            type(exc).__name__, str(exc)[:300], job_id,
        )
        logger.error(
            "_invoke_agent_with_timeout[%s]: traceback:\n%s",
            phase, traceback.format_exc(limit=8),
        )
        return _with_model_identity(
            {"_error": str(exc)[:200], "_error_class": type(exc).__name__}, agent
        )
    finally:
        unstamp_invocation(_stamp_token)
        # Every path above (success, timeout, error): reap leftover tasks and
        # async generators, then close the loop — never joining executor
        # threads (that join was the soft wall clock).
        try:
            _shutdown_loop_no_executor_join(loop)
        except Exception:
            pass
    return _with_model_identity(result, agent)


# [wave-22 A3] Task-scoped job budget. Every phase wall clock is clamped to
# what is actually LEFT of the celery task's soft limit, so a job that burned
# hours in early phases cannot start another full 900s window and die at the
# soft limit with a billiard exception instead of a named phase (371/372).
JOB_BUDGET_FINALIZE_MARGIN = 360.0  # reserve = the soft→hard grace window
JOB_BUDGET_FLOOR = 300.0            # a phase below this is named as a breach


def _effective_timeout(
    phase_timeout: float, job_deadline: float | None, now: float,
    reserve_s: float = 0.0,
) -> tuple[float, str | None]:
    """Clamp a phase wall clock to the task-scoped budget. Pure (clock
    injected) so the math is unit-testable.

    Returns ``(effective_timeout, breach_reason)``. ``breach_reason`` is None
    when the phase fits, a named clamp when the phase was shortened, and an
    exhaustion message (with a 0.0 timeout) when only the finalize margin
    remains.

    [wave-66 F2a] ``reserve_s`` subtracts from the remaining budget BEFORE
    the clamp: a code_writer window passes the tester's floor so a late-job
    writer cannot clamp the tester into a BudgetRefused (prod 1419's finisher
    took a 447s clamp exactly because the reserve only existed on the join
    path). Default 0.0 keeps every other phase byte-identical.
    """
    if not job_deadline:
        return float(phase_timeout), None
    remaining = (
        float(job_deadline) - float(now)
        - JOB_BUDGET_FINALIZE_MARGIN - float(reserve_s)
    )
    if remaining <= 0:
        return 0.0, (
            f"job budget exhausted ({-remaining:.0f}s past the deadline minus "
            f"finalize margin)"
        )
    effective = min(float(phase_timeout), remaining)
    if effective < JOB_BUDGET_FLOOR < float(phase_timeout):
        return effective, (
            f"clamped to job budget: only {effective:.0f}s remain (floor "
            f"{JOB_BUDGET_FLOOR:.0f}s) — the task is near its soft limit"
        )
    if effective < float(phase_timeout):
        return effective, (
            f"clamped to job budget: {effective:.0f}s of "
            f"{float(phase_timeout):.0f}s requested"
        )
    return effective, None


# [wave-22 A5] Phases allowed to fast-fail on wall-clock-death-with-no-artifact.
# Deliberately NOT site_analyzer (downstream phases probe defensively) and NOT
# navigation (its failures have a redo flow, no single artifact to miss).
A5_FAST_FAIL_PHASES = frozenset({"product_analyzer"})


def _fast_fail_detail(
    phase: str,
    artifact_name: str,
    result: Any,
    *,
    output_exists: bool,
) -> str:
    """[wave-22 A5] Named fast-fail message for a wall-clock death with no
    artifact to show for it. Empty string means "do not fast-fail".

    A phase that exceeded its invoke wall clock AND produced no artifact
    cannot be rescued by the retry ladder — every rung re-burns a full window
    against the same wall (the 2.4h zombie limp of 365/370/371/372). The
    message names the phase, the missing artifact, and the last tool the
    agent got to run, so the terminal job row explains the death without a
    log dig. Trimmed contract: callers gate this to code_tester and
    product_analyzer only — code_writer's timeout arm deliberately keeps a
    usable draft, and navigation failures have their own redo flow.
    """
    if output_exists or not isinstance(result, dict):
        return ""
    err = str(result.get("_error") or "")
    _err_class = str(result.get("_error_class") or "")
    # The class is authoritative when present; the message phrase is only a
    # fallback for producers that set no class (an exception MESSAGE that
    # happens to mention a wall clock must not trigger a fast-fail).
    is_wall_clock = _err_class == "WallClockTimeout" or (
        not _err_class and "wall-clock timeout" in err
    )
    if not is_wall_clock:
        return ""
    last_tool = ""
    for _m in reversed(result.get("messages") or []):
        if _m.__class__.__name__ == "ToolMessage":
            last_tool = str(getattr(_m, "name", "") or "")
            break
    return (
        f"{phase} hit its invoke wall clock and wrote no {artifact_name} "
        f"(last tool: {last_tool or 'none'}) — failing fast instead of "
        f"burning retry windows against the same wall; re-drive to retry"
    )


def _register_abandoned_walk(job_id, phase: str) -> None:
    """[wave-40 T11] A wall-clock abandonment leaves a daemon walk running that
    no token can ever clear — record it in the invocation registry so
    finalize's workspace guard keeps counting it. Prod 765: the zombie kept
    walking inside ``run_scraper``'s body and re-created the workspace
    finalize had just rmtree'd. Best-effort on both legs: the slug comes from
    the job row (an unknown/absent job simply registers nothing), and any
    failure only means the zombie goes uncounted, never that the phase fails.
    """
    try:
        # ABSOLUTE identity, per this module's sibling rule: in-container
        # ``agents.*`` and ``webapp.agents.*`` are distinct module objects, and
        # a relative import here would put abandoned-walk entries into a
        # second store the finalize guard (``scraper.tasks``, which imports
        # ``agents.invocation_registry``) never sees. Verified importable in
        # every live context that loads this file: celery worker
        # (PYTHONPATH=/app:/app/webapp), run_node (manage.py script dir) and
        # the django test env (conftest inserts ROOT/webapp).
        from agents import invocation_registry

        slug = ""
        try:
            from scraper.models import ScrapeJob
            from scraper.tasks import _generate_slug

            _url = (
                ScrapeJob.objects.filter(pk=job_id)
                .values_list("url", flat=True)
                .first()
                if job_id
                else None
            )
            slug = _generate_slug(_url or "") if _url else ""
        except Exception as exc:
            logger.warning(
                "_invoke_agent_with_timeout[%s]: abandoned-walk slug lookup "
                "failed (job %s): %s", phase, job_id, exc,
            )
        if slug and job_id:
            invocation_registry.register_abandoned(slug, job_id)
    except Exception as exc:
        logger.warning(
            "_invoke_agent_with_timeout[%s]: abandoned-walk registration "
            "failed (job %s): %s", phase, job_id, exc,
        )


def _invoke_agent_with_timeout(
    agent, messages, agent_cfg, phase: str, job_id,
    timeout: int = _AGENT_INVOKE_TIMEOUT,
    allow_activity_extension: bool = True,
    state: dict | None = None,
    reserve_s: float = 0.0,
):
    """Run the agent with a wall-clock timeout.

    Two modes (per-phase gate, see ``_async_execution_enabled`` — default
    every-phase-sync until ``AGENT_ASYNC_PHASES`` or the ``LLM_ASYNC_EXECUTION``
    override says otherwise):

    - **async**: ``agent.ainvoke`` under ``asyncio.wait_for`` in a manually
      managed loop — on timeout the in-flight z.ai call is genuinely CANCELLED
      (httpx closes the socket) and the deadline holds even with a sync tool
      in flight.
    - **sync** (default): raw daemon thread + ``thread.join``; on timeout the
      thread is abandoned (leaks until the Celery ``time_limit`` reclaims the
      worker). Pre-Phase-4 behavior.

    Both return ``{"messages": []}`` on timeout (callers treat as
    budget-exhausted).
    """
    # [job-81 N-B] Publish the deadline so blocking tools (run_scraper's
    # browser dispatch) can refuse work that cannot finish before this fires.
    # [wave-22 A3] the phase timeout is clamped to the TASK-scoped budget
    # first (recomputed per invoke — no check-then-expire race), and the
    # CLAMPED deadline is what tools see. The deadline rides the LangGraph
    # config (stamped fresh by tasks.py at every task entry — run AND
    # resume), so an approval-resumed job gets a fresh clock by construction.
    _jd = None
    try:
        _jd = ((agent_cfg or {}).get("configurable") or {}).get("task_deadline")
        # [wave-66 F2a] the caller's reserve_s rides the clamp — the join-only
        # reserve cannot reach a refused window (prod 1419's 447s finisher).
        timeout, _clamp_reason = _effective_timeout(
            timeout, _jd, time.time(), reserve_s=reserve_s
        )
        if _clamp_reason:
            logger.warning(
                "_invoke_agent_with_timeout[%s]: %s (job %s)",
                phase, _clamp_reason, job_id,
            )
        # Refuse only when the CLAMP produced the zero (always carries a named
        # reason). A caller-supplied literal 0 keeps the legacy contract:
        # thread.join(0) fires the WallClockTimeout arm below (pinned by
        # test_iteration_economics).
        if timeout <= 0 and _clamp_reason:
            logger.error(
                "_invoke_agent_with_timeout[%s]: refusing to invoke — %s (job %s)",
                phase, _clamp_reason, job_id,
            )
            # [wave-30 W30-1] Named outcome: "never ran — out of job budget"
            # is not "ran out of time mid-work" (WallClockTimeout), and the
            # W30-2 finisher + terminal notes route on the difference.
            return _with_model_identity(
                {"messages": [], "_error": _clamp_reason,
                 "_error_class": "BudgetRefused"},
                agent,
            )
    except Exception:
        pass
    try:
        # [wave-32 D2] The tool deadline must see the window the wall-clock
        # join can actually grant: an extendable writer publishes the
        # extension CAP, so run_scraper's honesty guard no longer refuses
        # browser verification inside the 1800→2700s zone the join happily
        # waits through. The condition MIRRORS the _activity gate below — a
        # finisher window (allow_activity_extension=False) keeps the base
        # deadline so its disarm latch stays sharp. Parent-side refresh is
        # not viable: the ContextVar is copied at thread start.
        _tool_window = (
            max(float(timeout), float(_writer_extension_ceiling(state)))
            if phase in _ACTIVITY_EXTENDABLE_PHASES and allow_activity_extension
            else timeout
        )
        set_tool_deadline(time.time() + _tool_window)
    except Exception:
        pass

    if _async_execution_enabled(phase):
        return _invoke_agent_async(agent, messages, agent_cfg, phase, job_id, timeout)

    import threading

    result_box = [None]

    # [wave-24 W24-1] Mint the disarm id on the node thread and stamp it
    # INSIDE the spawned thread's context. LangGraph dispatches the agent's
    # sync tools through a ContextThreadPoolExecutor that copies the
    # submitting thread's context, so every tool call this invocation makes
    # carries the id — cancellation (below) then disarms exactly this
    # invocation, and only this one, across any number of fresh phases.
    from .tools.context import (
        mark_invocation_cancelled,
        new_invocation_id,
        stamp_invocation,
    )

    invocation_id = new_invocation_id()

    def _run():
        stamp_invocation(invocation_id)
        try:
            result_box[0] = agent.invoke({"messages": messages}, agent_cfg)
        except ExecutionLeaseLostError as exc:
            # [wave-67 L1] Preserve the instance: the return site re-raises
            # it — a superseded run must unwind the graph, not continue to
            # the next phase as if the agent merely erred.
            result_box[0] = {
                "_error": str(exc)[:200],
                "_error_class": "ExecutionLeaseLostError",
                "_error_exc": exc,
            }
        except Exception as exc:
            # Preserve the exception CLASS alongside the message: str(exc)
            # alone laundered provider outages (429 code 1302) into
            # "agent made no progress" (job-12).
            result_box[0] = {"_error": str(exc)[:200], "_error_class": type(exc).__name__}

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    # [wave-30 W30-1] Extendable phases (code_writer) poll-join with the
    # activity extension — prod 569's writer died mid-fix twice on a window
    # sized to exactly one draft cycle while tools kept firing. Every other
    # phase keeps the plain join (bit-identical legacy behavior).
    _activity = (
        _find_activity_logger(agent_cfg)
        if phase in _ACTIVITY_EXTENDABLE_PHASES and allow_activity_extension
        else None
    )
    if _activity is not None:
        # [wave-56b F6b] After a writer wall-death, reserve the tester's
        # floor out of any extension: mirrors _writer_post_death_timeout's
        # condition, but for the join the generic clamp cannot reach.
        _reserve = float(reserve_s) if reserve_s is not None else 0.0
        if not _reserve and int((state or {}).get("writer_wall_clock_timeouts") or 0) >= 1:
            _reserve = TESTER_WINDOW_FLOOR_S
        _waited = _join_with_activity_extension(
            thread,
            base_timeout=timeout,
            activity=_activity,
            fresh_s=_writer_activity_fresh_s(),
            max_timeout=_writer_extension_ceiling(state),
            job_deadline=_jd,
            reserve_s=_reserve,
        )
    else:
        _waited = float(timeout)
        thread.join(timeout=timeout)
    if thread.is_alive():
        logger.error(
            "_invoke_agent_with_timeout[%s]: agent.invoke exceeded %.0fs wall-clock "
            "— abandoning thread, returning empty (job %s)",
            phase, _waited, job_id,
        )
        # [wave-14 job-133] SessionLog twin of the async-path row (postmortems
        # read the job log, not container stdout).
        _log_event_row(
            job_id, phase,
            f"[INVOKE-TIMEOUT] {phase} exceeded {_waited:.0f}s wall-clock — "
            f"thread abandoned (leaks until the task time limit), phase did "
            f"not complete",
        )
        # [wave-30 W30-6] Persist the real-time trail: the abandoned result
        # carries no messages, so the return-value path would log ZERO real
        # calls (job 569). This is the only site that knows both the truth
        # (the callback's list) and the certainty (the thread outlived its
        # window). Once per logger; healthy paths untouched.
        _trail_logger = _activity or _find_activity_logger(agent_cfg)
        if (
            job_id
            and _trail_logger is not None
            and not getattr(_trail_logger, "trail_persisted", True)
        ):
            _trail_logger.trail_persisted = True
            try:
                from scraper.models import ToolCallLog as _TCL

                _tseq = _TCL.objects.filter(job_id=job_id).count()
                for _tc in list(getattr(_trail_logger, "calls", None) or []):
                    _TCL.objects.create(
                        job_id=job_id,
                        agent=getattr(_trail_logger, "agent_name", "") or phase,
                        tool_name=str(_tc.get("name") or "unknown"),
                        tool_call_id="",
                        call_seq=_tseq,
                        args_summary=str(_tc.get("args") or "")[:140],
                        result_summary=(
                            "real-time trail — invocation abandoned on "
                            f"wall-clock timeout after {_waited:.0f}s"
                        ),
                    )
                    _tseq += 1
                if _trail_logger.calls:
                    logger.info(
                        "_invoke_agent_with_timeout[%s]: persisted %d real-time "
                        "trail rows for the abandoned invocation (job %s)",
                        phase, len(_trail_logger.calls), job_id,
                    )
            except Exception as _trail_exc:
                logger.warning(
                    "_invoke_agent_with_timeout[%s]: trail persist failed "
                    "(job %s): %s", phase, job_id, _trail_exc,
                )
        # [job-329 wall] The abandoned thread cannot be killed, but it can be
        # DISARMED: latch the tool-context cancel so the zombie's remaining
        # LLM rounds get tool-refusal errors instead of mutating the draft
        # after the tester verdict (329: three edit_file calls at
        # 05:39:56-05:40:45, execution launched 05:41:04 on a SyntaxError).
        # [wave-24 W24-1] The latch is the per-invocation id — the legacy
        # global flag alone was re-armed by the very next set_tool_context
        # (prod 395: zombie edit_file 2s into the tester's run).
        mark_invocation_cancelled(phase, invocation_id=invocation_id)
        # [wave-67 L3] Join the zombie OFF the hot path: a daemon reaper waits
        # a bounded grace for the latch to kill the zombie at its NEXT tool
        # boundary (the refusal propagates out of agent.invoke) and reaps the
        # thread. An INLINE join here would block the abandon path on a zombie
        # that cannot die until the pipeline moves on (circular wait — the
        # next window needs the return). Either way the zombie's remaining
        # tool calls are refused (no draft-run budget burn, no file writes —
        # 1307 s209); the reaper only bounds the thread's lifetime and says
        # so loudly when the grace is outlived.
        def _reap_zombie() -> None:
            try:
                thread.join(timeout=_ZOMBIE_JOIN_GRACE_S)
                if thread.is_alive():
                    logger.warning(
                        "_invoke_agent_with_timeout[%s]: zombie outlived the "
                        "%.0fs join grace — still latched (tools refuse), "
                        "leaks until the task time limit (job %s)",
                        phase, _ZOMBIE_JOIN_GRACE_S, job_id,
                    )
            except Exception as _join_exc:
                logger.warning(
                    "_invoke_agent_with_timeout[%s]: zombie join failed "
                    "(job %s): %s", phase, job_id, _join_exc,
                )

        threading.Thread(
            target=_reap_zombie, daemon=True,
            name=f"zombie-reaper-{phase}-{job_id}",
        ).start()
        # [wave-40 T11] The abandoned thread cannot be killed either — it keeps
        # walking (and can re-create a deleted workspace via run_scraper's
        # makedirs), so it must stay counted against workspace disposal.
        _register_abandoned_walk(job_id, phase)
        # T0.3 (sync twin of the async-path marker): surface the dead invocation.
        # [wave-32 A3] Name BOTH windows: the base timeout the phase was given
        # and the wall seconds actually waited — the W30-1 extension can push
        # the real stop far past base (587's writer died at ~2700s while the
        # payload said 1800s). The literal phrase stays a prefix: every
        # consumer is a substring match. _waited_s carries the number so
        # telemetry never has to parse the string.
        return _with_model_identity(
            {"messages": [],
             "_error": (f"wall-clock timeout after {timeout:.0f}s base "
                        f"(thread stopped at {_waited:.0f}s)"),
             "_error_class": "WallClockTimeout",
             "_waited_s": round(_waited, 1)},
            agent,
        )
    # [wave-67 L1] A superseded run does not continue: re-raise so the node,
    # the graph, and the celery task unwind to the honest-failure finalize
    # (which writes status/error only — never artifacts).
    _result = result_box[0]
    if isinstance(_result, dict) and _result.get("_error_class") == "ExecutionLeaseLostError":
        raise (_result.get("_error_exc") or ExecutionLeaseLostError(
            str(_result.get("_error") or "execution lease lost")))
    return _with_model_identity(_result or {"messages": []}, agent)


def _run_budgeted_agent(
    state: ScrapeState,
    config: RunnableConfig,
    *,
    phase: str,
    display_name: str,
    agent_factory,
    message_builder,
    artifact_name: str,
    state_key: str,
    budget: int,
    budget_extended: int,
    budget_max: int,
    budget_exhausted_reason: str,
    budget_exhausted_options: list[str],
    budget_exhausted_message: str,
    missing_artifact_reason: str | None = None,
    missing_retries_state_key: str | None = None,
    missing_redo_label: str = "",
    missing_skip_label: str = "",
    missing_message: str = "",
    auto_extend_min_tool_calls: int = 5,
    artifact_fix_fn=None,
    on_success=None,
) -> dict[str, Any] | Command:
    """Shared control flow for the three budgeted analysis agents
    (site_analyzer, product_analyzer, navigation_agent).

    Encapsulates the previously triplicated pattern:
      budget-retry count math → optional budget-extension prompt → invoke →
      (on missing artifact) auto-extend-if-≥N-tool-calls → re-invoke →
      budget_exhausted_* interrupt → [missing_artifact_* interrupt].

    Per-phase variation is passed via kwargs. The ``on_success`` hook (if given)
    is applied in BOTH the primary and auto-extend success paths, normalising a
    prior asymmetry where the auto-extend path skipped phase-specific
    post-processing (e.g. product's anti-bot strategy enforcement, site's
    probe_result surfacing) — both are idempotent/additive, so applying them
    consistently is strictly safer.

    Resume contract: the budget interrupts here only SET ``interrupt_reason``
    and ``goto="human_approval"``; the actual ``interrupt()`` call site lives in
    the ``human_approval`` node, so LangGraph's interrupt_id is assigned there
    and is unaffected by this centralisation. Each phase's reason string
    (budget_exhausted_site / _product / _navigation, missing_artifact_site /
    _product) is preserved verbatim, so services.py INTERRUPT_TO_APPROVAL_TYPE
    and route_from_human_approval resume routing keep working unchanged.
    """
    job_id = state.get("job_id", 0)
    slug = state.get("site_slug", "")
    is_budget_retry = state.get("interrupt_reason") == budget_exhausted_reason
    is_missing_artifact = (
        missing_artifact_reason is not None
        and state.get("interrupt_reason") == missing_artifact_reason
    )
    # Reset on phase entry: only carry the count forward when THIS is a
    # budget-retry re-entry for THIS phase. A stale count from a prior phase
    # (e.g. site exhaustion → product reads count=1) corrupts the downstream
    # budget + skips the escalation interrupt. P0-8.
    _prior = (
        state.get("budget_retry_count", 0)
        if (is_budget_retry or is_missing_artifact)
        else 0
    )
    budget_retries = (
        _prior
        + (1 if is_budget_retry else 0)
        + (1 if is_missing_artifact else 0)
    )
    recursion_limit = budget_extended if budget_retries > 0 else budget
    _notify_phase(job_id, phase, "running")
    set_tool_context(dict(state), agent_name=phase)
    try:
        logger.info(
            "_run_budgeted_agent[%s]: starting (job %s, budget=%d, retry=%d)",
            phase,
            job_id,
            recursion_limit,
            budget_retries,
        )
        messages = message_builder(state)

        if budget_retries > 0:
            previous_summary = state.get("budget_retry_summary", "")
            augmented = (
                "## BUDGET EXTENSION\n"
                f"Previous analysis ran out of the call budget. "
                f"You now have {recursion_limit} calls.\n\n"
                "### CRITICAL INSTRUCTION\n"
                f"You MUST write {artifact_name} before running out of calls. "
                "Write the file as soon as you have enough data — do NOT explore further.\n\n"
                f"### Previous Findings\n"
                f"Use these findings to skip re-discovery. Fill any gaps and write the output file.\n\n"
                f"{previous_summary}\n\n"
                f"---\n\n"
            )
            original_content = messages[0].content
            messages = [HumanMessage(content=augmented + original_content)]

        _log_agent_context(state, display_name, messages)
        agent = agent_factory(site_slug=slug)
        agent_cfg = _agent_config(config, phase)
        hb = _start_heartbeat(job_id, display_name)
        # F5: any raise between start and stop (DB outage, agent factory
        # failure) previously leaked the self-rescheduling timer chain.
        try:
            result = _invoke_agent_with_timeout(agent, messages, agent_cfg, phase, job_id)
        finally:
            _stop_heartbeat(hb)
        _persist_agent_logs(state, result, display_name, config)

        if artifact_fix_fn is not None:
            artifact_fix_fn(slug)

        root = _get_project_root()
        output_exists = os.path.isfile(
            os.path.join(root, "workspace", slug, artifact_name)
        )

        # [wave-22 A5] Named fast-fail: a wall-clock death with no artifact
        # (fresh FS check above, at decision time) cannot be rescued by the
        # auto-extend re-invoke below — a dead thread gets no second window.
        # Terminal cleanup with a NAMED, recoverable error instead of the
        # interrupt ladder limping to SoftTimeLimitExceeded.
        if not output_exists and phase in A5_FAST_FAIL_PHASES:
            _ff_detail = _fast_fail_detail(
                phase, artifact_name, result, output_exists=False
            )
            if _ff_detail:
                logger.error(
                    "_run_budgeted_agent[%s]: fast-fail (job %s): %s",
                    phase, job_id, _ff_detail,
                )
                return Command(
                    update={
                        "messages": [],
                        "error_message": _ff_detail,
                        "execution_status": "FAILED",
                    },
                    goto="cleanup",
                )

        if output_exists:
            _notify_phase(job_id, phase, "done")
            analysis = _read_json_artifact(root, slug, artifact_name)
            if on_success is not None:
                _ret = on_success(analysis, state)
                if _ret is not None:
                    return _ret
            return {"messages": [], state_key: analysis}

        tool_call_count = sum(
            1
            for m in (result.get("messages") or [])
            if m.__class__.__name__ == "ToolMessage"
        )
        summary = _extract_previous_findings(result)

        # Auto-extend: if the agent ran out of calls BUT made real progress
        # (≥ N tool calls), give it +10 calls once and re-invoke with a
        # "write the file NOW" instruction. This catches the common case where
        # the agent was one step away from writing the artifact.
        if recursion_limit < budget_max and tool_call_count >= auto_extend_min_tool_calls:
            extended_limit = min(recursion_limit + 10, budget_max)
            logger.info(
                "_run_budgeted_agent[%s]: auto-extending budget %d -> %d for job %s (made %d tool calls)",
                phase,
                recursion_limit,
                extended_limit,
                job_id,
                tool_call_count,
            )
            augmented = (
                "## BUDGET AUTO-EXTENSION\n"
                f"You ran out of calls but made {tool_call_count} tool calls (progress detected).\n"
                f"You now have {extended_limit} calls total.\n\n"
                "### CRITICAL INSTRUCTION\n"
                f"You MUST write {artifact_name} NOW. You have all the data you need. "
                "Do NOT explore further — write the output file immediately.\n\n"
                f"### Previous Findings\n{summary}\n\n---\n\n"
            )
            original_content = message_builder(state)[0].content
            retry_messages = [HumanMessage(content=augmented + original_content)]
            agent_cfg2 = _agent_config(config, phase)
            result = _invoke_agent_with_timeout(agent, retry_messages, agent_cfg2, phase, job_id)
            _persist_agent_logs(state, result, display_name, config)

            if artifact_fix_fn is not None:
                artifact_fix_fn(slug)

            output_exists = os.path.isfile(
                os.path.join(root, "workspace", slug, artifact_name)
            )
            if output_exists:
                _notify_phase(job_id, phase, "done")
                analysis = _read_json_artifact(root, slug, artifact_name)
                if on_success is not None:
                    _ret = on_success(analysis, state)
                    if _ret is not None:
                        return _ret
                return {"messages": [], state_key: analysis}
            summary = _extract_previous_findings(result)

        # No artifact after invoke (+ optional auto-extend). First time around,
        # surface a budget-escalation interrupt; on retry, fall through to the
        # missing-artifact gate (or proceed) below.
        if budget_retries < 1:
            logger.warning(
                "_run_budgeted_agent[%s]: %s missing after run (job %s). "
                "Routing to human_approval for budget escalation.",
                phase,
                artifact_name,
                job_id,
            )
            return Command(
                update={
                    "messages": [],
                    "interrupt_reason": budget_exhausted_reason,
                    "interrupt_message": budget_exhausted_message,
                    "interrupt_options": budget_exhausted_options,
                    "interrupt_decisions": options_to_decisions(budget_exhausted_options),
                    "budget_retry_count": budget_retries,
                    "budget_retry_summary": summary,
                },
                goto="human_approval",
            )

        if missing_artifact_reason is not None:
            retries_now = int(state.get(missing_retries_state_key, 0)) + 1
            if retries_now < MAX_OUTER_RETRIES:
                logger.warning(
                    "_run_budgeted_agent[%s]: still no output (job %s, retries=%d). Offering redo.",
                    phase,
                    job_id,
                    retries_now,
                )
                options = [
                    missing_redo_label,
                    missing_skip_label,
                    "Cancel entire job",
                ]
                return Command(
                    update={
                        "messages": [],
                        "interrupt_reason": missing_artifact_reason,
                        "interrupt_message": missing_message.format(summary=summary[:500]),
                        "interrupt_options": options,
                        "interrupt_decisions": options_to_decisions(options),
                        "budget_retry_count": budget_retries,
                        "budget_retry_summary": summary,
                        missing_retries_state_key: retries_now,
                    },
                    goto="human_approval",
                )

            logger.warning(
                "_run_budgeted_agent[%s]: still no output after %d retries (job %s). Proceeding.",
                phase,
                retries_now,
                job_id,
            )
            return {
                "messages": [],
                missing_retries_state_key: retries_now,
            }

        # Navigation has no missing-artifact gate (Wave 1 removed
        # missing_artifact_navigation) — proceed with whatever we have.
        logger.warning(
            "_run_budgeted_agent[%s]: still no output after retries (job %s). Proceeding.",
            phase,
            job_id,
        )
        return {"messages": []}
    except Exception:
        _notify_phase(job_id, phase, "failed")
        raise
    finally:
        clear_tool_context()


NAVIGATION_ANALYSIS_BUDGET = 40
NAVIGATION_ANALYSIS_BUDGET_EXTENDED = 60
NAVIGATION_ANALYSIS_MAX_BUDGET = 60


def _invoke_site_analyzer(
    state: ScrapeState, config: RunnableConfig
) -> dict[str, Any] | Command:
    def _on_success(analysis: dict, st: ScrapeState):
        update: dict[str, Any] = {"messages": [], "site_analysis": analysis}
        connectivity = analysis.get("connectivity", {})
        if connectivity:
            product_url = st.get("product_url") or ""
            update["probe_result"] = {
                "url": product_url,
                "connectivity": connectivity,
                "platform": analysis.get("platform", ""),
                "anti_bot_detected": analysis.get("anti_bot_detected", False),
            }
            update["probe_url"] = product_url
        # F13: fold the old conditional-edge routing (_route_after_site_analyzer)
        # into the Command so budget/missing-artifact interrupts are NOT unioned
        # with it (LangGraph executes both a Command goto AND any registered
        # out-edges — the D6 shadow-branch bug: a paused job ran the ghost
        # update_tracker_analysis → validate_analysis chain in parallel with
        # the human_approval interrupt). This node must have NO out-edges.
        input_mode = st.get("input_mode", "url_list")
        if input_mode in ("navigation", "list_page", "search_term"):
            logger.info(
                "site_analyzer: input_mode=%s → browser_traverse (F13 Command route)",
                input_mode,
            )
            return Command(goto="browser_traverse", update=update)
        logger.info(
            "site_analyzer: input_mode=%s → update_tracker_analysis (F13 Command route)",
            input_mode,
        )
        return Command(goto="update_tracker_analysis", update=update)

    return _run_budgeted_agent(
        state,
        config,
        phase="site_analyzer",
        display_name="site-analyzer",
        agent_factory=create_site_analyzer,
        message_builder=build_site_analyzer_message,
        artifact_name="site_analysis.json",
        state_key="site_analysis",
        budget=SITE_ANALYSIS_BUDGET,
        budget_extended=SITE_ANALYSIS_BUDGET_EXTENDED,
        budget_max=SITE_ANALYSIS_MAX_BUDGET,
        budget_exhausted_reason="budget_exhausted_site",
        budget_exhausted_options=[
            "Retry with higher budget (50 calls)",
            "Continue anyway",
            "Cancel",
        ],
        budget_exhausted_message=(
            f"Site analysis did not complete — the agent used its call budget "
            f"({SITE_ANALYSIS_BUDGET} calls) without writing site_analysis.json. "
            f"This site may be complex. Choose how to proceed."
        ),
        missing_artifact_reason="missing_artifact_site",
        missing_retries_state_key="site_analysis_retries",
        missing_redo_label="Redo site analysis",
        missing_skip_label="Continue without site analysis",
        missing_message=(
            "Site analysis could not produce site_analysis.json after extended attempts. "
            "The agent explored the site but didn't write the output file.\n\n"
            "Previous findings summary:\n{summary}\n\n"
            "Choose how to proceed."
        ),
        auto_extend_min_tool_calls=5,
        artifact_fix_fn=lambda slug: _fix_json_artifact(slug, "site_analysis.json"),
        on_success=_on_success,
    )


def _live_sample_url_from_input_urls(
    slug: str, dead_url: str, project_root: str | None = None
) -> str:
    """[wave-21 T7] Pick a replacement sample URL from the job's own
    discovered ``input_urls.json``.

    Prefers the dead URL's own host (the discovery harvest is same-domain by
    construction), skips the dead URL itself, falls back to any other entry.
    Returns ``""`` when nothing usable exists — the caller then proceeds
    unchanged (and the T6 interrupt remains the honest outcome)."""
    root = project_root
    if not root:
        try:
            from django.conf import settings

            root = str(getattr(settings, "PROJECT_ROOT", "") or "")
        except Exception:
            root = ""
    path = os.path.join(root or os.getcwd(), "workspace", slug, "input_urls.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return ""
    urls: list[str] = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                urls.append(entry.strip())
            elif isinstance(entry, dict):
                urls.append(str(entry.get("url") or "").strip())
    urls = [u for u in urls if u and u != (dead_url or "").strip()]
    if not urls:
        return ""
    from urllib.parse import urlparse

    dead_host = urlparse(dead_url or "").netloc.lower()
    if dead_host:
        same_host = [u for u in urls if urlparse(u).netloc.lower() == dead_host]
        if same_host:
            return same_host[0]
    return urls[0]


def _invoke_product_analyzer(
    state: ScrapeState, config: RunnableConfig
) -> dict[str, Any] | Command:
    # Re-map mode: route_after_testing sent us here because code_tester flagged a
    # MAPPING failure (test_report.remediation.target == "mapping"). After the
    # agent re-maps the failed fields, route straight to code_writer (skipping
    # normalize/validate) so the scraper regenerates against the corrected mapping.
    _pa_test_report = state.get("test_report") or {}
    _pa_remediation = (
        _pa_test_report.get("remediation") if isinstance(_pa_test_report, dict) else None
    )
    is_remap = isinstance(_pa_remediation, dict) and _pa_remediation.get("target") == "mapping"
    if is_remap:
        logger.info(
            "_invoke_product_analyzer: RE-MAP mode (job %s) — fields %s",
            state.get("job_id", 0),
            _pa_remediation.get("fields"),
        )

    # [wave-21 T7] Loop-breaker: a re-map against a DEAD seed re-analyzes the
    # same missing page, reproduces the same guesswork mappings, and the
    # writer regenerates the same draft — job 335's freeze. If the PREVIOUS
    # analysis carries a dead-seed verdict (T6), swap the sample URL to a
    # live one the job's own discovery already found.
    _remap_state = state
    if is_remap:
        from .nodes.validate_coverage import _dead_seed_verdict

        _prev_pa = state.get("product_analysis")
        _dead = _dead_seed_verdict(_prev_pa) if isinstance(_prev_pa, dict) else ""
        if _dead:
            _swapped = _live_sample_url_from_input_urls(
                str(state.get("site_slug") or ""),
                str(state.get("sample_url") or ""),
            )
            if _swapped:
                logger.info(
                    "_invoke_product_analyzer: re-map seed swap (job %s) — previous "
                    "analysis reported %s; analyzing %s instead of dead %s",
                    state.get("job_id", 0),
                    _dead,
                    _swapped[:80],
                    str(state.get("sample_url") or "")[:80],
                )
                _remap_state = {**state, "sample_url": _swapped}
            else:
                logger.warning(
                    "_invoke_product_analyzer: re-map seed swap wanted (job %s, %s) "
                    "but input_urls.json offered no alternative URL",
                    state.get("job_id", 0),
                    _dead,
                )

    def _on_success(analysis: dict, st: ScrapeState):
        # Anti-bot ⇒ playwright (cloak). KEPT: code_writer otherwise picks the
        # discovered API (which Akamai also guards → 400). Gated by _PATCHES_ENABLED.
        # Applied in both the primary and auto-extend success paths (normalised
        # by _run_budgeted_agent): previously the auto-extend path skipped this,
        # leaking an un-enforced strategy when the second invoke produced output.
        if _PATCHES_ENABLED:
            _enforce_anti_bot_strategy(
                analysis, st.get("site_slug", ""), "product_analysis.json"
            )
        if is_remap:
            remap_count = int(st.get("remap_count", 0) or 0) + 1
            logger.info(
                "_invoke_product_analyzer: re-mapped failed fields → code_writer "
                "(remap %d, job %s)",
                remap_count,
                st.get("job_id", 0),
            )
            return Command(
                goto="code_writer",
                update={
                    "messages": [],
                    "product_analysis": analysis,
                    "remap_count": remap_count,
                    # [wave-21 T7] persist the (possibly swapped) sample URL so
                    # downstream cycles don't re-analyze the dead seed
                    "sample_url": st.get("sample_url"),
                },
            )
        # F13: happy path routes via Command (the static product_analyzer →
        # normalize_fields edge was deleted — it unioned with the budget/
        # remap Commands; the D6 shadow branch). normalize_fields keeps its
        # own static out-edge to validate_coverage.
        return Command(
            goto="normalize_fields",
            update={"messages": [], "product_analysis": analysis},
        )

    return _run_budgeted_agent(
        _remap_state,
        config,
        phase="product_analyzer",
        display_name="product-analyzer",
        agent_factory=create_product_analyzer,
        message_builder=build_product_analyzer_message,
        artifact_name="product_analysis.json",
        state_key="product_analysis",
        budget=PRODUCT_ANALYSIS_BUDGET,
        budget_extended=PRODUCT_ANALYSIS_BUDGET_EXTENDED,
        budget_max=PRODUCT_ANALYSIS_MAX_BUDGET,
        budget_exhausted_reason="budget_exhausted_product",
        budget_exhausted_options=[
            "Retry with higher budget (70 calls)",
            "Continue anyway",
            "Cancel",
        ],
        budget_exhausted_message=(
            f"Product analysis did not complete — the agent used its call budget "
            f"({PRODUCT_ANALYSIS_BUDGET} calls) without writing product_analysis.json. "
            f"This product page may be complex. Choose how to proceed."
        ),
        missing_artifact_reason="missing_artifact_product",
        missing_retries_state_key="product_analysis_retries",
        missing_redo_label="Redo product analysis",
        missing_skip_label="Continue without product analysis",
        missing_message=(
            "Product analysis could not produce product_analysis.json after extended attempts. "
            "The agent explored the page but didn't write the output file.\n\n"
            "Previous findings summary:\n{summary}\n\n"
            "Choose how to proceed."
        ),
        auto_extend_min_tool_calls=5,
        artifact_fix_fn=lambda slug: _fix_json_artifact(slug, "product_analysis.json"),
        on_success=_on_success,
    )


def _sanitize_nav_domains(analysis: dict, job_url: str) -> dict:
    """F17: blank cross-registrable-domain navigation artifacts (blank + warn).

    Prod 331 (prettylittlething.us): browser_traverse followed a footer locale
    link, so search.working_url / discovery.listing_url / every url_example
    ended up prettylittlething.com.au under a .us job — 80/80 rows shipped
    wrong-domain. No domain check existed anywhere in the chain. BLANKING
    (not rejecting) is safe because the site-root fallback upstream re-fills
    discovery.listing_url on the CORRECT domain when the artifact is empty;
    if nothing valid is found, F9 fails the job loudly instead of shipping
    contaminated data.
    """
    try:
        from experimental.nav_traversal.traversal import _registrable

        job_reg = _registrable(job_url)
        if not job_reg:
            return analysis
        blanks: list[str] = []

        def _check(value, field):
            if isinstance(value, str) and value.startswith("http") and _registrable(value) not in ("", job_reg):
                blanks.append(f"{field}={value[:60]}")
                return True
            return False

        search = analysis.get("search") or {}
        if isinstance(search, dict):
            for k in ("working_url", "listing_url_used"):
                if _check(search.get(k), f"search.{k}"):
                    search[k] = ""
        disc = analysis.get("discovery") or {}
        if isinstance(disc, dict):
            if _check(disc.get("listing_url"), "discovery.listing_url"):
                disc["listing_url"] = ""
        # [wave-19 T1.6] api_endpoint is an identity-bearing field too — a
        # cross-domain API URL sends discovery AND field mapping at the wrong
        # site (323/D1 class). Blank the URL; keep the measured evidence.
        api = analysis.get("api_endpoint")
        if isinstance(api, dict):
            if _check(api.get("url"), "api_endpoint.url"):
                api["url"] = ""
        il = analysis.get("item_links") or {}
        if isinstance(il, dict):
            examples = il.get("url_examples")
            if isinstance(examples, list):
                kept = [
                    u for u in examples
                    if not (isinstance(u, str) and u.startswith("http")
                            and _registrable(u) not in ("", job_reg))
                ]
                if len(kept) != len(examples):
                    blanks.append(f"item_links.url_examples ({len(examples) - len(kept)} dropped)")
                    il["url_examples"] = kept
        if blanks:
            logger.warning(
                "browser_traverse: F17 domain guard blanked cross-domain nav "
                "artifacts for job URL %s (registrable %s): %s",
                job_url[:60], job_reg, "; ".join(blanks),
            )
        return analysis
    except Exception as exc:
        logger.warning("F17 domain guard error (passing through): %s", exc)
        return analysis


def _nav_result_contamination(result: Any, job_url: str) -> list[str]:
    """[wave-19 T1.6] Assert a browser_traverse RESULT belongs to the job's
    site — BEFORE any navigation_analysis is built from it.

    323/D1: driven concurrently with another job on the shared Chrome, the
    navigator handed back the OTHER site's pages; the pipeline built a nav
    analysis (and measured listing tiers) against the wrong site. F17 blanks
    the artifact afterwards — this checks the source, so the poison never
    becomes an artifact.

    Flags (a non-empty return means contaminated):
      - ``goal_url`` off the job's registrable domain;
      - ``api.url`` off-domain (identity-bearing for internal_api strategy);
      - a MAJORITY of item_links off-domain (one stray affiliate/ad link is
        noise — F17 still drops the examples downstream).

    Returns a list of human-readable violations; [] means clean.
    """
    try:
        from experimental.nav_traversal.traversal import _registrable
    except Exception:
        return []
    job_reg = _registrable(job_url)
    if not job_reg:
        return []
    bad: list[str] = []

    def _off(url: str) -> bool:
        return bool(url) and _registrable(url) not in ("", job_reg)

    goal = str(getattr(result, "goal_url", "") or "")
    if goal.startswith("http") and _off(goal):
        bad.append(f"goal_url={goal[:60]}")
    api = getattr(result, "api", None)
    api_url = api.get("url") if isinstance(api, dict) else ""
    if isinstance(api_url, str) and api_url.startswith("http") and _off(api_url):
        # [wave-26/355, tightened wave-34 F3] an off-domain api.url vetoes
        # ONLY when the capture claims a POSITIVE total (count) — the same
        # predicate the strategy gate demands before arming internal_api.
        # The original disjunction (items_per_page / sample_keys) was
        # structurally always true: verify_api only emits descriptors with
        # items_per_page >= 1 and non-empty sample_keys, so the carve-out
        # never once spared a real capture. browser_traverse now drops
        # off-domain descriptors outright (F2); this arm stays as the belt
        # for direct callers (karenmillen's verbolia trap, count=25, stays
        # vetoed here).
        _count = api.get("count")
        claims_data = (
            isinstance(_count, (int, float))
            and not isinstance(_count, bool)
            and _count > 0
        )
        if claims_data:
            bad.append(f"api.url={api_url[:60]}")
    links = [u for u in (getattr(result, "item_links", []) or []) if isinstance(u, str)]
    if links:
        off_n = sum(1 for u in links if u.startswith("http") and _off(u))
        if off_n * 2 > len(links):
            bad.append(f"item_links ({off_n}/{len(links)} off-domain)")
    return bad


def _strip_off_domain_links(result: Any, job_url: str) -> tuple[Any, int]:
    """[wave-37 W37-NEW-C] Drop minority off-domain item_links; keep the run.

    Returns ``(clean_result, dropped_count)``; ``(None, dropped)`` when
    stripping cannot save the run — majority off-domain, or an off-domain
    ``api.url`` claiming data (wave-34 F3: identity-bearing, never silently
    rewritten). Uses the SAME ``_registrable`` comparator as
    ``_nav_result_contamination`` so degrade and veto can never disagree.
    Relative/anchored links are kept (only ``http…`` URLs are classified).
    """
    try:
        from experimental.nav_traversal.traversal import _registrable
    except Exception:
        # Cannot classify → cannot strip safely; pass through unmodified.
        return result, 0
    job_reg = _registrable(job_url)
    if not job_reg:
        return result, 0
    links = list(getattr(result, "item_links", []) or [])
    if not links:
        return result, 0
    clean = [
        u for u in links
        if not (isinstance(u, str) and u.startswith("http")
                and _registrable(u) not in ("", job_reg))
    ]
    dropped = len(links) - len(clean)
    api = getattr(result, "api", None)
    api_url = api.get("url") if isinstance(api, dict) else ""
    if isinstance(api_url, str) and api_url.startswith("http"):
        _count = api.get("count")
        claims_data = (
            isinstance(_count, (int, float))
            and not isinstance(_count, bool)
            and _count > 0
        )
        if claims_data and _registrable(api_url) not in ("", job_reg):
            return None, dropped
    if not clean or dropped > len(clean):
        return None, dropped
    result.item_links = clean
    return result, dropped


def _project_api_endpoint(api: Any) -> dict:
    """Project verify_api's descriptor for navigation_analysis.api_endpoint.

    Uses the "url" key (what subagents.py:2208 checks), not "api_url", and
    RETAINS the measured evidence the fetch already produced: count,
    items_per_page, sample_keys, content_type. The old projection kept only
    {url, count, items_per_page}, discarding sample_keys — which is what
    left the strategy gate with nothing but a URL to judge (job-12).
    """
    if not api or not isinstance(api, dict) or not api.get("url"):
        return api or {}
    return {
        "url": api["url"],
        "count": api.get("count"),
        "items_per_page": api.get("items_per_page"),
        "sample_keys": api.get("sample_keys"),
        "content_type": api.get("content_type"),
    }


_TRAVERSAL_LOCK_KEY = "mcp-browser:lock"
_TRAVERSAL_LOCK_TTL = 1500  # crashed holder self-heals after 25 min
_TRAVERSAL_LOCK_WAIT = 900  # a walker waits up to 15 min for its turn
_TRAVERSAL_LOCK_POLL = 5.0

# compare-and-delete Lua: release ONLY if we still own the lock (a timed-out
# walker whose TTL expired must not delete the live holder's key)
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# [wave-38 W38-A5] compare-and-expire: renew ONLY if we still own the lock
_RENEW_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


def _traversal_redis():
    """Redis client for the traversal lock. Deliberately NOT django.core.cache:
    settings.py configures no CACHES, so that defaults to LocMemCache —
    per-process, invisible across prefork workers (jobs 351/352 both
    "acquired" simultaneously). Redis is shared (celery broker)."""
    import redis
    from django.conf import settings

    return redis.Redis.from_url(
        settings.REDIS_URL, socket_connect_timeout=5, socket_timeout=5
    )


@contextmanager
def _mcp_browser_lock(
    job_id: int,
    wait_timeout: float = _TRAVERSAL_LOCK_WAIT,
    poll_interval: float = _TRAVERSAL_LOCK_POLL,
):
    """Serialize MCP-browser walks across workers.

    [jobs 349/350] browser_traverse drives the ONE shared Playwright MCP
    Chrome. Two concurrent jobs (prefork workers 1 and 2) interleaved their
    walks — job 349 (nike.in) observed the pages job 350 (karenmillen) was
    browsing, and the wave-19 cross-domain guard honestly refused the
    poisoned result. The lock (Redis SET NX EX) gives each walk exclusive
    access; the TTL means a crashed holder can't deadlock the queue. On
    timeout the walker PROCEEDS (acquired=False) — availability over
    deadlock, with a loud log; the cross-domain guard stays the honesty
    backstop for a still-colliding walk.
    """
    client = _traversal_redis()
    deadline = time.monotonic() + wait_timeout
    acquired = False
    waited = 0.0
    holder = None
    while True:
        if client.set(_TRAVERSAL_LOCK_KEY, str(job_id), nx=True, ex=_TRAVERSAL_LOCK_TTL):
            acquired = True
            break
        holder = client.get(_TRAVERSAL_LOCK_KEY)
        if waited >= 60.0 and waited % 60.0 < poll_interval:
            logger.info(
                "[TRAVERSAL-LOCK] job %s still waiting for the MCP browser "
                "(held by %s, waited %.0fs)",
                job_id, holder, waited,
            )
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_interval)
        waited += poll_interval
    if acquired:
        logger.info("[TRAVERSAL-LOCK] job %s acquired the MCP browser", job_id)
    else:
        logger.warning(
            "[TRAVERSAL-LOCK] job %s PROCEEDING WITHOUT the MCP browser lock "
            "(held by %s, waited %.0fs) — walks may interleave; the "
            "cross-domain guard is the backstop",
            job_id, holder, waited,
        )
    try:
        yield acquired
    finally:
        if acquired:
            client.eval(
                _RELEASE_LOCK_LUA, 1, _TRAVERSAL_LOCK_KEY, str(job_id)
            )
            logger.info(
                "[TRAVERSAL-LOCK] job %s released the MCP browser", job_id
            )


def _traverse_heartbeat_writer(job_id, *, renew_lock: bool = False):
    """[wave-30 W30-8] SessionLog heartbeat writer for the browser_traverse
    walk.

    Prod 569: the MCP walk ran silent for the better part of an hour —
    nothing distinguished a healthy walk from a wedged one. The traversal
    calls this at most every 300s with step/elapsed info; each call becomes
    one ``[NAV-TRAVERSE]`` system row (agent-heartbeat idiom). Failures are
    swallowed: telemetry must never break the walk.

    [wave-38 W38-A5/D4] With renew_lock=True (the caller holds the traversal
    lock), a beat showing PROGRESS (actions increased since the previous
    beat) also renews the lock TTL. Stalled walks stop renewing → TTL expiry
    keeps today's crashed-holder self-heal; a healthy walk longer than the
    TTL (1500s) no longer silently outlives its own lock (ceiling is 3600s).
    """
    last_actions = 0

    def _write(info: dict) -> None:
        nonlocal last_actions
        try:
            from scraper.models import SessionLog

            # [wave-55 H9b] allocated under the job lock (see helper).
            with _session_seq_alloc(job_id) as alloc:
                SessionLog.objects.create(
                    job_id=job_id,
                    role=SessionLog.ROLE_SYSTEM,
                    agent="browser_traverse",
                    content=(
                        f"[NAV-TRAVERSE] step {info.get('step', '?')} elapsed "
                        f"{int(info.get('elapsed_s') or 0)}s actions="
                        f"{info.get('actions', '?')} ({info.get('reason', 'step')})"
                    ),
                    seq=alloc(),
                )
        except Exception as exc:
            logger.debug("traverse heartbeat write failed (job %s): %s", job_id, exc)
        if renew_lock:
            try:
                _actions = int(info.get("actions") or 0)
                if _actions > last_actions:
                    last_actions = _actions
                    client = _traversal_redis()
                    client.eval(
                        _RENEW_LOCK_LUA, 1, _TRAVERSAL_LOCK_KEY,
                        str(job_id), _TRAVERSAL_LOCK_TTL,
                    )
            except Exception as exc:
                logger.debug(
                    "traverse lock renewal failed (job %s): %s", job_id, exc
                )

    return _write


def _retraverse_locked(
    url: str, content_type: str, query: str, job_id: int, *,
    wait_timeout: float = 150.0,
):
    """[wave-38 W38-A1/A4] ONE recovery walk under a freshly-acquired lock.

    Serves both recovery arms: the W38-A1 wrong-site abort and the T1.6
    cross-domain contamination. The old forced re-traverse ran OUTSIDE the
    lock — a guaranteed bleed window, and the exact shape that made 412
    possible.

    Lock-and-walk ONLY (D5): on lock-busy (bounded ~2.5 min wait — never
    stack another 15-minute walker behind the walk that poisoned this one)
    or a walk exception, return an honest not-reached result and let the
    NODE's existing ``if not result.reached:`` HTTP fallback be the single
    HTTP lane. An internal lane here would run HTTP traverse TWICE per
    recovery; and the node re-runs T1.6 contamination after that fallback,
    so a lock-busy sentinel can never silently substitute for a real walk.
    ALWAYS returns a TraversalResult; never raises.
    """
    from experimental.nav_traversal.traversal import TraversalResult

    def _not_reached(notes: str):
        return TraversalResult(
            False, None, [url], "unknown", None, {}, [url], [], notes,
            discovery={"listing_url": None, "listing_reached": False,
                       "pagination": None},
        )

    try:
        with _mcp_browser_lock(job_id, wait_timeout=wait_timeout) as acquired:
            if acquired:
                from experimental.nav_traversal.traversal import (
                    browser_traverse,
                )

                return browser_traverse(
                    url, content_type, query,
                    trust_start_as_listing=False,
                    job_id=job_id,
                    heartbeat_fn=(
                        _traverse_heartbeat_writer(job_id, renew_lock=True)
                        if job_id else None
                    ),
                )
            return _not_reached(
                f"re-traverse lock busy after {wait_timeout:.0f}s "
                f"(job {job_id}) — HTTP lane"
            )
    except Exception as exc:
        logger.exception(
            "browser_traverse: locked re-traverse failed (job %s)", job_id
        )
        # Notes carry the exception TYPE only — this sentinel passes the
        # node's `if "MCP" in notes:` router, and an embedded message (e.g.
        # "MCP session closed") would divert recovery into the
        # navigate_explore fallback: the same shared browser we just found
        # dirty. Full detail is already in the logger.exception traceback.
        return _not_reached(f"locked re-traverse failed: {type(exc).__name__}")


def _claim_mcp_walk(job_id: int) -> None:
    """[wave-42 T2] Tell browser-service this walk is driving the MCP Chrome.

    The one-shot SSE architecture makes browser-service's client-connected
    check blind BETWEEN tool calls (each call is a transient connection; the
    150s+ LLM turns read as idle), so the idle MCP recycle
    (MCP_IDLE_RECYCLE) needs this explicit walk window — POSTed with the
    node's whole walk budget + grace as TTL. Best-effort: every failure is
    swallowed and the recycle then falls back to the in-flight-call check
    alone (today's behavior, never worse). Fired unconditionally — a
    browser-service without the endpoint 404s harmlessly.
    """
    try:
        from django.conf import settings

        ttl = int(float(os.environ.get("NAV_TRAVERSE_MAX_TIMEOUT") or 3600)) + 600
        url = getattr(settings, "BROWSER_SERVICE_URL", "").rstrip("/") + "/mcp/walk-claim"
        requests.post(url, json={"ttl_s": ttl, "job_id": job_id}, timeout=5)
    except Exception as exc:
        logger.debug("walk-claim POST failed (job %s): %s", job_id, exc)


def _invoke_navigation_traverse(
    state: ScrapeState, config: RunnableConfig
) -> dict[str, Any] | Command:
    """Graph wrapper for the browser-driven navigation traversal node.

    Replaces the 3-node navigation_explore → navigation_agent → navigation_synthesize
    pipeline with a single browser_traverse call (LLM-driven MCP browser walk from
    the homepage to a listing page). The TraversalResult is converted to the same
    navigation_analysis dict shape that downstream nodes (product_analyzer, etc.)
    already consume. Falls back to the archived navigate_explore + navigate_synthesize
    when the MCP browser is unavailable.
    """
    job_id = state.get("job_id", 0)
    slug = state.get("site_slug", "")
    url = state.get("url", "")
    content_type = state.get("page_type", "product")
    query = state.get("search_criteria", "") or ""

    _notify_phase(job_id, "browser_traverse", "running")
    # [wave-42 T2] claim the MCP Chrome for this node's whole budget (walk,
    # re-traverse, and the navigate_explore fallback all ride it) so the
    # browser-service idle recycle can never restart under us.
    _claim_mcp_walk(job_id)
    try:
        from experimental.nav_traversal.traversal import browser_traverse, traverse

        _input_mode = state.get("input_mode") or ""
        # [jobs 349/350] the walk drives the ONE shared MCP Chrome — hold the
        # cross-worker lock so concurrent jobs take turns instead of
        # interleaving pages into each other's traversal results.
        with _mcp_browser_lock(job_id) as _lock_held:
            result = browser_traverse(
                url, content_type, query,
                # [wave-34 T34-2] a PDP-flipped job must never trust its seed
                # as a listing even if a stale route still lands here.
                trust_start_as_listing=(
                    _input_mode in ("list_page", "search_term")
                    and not state.get("pdp_seed_flip")
                ),
                # [wave-38 W38-A1] in-walk wrong-site assertion anchor.
                job_id=job_id,
                # [wave-30 W30-8] heartbeat rows every 300s + the
                # NAV_TRAVERSE_MAX_TIMEOUT hard ceiling (resolved inside
                # traversal.py) — the walk is otherwise invisible in
                # SessionLog (prod 569). [wave-38 W38-A5] the heartbeat
                # renews the lock TTL on progress when we hold the lock.
                heartbeat_fn=(
                    _traverse_heartbeat_writer(job_id, renew_lock=_lock_held)
                    if job_id else None
                ),
            )

        # [wave-38 W38-A1/D1] The walk aborted because the shared tab was on
        # another site. Recover with ONE locked+quiesced walk BEFORE any
        # generic fallback: the HTTP lane fails on JS listings, and the
        # navigate_explore fallback drives the SAME browser we just found
        # dirty. (The abort notes never contain "MCP" — routing contract.)
        if getattr(result, "wrong_site_abort", False):
            logger.error(
                "browser_traverse: wrong-site abort (job %s) — browser tab "
                "on %s; ONE locked re-traverse",
                job_id, (result.wrong_site_url or "")[:80],
            )
            result = _retraverse_locked(url, content_type, query, job_id)

        # MCP unavailable → fall back to the archived deterministic explorer +
        # synthesizer (imported lazily here so the fallback path is self-contained).
        if "MCP" in (result.notes or ""):
            logger.info(
                "browser_traverse: MCP unavailable (%s) — falling back to "
                "navigate_explore + navigate_synthesize (job %s)",
                result.notes, job_id,
            )
            from .nodes.navigate_explore import navigate_explore
            from .nodes.navigate_synthesize import navigate_synthesize

            explore_result = None
            with _mcp_browser_lock(job_id):
                explore_result = navigate_explore(dict(state), config)
            if isinstance(explore_result, dict):
                state.update(explore_result)
            synth_result = navigate_synthesize(dict(state), config)
            # F17: apply the same domain guard on the fallback path's analysis
            if isinstance(synth_result, dict):
                _na = synth_result.get("navigation_analysis")
                if isinstance(_na, dict):
                    synth_result["navigation_analysis"] = _sanitize_nav_domains(_na, url)
            _notify_phase(job_id, "browser_traverse", "done")
            # [wave-26/D6 hotfix, job 348] Command-routed node — the static
            # edge to product_analyzer was UNIONED with the cross-domain
            # Command(goto="cleanup") below and BOTH destinations ran. Every
            # return here must carry its own goto (F13 precedent).
            return Command(
                goto="product_analyzer",
                update=synth_result if isinstance(synth_result, dict) else {"messages": []},
            )

        # browser_traverse didn't reach the goal (but MCP was available) —
        # fall back to the HTTP-first traverse() which handles form-driven
        # sites (locumtenens QuickSearch) and API discovery (aya) that the
        # LLM-driven browser approach couldn't complete within its budget.
        if not result.reached:
            logger.info(
                "browser_traverse: didn't reach goal (%s) — falling back to "
                "HTTP traverse() (job %s)",
                result.notes, job_id,
            )
            fb_result = traverse(url, content_type, query)
            if fb_result.reached:
                result = fb_result  # use the fallback's result
                logger.info(
                    "HTTP traverse fallback reached goal: %s (job %s)",
                    result.goal_url, job_id,
                )
            else:
                logger.info(
                    "HTTP traverse also didn't reach goal — using best partial (job %s)",
                    job_id,
                )

        # [wave-34 F2] An off-domain api descriptor can never arm internal_api
        # (the strategy gate demands count > 0 for the endpoint), and on
        # widget-heavy storefronts the ONLY capture that survives verify_api
        # is a third-party marketing XHR (prod 614 klaviyo / 620 useinsider /
        # 625 klaviyo / 626 bluecore) while discovery itself was healthy
        # (10-92 on-domain item links). Drop the descriptor here and proceed
        # on detail_links instead of vetoing a healthy job. Off-domain
        # goal_url or an item-link MAJORITY still trips the T1.6 guard below —
        # the 323/D1 wrong-site arms are untouched.
        _api = getattr(result, "api", None)
        if isinstance(_api, dict) and str(_api.get("url") or "").startswith("http"):
            try:
                from experimental.nav_traversal.traversal import (
                    _registrable as _reg_api,
                )

                _job_reg = _reg_api(url)
                if _job_reg and _reg_api(str(_api["url"])) not in ("", _job_reg):
                    logger.error(
                        "browser_traverse: dropping off-domain api capture (job %s): "
                        "%s — discovery stays on %s",
                        job_id, str(_api["url"])[:100], _job_reg,
                    )
                    result.api = {}
                    result.mechanism = (
                        "detail_links"
                        if getattr(result, "item_links", None)
                        else "unknown"
                    )
            except Exception as _exc_api:
                logger.debug(
                    "browser_traverse: api registrable check skipped: %s", _exc_api
                )

        # [wave-19 T1.6] Same-domain assertion on the traversal RESULT — the
        # 323/D1 wall. A concurrent drive on the shared Chrome can hand this
        # job the OTHER site's pages; F17 blanks the artifact afterwards, but
        # by then discovery is aimed at the wrong domain. Assert BEFORE the
        # analysis exists: contaminated → ONE forced-homepage re-traverse;
        # still contaminated → honest fail. Never build a nav analysis for
        # the wrong site.
        _bad = _nav_result_contamination(result, url)
        if _bad:
            # [wave-37 W37-NEW-C] Degradation before drama: minority
            # off-domain noise (klaviyo static forms, affiliate rows) in an
            # otherwise-on-site capture drops the bad links and keeps the
            # run — a forced re-traverse costs a full browser window and
            # re-reads the same carousel. Majority off-domain and
            # identity-bearing off-domain api captures still refuse (the
            # (None, …) case), preserving the 323/D1 veto below.
            _stripped, _dropped = _strip_off_domain_links(result, url)
            if _stripped is not None:
                result = _stripped
                logger.warning(
                    "browser_traverse: degraded traversal result (job %s, "
                    "url %s): dropped %d off-domain link(s), kept %d "
                    "on-domain — %s",
                    job_id, url[:80], _dropped,
                    len(getattr(result, "item_links", []) or []),
                    "; ".join(_bad),
                )
            else:
                logger.error(
                    "browser_traverse: CROSS-DOMAIN traversal result (job %s, url %s): %s "
                    "— ONE forced-homepage re-traverse",
                    job_id, url[:80], "; ".join(_bad),
                )
                _retry = _retraverse_locked(url, content_type, query, job_id)
                _bad2 = _nav_result_contamination(_retry, url)
                if not _bad2:
                    logger.warning(
                        "browser_traverse: forced re-traverse is CLEAN — replacing the "
                        "poisoned result (job %s)",
                        job_id,
                    )
                    result = _retry
                else:
                    logger.error(
                        "browser_traverse: still cross-domain after re-traverse "
                        "(job %s): %s — honest fail, no nav analysis will be built",
                        job_id, "; ".join(_bad2),
                    )
                    _notify_phase(job_id, "browser_traverse", "failed")
                    return Command(
                        goto="cleanup",
                        update={
                            "error_message": (
                                "Navigator returned cross-domain traversal results twice "
                                f"(job url {url[:80]}): {'; '.join(_bad2)}. Refusing to "
                                "build a navigation analysis for the wrong site."
                            )[:2000],
                            "navigation_analysis": {},
                        },
                    )

        # Extract item URL examples so product_analyzer + code_tester have
        # ready-made sample URLs (avoids ~6.5 min of auto-discovery). Prefer the
        # real item hrefs browser_traverse captured from the RENDERED goal page
        # (correct for CSR/JS-rendered listings — Coveo/React/Vue). Fall back to a
        # plain HTTP fetch + link parse ONLY when no browser item links exist
        # (SSR pages where the raw HTML already contains the item anchors).
        url_examples: list[str] = list(getattr(result, "item_links", []) or [])[:20]
        if not url_examples and result.goal_url:
            try:
                from experimental.nav_traversal.traversal import (
                    _default_fetch,
                    extract_links,
                )

                page_resp = _default_fetch(result.goal_url)
                if page_resp.get("ok"):
                    links = extract_links(page_resp.get("text", ""), result.goal_url)
                    url_examples = [
                        link["href"] for link in links[:20] if link.get("href")
                    ]
            except Exception as exc:
                logger.info(
                    "browser_traverse: url_examples extraction failed (%s)", exc
                )
            if url_examples:
                logger.info(
                    "browser_traverse: extracted %d url_examples from goal page (job %s)",
                    len(url_examples), job_id,
                )
        elif url_examples:
            logger.info(
                "browser_traverse: using %d browser-captured item links as url_examples (job %s)",
                len(url_examples), job_id,
            )

        # ── Listing-reachability fallback (uindex class) ────────────────────
        # browser_traverse can exhaust its budget without judging any page a
        # listing (Cloudflare wall, JS gate, slow render) → discovery comes back
        # {listing_url: null, listing_reached: false}. That cascades to no
        # discovery_config, a detail-page sample, and 0 items — even when the
        # site ROOT is a perfectly good listing (uindex homepage: 120 torrents,
        # HTTP 200). When the navigator didn't reach a listing but the site root
        # is already proven reachable (probe_result.connectivity.method_that_worked,
        # populated upstream by check_accessibility — ZERO new network calls),
        # fall back to the root as the listing. Fixes the value at the source so
        # every downstream consumer (run_execution, _derive_strategy, code_writer)
        # reads the corrected URL. url_list mode is exempt — it has no listing.
        _disc_fb = dict(getattr(result, "discovery", {}) or {})
        _input_mode = (state.get("input_mode") or "").strip()
        _probe = state.get("probe_result") or {}
        _conn = _probe.get("connectivity") if isinstance(_probe, dict) else None
        _root_method = ""
        if isinstance(_conn, dict):
            _root_method = str(_conn.get("method_that_worked") or "").strip()
        # Site ORIGIN (scheme+host), NOT state.url verbatim — the input URL can be
        # a detail/sample page (uindex job 184 submitted a details.php?id=... URL).
        # Falling back to that would point discovery at a single detail page.
        _site_root = ""
        try:
            from urllib.parse import urlparse as _urlparse
            _p = _urlparse((state.get("url") or "").strip())
            if _p.scheme in ("http", "https") and _p.netloc:
                _site_root = f"{_p.scheme}://{_p.netloc}/"
        except Exception:
            _site_root = ""
        if (
            _input_mode in ("navigation", "list_page", "search_term")
            and _site_root
            and _root_method
            and not _disc_fb.get("listing_reached")
        ):
            # list_page: the user EXPLICITLY provided the listing URL
            # (search_criteria) — prefer it over the site root. The traverse
            # probe failing to reach it (empty page-state / JS gate / anti-bot
            # wall) says nothing about the EXECUTION browser (cloak=True full
            # stealth via browser_service), which is far more capable than the
            # probe. Substituting the site root silently redirects discovery to
            # homepage featured links (rmwilliams job 227: 12 sweatshirts +
            # belts/boot-polish/mug instead of the requested sweatshirts
            # listing). navigation/search_term keep the root fallback — their
            # "listing" is genuinely discovered, not user-specified.
            _fallback_listing = _site_root
            if _input_mode == "list_page":
                # Job 309 (pillowtalk e2e): search_criteria is how INTAKE carries
                # the listing URL, but a list_page job's `url` field is ALSO the
                # user-provided listing by definition — jobs submitted without
                # search_criteria (quick form / API / shell) fell through to the
                # site root, silently redirecting discovery to homepage featured
                # links (the exact rmwilliams job-227 failure this branch exists
                # to prevent). Candidate order: search_criteria → state.url → root.
                _crit = first_criteria_url(state.get("search_criteria"))
                try:
                    _cp = _urlparse(_crit)
                    if _cp.scheme in ("http", "https") and _cp.netloc == _p.netloc:
                        _fallback_listing = _crit
                except Exception:
                    pass
                if _fallback_listing is _site_root:
                    try:
                        _up = _urlparse((state.get("url") or "").strip())
                        if _up.scheme in ("http", "https") and _up.netloc == _p.netloc:
                            _fallback_listing = _up.geturl()
                    except Exception:
                        pass
            _disc_fb = {
                "listing_url": _fallback_listing,
                "listing_reached": True,
                "pagination": _disc_fb.get("pagination") or {"type": "load_more"},
            }
            logger.warning(
                "browser_traverse: listing not reached — falling back to %s (via %s, job %s)",
                _fallback_listing, _root_method, job_id,
            )

        # [jobs 83/88 RCA] The traversal result IS the discovery contract the
        # whole pipeline leans on — surface it in the job log. This phase
        # previously emitted zero SessionLog rows, so neither RCA could be
        # reconstructed from the UI.
        _reached = getattr(result, "reached", "?")
        _goal_url = str(getattr(result, "goal_url", "") or "")[:120]
        _listing_url = str(_disc_fb.get("listing_url") or "")[:120]
        _mechanism = getattr(result, "mechanism", "") or "?"
        _goal_method = getattr(result, "goal_method", "GET") or "GET"
        _notes = str(getattr(result, "notes", "") or "")[:200]
        _log_event_row(
            job_id,
            "navigator",
            "[NAV-SUMMARY] "
            f"reached={_reached} working_url={_goal_url} listing_url={_listing_url} "
            f"listing_reached={_disc_fb.get('listing_reached')} "
            f"mechanism={_mechanism} form_method={_goal_method} "
            f"item_links={len(url_examples or [])} notes={_notes}",
        )

        analysis = {
            "discovery_method": "browser_traverse" if result.reached else "fallback",
            "search": {
                "working_url": result.goal_url,
                "has_search": True,
                # propagate form-POST replay info so code_writer can replay the search
                "form_method": result.goal_method if hasattr(result, "goal_method") else "GET",
                "form_data": dict(result.goal_data) if hasattr(result, "goal_data") and result.goal_data else {},
                "form_action": result.goal_request_url if hasattr(result, "goal_request_url") else "",
            },
            "item_links": {
                "url_examples": url_examples,
                # propagate signals so code_writer has SOMETHING to work with
                "signals": result.signals if hasattr(result, "signals") else {},
            },
            "data_source": getattr(result, "mechanism", "") or "unknown",
            # Bug fix: use "url" key (what subagents.py:2208 checks), not "api_url".
            # Preserve count/items_per_page so _derive_strategy can gate the
            # internal_api override on the API having DEMONSTRABLY returned records
            # (items_per_page>0) — a bare URL with 0 results (Coveo /coveo/rest/search
            # returns totalCount=0 without the browser's filter) must NOT trigger
            # internal_api, or the job diverts from playwright to a doomed strategy.
            "api_endpoint": _project_api_endpoint(result.api),
            "rendering_verified": "browser",
            # propagate the full path so downstream can see how we got here
            "traversal_path": result.path[:8] if hasattr(result, "path") else [],
            # Phase 1 (JS-listing+pagination class fix): carry the discovery
            # contract (listing_reached, listing_url, pagination type) from the
            # navigator through state to run_execution + code_writer. The
            # navigator ALREADY detects these; the graph must not drop them.
            "discovery": _disc_fb,
            "pagination": _disc_fb.get("pagination") or {},
            # [wave-48 T4a] Honest traverse signals, persisted at last. The
            # root fallback above fabricates discovery.listing_reached=True —
            # downstream gates need what the TRAVERSE itself concluded (its
            # reached verdict, notes, and the wrong-site abort flag), which
            # the artifact never carried.
            "traverse_reached": bool(result.reached),
            "traverse_notes": str(getattr(result, "notes", "") or "")[:200],
            "wrong_site_abort": bool(getattr(result, "wrong_site_abort", False)),
            "wrong_site_url": str(getattr(result, "wrong_site_url", "") or ""),
        }

        # F17: blank cross-registrable-domain artifacts before persisting.
        analysis = _sanitize_nav_domains(analysis, url)

        # Persist to workspace/{slug}/navigation_analysis.json
        root = _get_project_root()
        na_path = os.path.join(root, "workspace", slug, "navigation_analysis.json")
        try:
            os.makedirs(os.path.dirname(na_path), exist_ok=True)
            with open(na_path, "w", encoding="utf-8") as f:
                json.dump(analysis, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            logger.warning(
                "browser_traverse: failed to write navigation_analysis.json: %s", exc
            )

        _notify_phase(job_id, "browser_traverse", "done")
        # [wave-26/D6 hotfix, job 348] self-routed (static edge removed).
        return Command(
            goto="product_analyzer",
            update={"navigation_analysis": analysis, "messages": []},
        )
    except Exception as exc:
        logger.exception("_invoke_navigation_traverse failed (job %s): %s", job_id, exc)
        _notify_phase(job_id, "browser_traverse", "failed")
        # [wave-26/D6 hotfix, job 348] self-routed (static edge removed) — a
        # bare dict return would dead-end the graph now.
        return Command(goto="product_analyzer", update={"messages": []})


# ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
# ARCHIVED @_with_api_retry
# ARCHIVED def _invoke_navigation_agent(
# ARCHIVED     state: ScrapeState, config: RunnableConfig
# ARCHIVED ) -> dict[str, Any] | Command:
# ARCHIVED     return _run_budgeted_agent(
# ARCHIVED         state,
# ARCHIVED         config,
# ARCHIVED         phase="navigation_agent",
# ARCHIVED         display_name="navigation-agent",
# ARCHIVED         agent_factory=create_navigation_agent,
# ARCHIVED         message_builder=build_navigation_agent_message,
# ARCHIVED         artifact_name="navigation_analysis.json",
# ARCHIVED         state_key="navigation_analysis",
# ARCHIVED         budget=NAVIGATION_ANALYSIS_BUDGET,
# ARCHIVED         budget_extended=NAVIGATION_ANALYSIS_BUDGET_EXTENDED,
# ARCHIVED         budget_max=NAVIGATION_ANALYSIS_MAX_BUDGET,
# ARCHIVED         budget_exhausted_reason="budget_exhausted_navigation",
# ARCHIVED         budget_exhausted_options=[
# ARCHIVED             "Retry with higher budget",
# ARCHIVED             "Continue anyway",
# ARCHIVED             "Cancel",
# ARCHIVED         ],
# ARCHIVED         budget_exhausted_message=(
# ARCHIVED             f"Navigation analysis did not complete — the agent used its call budget "
# ARCHIVED             f"({NAVIGATION_ANALYSIS_BUDGET} calls) without writing navigation_analysis.json. "
# ARCHIVED             f"This site may have complex navigation. Choose how to proceed."
# ARCHIVED         ),
# ARCHIVED         missing_artifact_reason=None,
# ARCHIVED         auto_extend_min_tool_calls=3,
# ARCHIVED     )
# ARCHIVED
# ARCHIVED
# ARCHIVED def _explore_findings_solid(findings: dict) -> bool:
# ARCHIVED     """True when the deterministic explorer already found a real listing + data.
# ARCHIVED
# ARCHIVED     Used to decide whether to SKIP the heavy navigation_agent. "Solid" = a
# ARCHIVED     working listing URL AND a real data signal: embedded-JSON blob, a captured
# ARCHIVED     backend API endpoint, or >=10 real detail links. (Classic-search forms are
# ARCHIVED     handled separately by ``_explore_has_classic_form`` — they still need the
# ARCHIVED     agent to drive the form even when findings look solid.)
# ARCHIVED     """
# ARCHIVED     if not isinstance(findings, dict):
# ARCHIVED         return False
# ARCHIVED     lp = findings.get("listing_page") or {}
# ARCHIVED     working_url = bool((lp.get("url") or "").strip())
# ARCHIVED     ds = lp.get("data_source")
# ARCHIVED     real_links = len(lp.get("product_links") or [])
# ARCHIVED     has_api = bool(findings.get("api_endpoints") or lp.get("api_endpoints"))
# ARCHIVED     solid_data = (
# ARCHIVED         ds == "embedded_json"
# ARCHIVED         or has_api
# ARCHIVED         or (ds == "detail_links" and real_links >= 10)
# ARCHIVED     )
# ARCHIVED     return working_url and bool(solid_data)
# ARCHIVED
# ARCHIVED
# ARCHIVED def _explore_has_classic_form(findings: dict) -> bool:
# ARCHIVED     """True when explore detected a classic multi-select POST search form.
# ARCHIVED
# ARCHIVED     Those forms (e.g. locumtenens QuickSearch) need the agent's browser tools to
# ARCHIVED     drive, so they trigger a navigation_agent handoff even when explore is solid.
# ARCHIVED     """
# ARCHIVED     if not isinstance(findings, dict):
# ARCHIVED         return False
# ARCHIVED     lp = findings.get("listing_page") or {}
# ARCHIVED     hn = findings.get("homepage_nav") or {}
# ARCHIVED     return bool(
# ARCHIVED         findings.get("classic_search")
# ARCHIVED         or (hn.get("classic_search") if isinstance(hn, dict) else None)
# ARCHIVED         or (lp.get("classic_search") if isinstance(lp, dict) else None)
# ARCHIVED     )
# ARCHIVED
# ARCHIVED
# ARCHIVED def _navigation_handoff_decision(findings: dict, anti_bot: bool) -> tuple[bool, str | None]:
# ARCHIVED     """Decide whether to hand off to the LLM navigation_agent after explore.
# ARCHIVED
# ARCHIVED     Returns ``(handoff, reason)``. ``handoff=False`` means SKIP the agent (explore
# ARCHIVED     succeeded) and let ``navigation_synthesize`` build the analysis from findings.
# ARCHIVED     Rules: never hand off for anti-bot (agent's MCP browser isn't cloak-enabled);
# ARCHIVED     hand off when explore is NOT solid OR a classic POST form was detected.
# ARCHIVED     """
# ARCHIVED     if anti_bot:
# ARCHIVED         return False, None
# ARCHIVED     solid = _explore_findings_solid(findings)
# ARCHIVED     form = _explore_has_classic_form(findings)
# ARCHIVED     if (not solid) or form:
# ARCHIVED         return True, ("form_driving_needed" if form else "explore_insufficient")
# ARCHIVED     return False, None
# ARCHIVED
# ARCHIVED
# ARCHIVED def _invoke_navigation_explore(
# ARCHIVED     state: ScrapeState, config: RunnableConfig
# ARCHIVED ) -> dict[str, Any] | Command:
# ARCHIVED     """Graph wrapper for the deterministic navigation exploration node."""
# ARCHIVED     from .nodes.navigate_explore import navigate_explore as _explore
# ARCHIVED
# ARCHIVED     job_id = state.get("job_id", 0)
# ARCHIVED     _notify_phase(job_id, "navigation_explore", "running")
# ARCHIVED     try:
# ARCHIVED         result = _explore(dict(state), config)
# ARCHIVED         _notify_phase(job_id, "navigation_explore", "done")
# ARCHIVED
# ARCHIVED         if isinstance(result, dict) and result.get("playwright_unavailable"):
# ARCHIVED             logger.info(
# ARCHIVED                 "_invoke_navigation_explore: Playwright unavailable, "
# ARCHIVED                 "interrupting for user decision (job %s)",
# ARCHIVED                 job_id,
# ARCHIVED             )
# ARCHIVED             options = ["Use probe_html (no interaction)", "Retry Playwright", "Cancel"]
# ARCHIVED             return Command(
# ARCHIVED                 update={
# ARCHIVED                     "navigation_findings": result.get("navigation_findings"),
# ARCHIVED                     "interrupt_reason": "playwright_unavailable",
# ARCHIVED                     "interrupt_message": (
# ARCHIVED                         "Playwright MCP is unavailable but the site is NOT Akamai-protected. "
# ARCHIVED                         "The explore fell back to HTTP but may have missed JS-rendered content.\n\n"
# ARCHIVED                         "Options:\n"
# ARCHIVED                         "- **Use probe_html**: Proceed with single-page fetch (no clicking/scrolling)\n"
# ARCHIVED                         "- **Retry Playwright**: Retry — check that the browser_service container is running\n"
# ARCHIVED                         "- **Cancel**: Abort this job"
# ARCHIVED                     ),
# ARCHIVED                     "interrupt_options": options,
# ARCHIVED                     "interrupt_decisions": options_to_decisions(options),
# ARCHIVED                 },
# ARCHIVED                 goto="human_approval",
# ARCHIVED             )
# ARCHIVED
# ARCHIVED         # Handoff to the LLM navigation_agent when the deterministic explorer
# ARCHIVED         # detected a search form (classic_search) but couldn't get many real item
# ARCHIVED         # links from it — e.g. a JS/validation-gated POST form (locumtenens
# ARCHIVED         # QuickSearch: required-specialty + decorative-vs-real submit button). The
# ARCHIVED         # agent drives the form with browser tools + the navigation-patterns skill.
# ARCHIVED         # Threshold is generous (< 30) because listing_page.product_links can be
# ARCHIVED         # inflated by category/nav noise; classic_search detection (a multi-select
# ARCHIVED         # form was found) is the real signal of a form-driven job board.
# ARCHIVED         if isinstance(result, dict):
# ARCHIVED             # navigate_explore has inconsistent return shapes — some paths return
# ARCHIVED             # {"navigation_findings": findings, ...}, others return the bare
# ARCHIVED             # findings dict. Handle both.
# ARCHIVED             _f = result.get("navigation_findings") or result
# ARCHIVED             _lp = _f.get("listing_page") or {}
# ARCHIVED             _pl = len(_lp.get("product_links") or [])
# ARCHIVED             # Anti-bot guard: don't hand off to navigation_agent for anti-bot sites —
# ARCHIVED             # its MCP browser isn't cloak-enabled, so Akamai would block it. Anti-bot
# ARCHIVED             # sites (e.g. calvklein) find few links at analysis time (truncated
# ARCHIVED             # /render) but the RUNTIME scraper (cloak) gets the products, so a low
# ARCHIVED             # analysis-time count is expected + not a failure there.
# ARCHIVED             _probe = state.get("probe_result") or {}
# ARCHIVED             _ab = _probe.get("anti_bot") if isinstance(_probe, dict) else None
# ARCHIVED             _conn = _probe.get("connectivity") if isinstance(_probe, dict) else None
# ARCHIVED             _meth = (
# ARCHIVED                 (_probe.get("method") if isinstance(_probe, dict) else "")
# ARCHIVED                 or (_conn.get("method_that_worked") if isinstance(_conn, dict) else "")
# ARCHIVED                 or ""
# ARCHIVED             )
# ARCHIVED             _anti_bot = bool(
# ARCHIVED                 state.get("anti_bot_detected")
# ARCHIVED                 or (isinstance(_ab, dict) and _ab.get("detected"))
# ARCHIVED                 or str(_meth).startswith(("uc_chrome", "cloak"))
# ARCHIVED             )
# ARCHIVED             # Decide whether the heavy LLM navigation_agent is needed. The
# ARCHIVED             # deterministic explorer is now reliable (LLM URL selector + embedded-
# ARCHIVED             # JSON detector), so SKIP the agent (~10-26 min) when explore already
# ARCHIVED             # found a real listing with data — UNLESS a classic POST search form
# ARCHIVED             # was detected (the agent drives those forms) or the site is anti-bot
# ARCHIVED             # (the agent's MCP browser isn't cloak-enabled → never hand off there).
# ARCHIVED             _handoff, _reason = _navigation_handoff_decision(_f, _anti_bot)
# ARCHIVED             if _handoff:
# ARCHIVED                 logger.info(
# ARCHIVED                     "_invoke_navigation_explore: handing off to navigation_agent "
# ARCHIVED                     "(reason=%s, anti_bot=%s, %d links) (job %s)",
# ARCHIVED                     _reason, _anti_bot, _pl, job_id,
# ARCHIVED                 )
# ARCHIVED                 return Command(
# ARCHIVED                     update={
# ARCHIVED                         "navigation_findings": _f,
# ARCHIVED                         "handoff_reason": _reason,
# ARCHIVED                     },
# ARCHIVED                     goto="navigation_agent",
# ARCHIVED                 )
# ARCHIVED             logger.info(
# ARCHIVED                 "_invoke_navigation_explore: explore solid — SKIPPING "
# ARCHIVED                 "navigation_agent → synthesize (anti_bot=%s, %d links) (job %s)",
# ARCHIVED                 _anti_bot, _pl, job_id,
# ARCHIVED             )
# ARCHIVED
# ARCHIVED         return result
# ARCHIVED     except Exception as exc:
# ARCHIVED         logger.exception("_invoke_navigation_explore failed (job %s): %s", job_id, exc)
# ARCHIVED         _notify_phase(job_id, "navigation_explore", "failed")
# ARCHIVED         return {}
# ARCHIVED
# ARCHIVED
# ARCHIVED def _merge_explore_findings_into_analysis(analysis: dict, root: str, slug: str) -> dict:
# ARCHIVED     """Fill gaps in the navigation_agent's analysis from the explorer's findings.
# ARCHIVED
# ARCHIVED     The agent re-discovers and can produce a sparse/wrong analysis (e.g. aya: it
# ARCHIVED     overwrote a correct embedded-JSON finding with an empty analysis). Critical
# ARCHIVED     fields the explorer reliably found — working URL, data_source, embedded_json,
# ARCHIVED     item links, category links, api_endpoint — are merged in ONLY when the agent
# ARCHIVED     left them missing/empty. Never overwrites a field the agent populated.
# ARCHIVED     """
# ARCHIVED     if not isinstance(analysis, dict):
# ARCHIVED         return analysis
# ARCHIVED     try:
# ARCHIVED         nf_path = os.path.join(root, "workspace", slug, "navigation_findings.json")
# ARCHIVED         if not os.path.isfile(nf_path):
# ARCHIVED             return analysis
# ARCHIVED         with open(nf_path, "r", encoding="utf-8") as f:
# ARCHIVED             findings = json.load(f)
# ARCHIVED     except Exception:
# ARCHIVED         return analysis
# ARCHIVED     lp = findings.get("listing_page") or {}
# ARCHIVED     hn = findings.get("homepage_nav") or {}
# ARCHIVED
# ARCHIVED     # Top-level data-model signals from the listing page
# ARCHIVED     for k in ("data_source", "embedded_json", "rendering_verified", "data_richness"):
# ARCHIVED         v = lp.get(k)
# ARCHIVED         if v not in (None, "", [], {}) and not analysis.get(k):
# ARCHIVED             analysis[k] = v
# ARCHIVED
# ARCHIVED     # search.working_url / listing_url_used
# ARCHIVED     search = analysis.get("search")
# ARCHIVED     if not isinstance(search, dict):
# ARCHIVED         search = {}
# ARCHIVED     wurl = (lp.get("url") or "").strip()
# ARCHIVED     if wurl and not (search.get("working_url") or search.get("listing_url_used")):
# ARCHIVED         search["working_url"] = wurl
# ARCHIVED         search["listing_url_used"] = wurl
# ARCHIVED         analysis["search"] = search
# ARCHIVED
# ARCHIVED     # item_links.url_examples / urls
# ARCHIVED     il = analysis.get("item_links")
# ARCHIVED     if not isinstance(il, dict):
# ARCHIVED         il = {}
# ARCHIVED     if not (il.get("urls") or il.get("url_examples")):
# ARCHIVED         hrefs = []
# ARCHIVED         for p in (lp.get("product_links") or []):
# ARCHIVED             h = p.get("href") if isinstance(p, dict) else p
# ARCHIVED             if isinstance(h, str) and h:
# ARCHIVED                 hrefs.append(h)
# ARCHIVED         if hrefs:
# ARCHIVED             il.setdefault("url_pattern", "")
# ARCHIVED             il["url_examples"] = hrefs[:10]
# ARCHIVED             il["urls"] = hrefs
# ARCHIVED             analysis["item_links"] = il
# ARCHIVED
# ARCHIVED     # categories.category_links
# ARCHIVED     cats = analysis.get("categories")
# ARCHIVED     if not (isinstance(cats, dict) and (cats.get("category_links") or [])):
# ARCHIVED         cat_links = [
# ARCHIVED             c.get("href") for c in (hn.get("category_links") or [])
# ARCHIVED             if isinstance(c, dict) and c.get("href")
# ARCHIVED         ]
# ARCHIVED         if cat_links:
# ARCHIVED             cats = cats if isinstance(cats, dict) else {}
# ARCHIVED             cats["category_links"] = cat_links[:20]
# ARCHIVED             analysis["categories"] = cats
# ARCHIVED
# ARCHIVED     # api_endpoint
# ARCHIVED     if not (isinstance(analysis.get("api_endpoint"), dict) and analysis["api_endpoint"].get("url")):
# ARCHIVED         try:
# ARCHIVED             from .nodes.navigate_synthesize import _best_api_endpoint
# ARCHIVED
# ARCHIVED             best = _best_api_endpoint(findings)
# ARCHIVED             if isinstance(best, dict) and best.get("url"):
# ARCHIVED                 analysis["api_endpoint"] = best
# ARCHIVED         except Exception:
# ARCHIVED             pass
# ARCHIVED
# ARCHIVED     return analysis
# ARCHIVED
# ARCHIVED
# ARCHIVED def _invoke_navigation_synthesize(
# ARCHIVED     state: ScrapeState, config: RunnableConfig
# ARCHIVED ) -> dict[str, Any] | Command:
# ARCHIVED     """Graph wrapper for the navigation synthesis node."""
# ARCHIVED     from .nodes.navigate_synthesize import navigate_synthesize as _synthesize
# ARCHIVED
# ARCHIVED     job_id = state.get("job_id", 0)
# ARCHIVED
# ARCHIVED     # If the LLM navigation_agent already wrote navigation_analysis.json (it runs
# ARCHIVED     # on the form-driven handoff path), skip re-synthesizing from raw findings —
# ARCHIVED     # the agent's structured output IS the analysis. Synthesize would otherwise
# ARCHIVED     # overwrite the agent's work with a re-reading of the (sparse) raw findings.
# ARCHIVED     try:
# ARCHIVED         slug = state.get("site_slug", "")
# ARCHIVED         na_path = os.path.join(_get_project_root(), "workspace", slug, "navigation_analysis.json")
# ARCHIVED         if state.get("handoff_reason") and os.path.isfile(na_path):
# ARCHIVED             root = _get_project_root()
# ARCHIVED             analysis = _read_json_artifact(root, slug, "navigation_analysis.json")
# ARCHIVED             if analysis:
# ARCHIVED                 # Merge guard: never let a sparse agent run discard the explorer's
# ARCHIVED                 # reliable findings — fill missing fields from navigation_findings.
# ARCHIVED                 analysis = _merge_explore_findings_into_analysis(analysis, root, slug)
# ARCHIVED                 try:
# ARCHIVED                     with open(na_path, "w", encoding="utf-8") as f:
# ARCHIVED                         json.dump(analysis, f, indent=2, ensure_ascii=False)
# ARCHIVED                 except Exception:
# ARCHIVED                     pass
# ARCHIVED                 logger.info(
# ARCHIVED                     "_invoke_navigation_synthesize: navigation_analysis.json from "
# ARCHIVED                     "navigation_agent (handoff) — merged with explore findings (job %s)",
# ARCHIVED                     job_id,
# ARCHIVED                 )
# ARCHIVED                 _notify_phase(job_id, "navigation_synthesize", "done")
# ARCHIVED                 return {"messages": [], "navigation_analysis": analysis}
# ARCHIVED     except Exception as exc:
# ARCHIVED         logger.warning("_invoke_navigation_synthesize: skip-check failed: %s", exc)
# ARCHIVED
# ARCHIVED     _notify_phase(job_id, "navigation_synthesize", "running")
# ARCHIVED     set_tool_context(dict(state), agent_name="navigation_synthesize")
# ARCHIVED     try:
# ARCHIVED         result = _synthesize(dict(state), config)
# ARCHIVED         _notify_phase(job_id, "navigation_synthesize", "done")
# ARCHIVED
# ARCHIVED         # SOURCE FIX: navigation_synthesize (LLM) sometimes drops the product
# ARCHIVED         # URLs discovered by navigation_explore. The product links are in
# ARCHIVED         # navigation_findings.json > listing_page.product_links — merge them into
# ARCHIVED         # navigation_analysis.json > item_links.urls if missing. This ensures
# ARCHIVED         # code_writer has the correct URLs to build the scraper around, instead
# ARCHIVED         # of generating broken discovery logic. [fix data flow at the source]
# ARCHIVED         try:
# ARCHIVED             slug = state.get("site_slug", "")
# ARCHIVED             root = _get_project_root()
# ARCHIVED             nf_path = os.path.join(root, "workspace", slug, "navigation_findings.json")
# ARCHIVED             na_path = os.path.join(root, "workspace", slug, "navigation_analysis.json")
# ARCHIVED             if os.path.isfile(nf_path) and os.path.isfile(na_path):
# ARCHIVED                 import json as _json
# ARCHIVED                 nf = _json.load(open(nf_path))
# ARCHIVED                 na = _json.load(open(na_path))
# ARCHIVED                 # product URLs are nested in listing_page.product_links (list of dicts with 'href')
# ARCHIVED                 lp = nf.get("listing_page") or {}
# ARCHIVED                 _raw_links = lp.get("product_links") or []
# ARCHIVED                 product_urls = []
# ARCHIVED                 for _rl in _raw_links:
# ARCHIVED                     if isinstance(_rl, str):
# ARCHIVED                         product_urls.append(_rl)
# ARCHIVED                     elif isinstance(_rl, dict) and _rl.get("href"):
# ARCHIVED                         product_urls.append(_rl["href"])
# ARCHIVED                 if product_urls:
# ARCHIVED                     il = na.get("item_links")
# ARCHIVED                     if not isinstance(il, dict):
# ARCHIVED                         il = {}
# ARCHIVED                     existing = il.get("urls") or []
# ARCHIVED                     # Filter to strings only (some items may be dicts)
# ARCHIVED                     existing_str = [u for u in existing if isinstance(u, str)]
# ARCHIVED                     product_str = [u for u in product_urls if isinstance(u, str)]
# ARCHIVED                     if len(existing_str) < len(product_str):
# ARCHIVED                         il["urls"] = list(dict.fromkeys(existing_str + product_str))
# ARCHIVED                         na["item_links"] = il
# ARCHIVED                         with open(na_path, "w") as f:
# ARCHIVED                             _json.dump(na, f, indent=2, ensure_ascii=False)
# ARCHIVED                         logger.info(
# ARCHIVED                             "navigation_synthesize: merged %d product URLs from "
# ARCHIVED                             "findings into analysis.item_links.urls (had %d)",
# ARCHIVED                             len(product_urls), len(existing),
# ARCHIVED                         )
# ARCHIVED                         # ALSO update the state return value (result) so downstream
# ARCHIVED                         # nodes (code_writer, etc.) see the URLs without needing to
# ARCHIVED                         # re-read the file. This is the root-cause fix for the
# ARCHIVED                         # state-loses-URLs bug that required the input_urls.json
# ARCHIVED                         # workaround in _invoke_code_writer.
# ARCHIVED                         if isinstance(result, dict):
# ARCHIVED                             result["navigation_analysis"] = na
# ARCHIVED         except Exception as exc_merge:
# ARCHIVED             logger.warning("navigation_synthesize: URL merge failed: %s", exc_merge)
# ARCHIVED
# ARCHIVED         return result
# ARCHIVED     except Exception as exc:
# ARCHIVED         logger.exception(
# ARCHIVED             "_invoke_navigation_synthesize failed (job %s): %s", job_id, exc
# ARCHIVED         )
# ARCHIVED         _notify_phase(job_id, "navigation_synthesize", "failed")
# ARCHIVED         return {}
# ARCHIVED     finally:
# ARCHIVED         clear_tool_context()
# ═══ END ARCHIVED ═══


def _invoke_nav_skill_review(
    state: ScrapeState, config: RunnableConfig
) -> dict[str, Any] | Command:
    """Graph wrapper for the navigation skill review node.

    Non-blocking: any failure is logged and an empty dict returned so the
    graph proceeds to scraper_analyzer without skill updates.
    """
    from .nodes.navigate_skill_review import navigate_skill_review as _review

    job_id = state.get("job_id", 0)
    # Skip on non-SUCCESS (see _invoke_skill_learner guard for rationale).
    if state.get("execution_status", "FAILED") != "SUCCESS":
        logger.info(
            "_invoke_nav_skill_review: skipping (execution_status=%s, job %s)",
            state.get("execution_status"), job_id,
        )
        _notify_phase(job_id, "nav_skill_review", "skipped")
        return {"messages": []}
    _notify_phase(job_id, "nav_skill_review", "running")
    set_tool_context(dict(state), agent_name="nav_skill_review")
    try:
        result = _review(dict(state), config)
        _notify_phase(job_id, "nav_skill_review", "done")
        return result
    except Exception as exc:
        logger.exception(
            "_invoke_nav_skill_review failed (job %s): %s — non-blocking, "
            "continuing pipeline",
            job_id,
            exc,
        )
        _notify_phase(job_id, "nav_skill_review", "failed")
        return {}
    finally:
        clear_tool_context()


def _apply_listing_seed_strategy(analysis: dict, state: ScrapeState) -> dict:
    """[wave-58 1c] Listing-shaped url_list seeds drive two-phase discovery.

    A bare ``api``/``internal_api`` pick on a listing-seed set hands the
    writer a single-phase API template whose notion of "the input" is the
    seed file — the exact shape that shipped job 613's 3 listing pages as 3
    products. Listing seeds need a WALK: upgrade the api rung to
    ``http_navigation`` (its template carries the phase-1 discovery
    machinery) and stamp ``listing_seed_discovery`` so downstream consumers
    can see why. ``http_requests`` keeps its own env-gated two-phase branch
    (requests_scraper runs SCRAPER_LISTING_URL discovery in-process), and
    item-shaped seed sets — the url_list contract — are never touched.
    """
    if not isinstance(analysis, dict):
        return analysis
    if str((state or {}).get("input_mode") or "").strip().lower() != "url_list":
        return analysis
    try:
        from src.discovery_quality import url_list_discovery_seed

        seeds = state.get("input_urls") or []
        if not url_list_discovery_seed(seeds, state.get("url", "") or ""):
            return analysis
    except Exception:
        return analysis
    strategy = str(analysis.get("strategy") or "").strip().lower()
    from .constants import API_STRATEGIES

    # [wave-59 C6] LOCAL widen: http_requests joins the walk list for
    # LISTING-SHAPED seeds. The shared API_STRATEGIES constant stays
    # untouched — template-family flag maps and the escalation ladder must
    # not see http_requests reclassified globally — but a bare http_requests
    # pick on listing seeds walks too: its single-phase fetch of a LISTING
    # page is the R2 shape (item discovery off a category page needs the
    # two-phase machinery http_navigation carries; wave-58's "requests
    # already walks" branch is env-gated and never fired in prod — the
    # fleet scan found ZERO http_requests+listing-shaped shipped scrapers,
    # so nothing regresses).
    _walk = strategy in API_STRATEGIES or strategy == "http_requests"
    if not _walk:
        return analysis
    out = dict(analysis)
    out["strategy"] = "http_navigation"
    out["listing_seed_discovery"] = True
    out["listing_seed_reason"] = (
        f"listing-shaped url_list seeds: {strategy} → http_navigation "
        "two-phase discovery (walk the listing pages the user provided)"
    )
    for _k in ("scraping_mechanism", "scraping_method", "recommended_strategy",
               "mechanism"):
        _v = str(out.get(_k) or "").strip().lower()
        if _v in API_STRATEGIES or _v == "http_requests":
            out[_k] = "http_navigation"
    logger.info(
        "_apply_listing_seed_strategy: listing-shaped url_list seeds — %s → "
        "http_navigation (phase-1 discovery) [job %s]",
        strategy or "api",
        (state or {}).get("job_id", 0),
    )
    return out


def _decide_strategy(state: ScrapeState) -> dict[str, Any]:
    """Deterministic strategy selection (replaces the LLM scraper_analyzer).

    Derives the scraping strategy from ``probe_result.connectivity.method_that_worked``
    (mirroring the old prompt's method -> strategy mapping), copies the proxy tier
    from the probe, and carries a ``critical_fix`` synthesized from the prior test
    crash on retry. ``_enforce_anti_bot_strategy`` remains the sole strategy
    authority (rewrites bad tokens to http_navigation for anti-bot sites).
    """
    job_id = state.get("job_id", 0)
    _notify_phase(job_id, "scraper_analyzer", "running")
    slug = state.get("site_slug", "")
    try:
        # ── Strategy cascade: record a failed prior strategy so it isn't re-picked.
        tried = list(state.get("strategies_tried") or [])
        _prior_strategy = (state.get("scraper_analysis") or {}).get("strategy", "")
        _prior_report = state.get("test_report") or {}
        _new_tried: list = []
        # A field-PASS can be downgraded by route_after_testing for insufficient
        # discovery coverage. Record the strategy in that case too, so it isn't
        # re-picked — otherwise the cascade loops on the same failed strategy.
        _cov_bad = False
        if isinstance(_prior_report, dict):
            try:
                from .nodes.route_after_testing import _discovery_coverage_failure
                _cov_bad = bool(_discovery_coverage_failure(_prior_report))
            except Exception as _e:
                logger.debug("_decide_strategy: coverage check skipped: %s", _e)
        # [wave-37 W37-NEW-E] A PASS over zero extracted items is a failed
        # cycle too (the false-PASS shape that produced 671/672's
        # playwright→playwright no-op rerun: the escalated current strategy
        # never entered history, so escalation landed right back on it).
        _prior_false_pass = False
        if isinstance(_prior_report, dict) and str(
            _prior_report.get("overall_assessment") or ""
        ).strip().upper() == "PASS":
            try:
                from .tools.browser_http import report_extracted_items

                _prior_false_pass = report_extracted_items(_prior_report) == 0
            except Exception as _e:
                logger.debug("_decide_strategy: items check skipped: %s", _e)
        if _prior_strategy and isinstance(_prior_report, dict) and (
            _prior_report.get("overall_assessment") not in (None, "PASS")
            or _cov_bad
            or _prior_false_pass
            or _prior_report.get("known_yield_gap")
        ):
            try:
                from .nodes.route_after_testing import classify_test_failure
                _action, _reason = classify_test_failure(_prior_report, _prior_strategy)
                if _action == "strategy" and not any(
                    (t.get("strategy") if isinstance(t, dict) else t) == _prior_strategy
                    for t in tried
                ):
                    _new_tried = [{"strategy": _prior_strategy, "reason": _reason}]
                    logger.info(
                        "_decide_strategy: strategy '%s' failed (%s) — recording (job %s)",
                        _prior_strategy, _reason, job_id,
                    )
            except Exception as _e:
                logger.warning("_decide_strategy: failure classify failed: %s", _e)

        analysis = _derive_strategy(state)
        # Anti-bot ⇒ http_navigation (cloak). Sole strategy authority.
        if _PATCHES_ENABLED:
            analysis = _enforce_anti_bot_strategy(analysis, slug, "scraper_analysis.json")
        # [wave-58 1c] Listing-shaped url_list seeds ⇒ the api rung must WALK
        # (two-phase discovery), before the escalation ladder sees the pick.
        try:
            analysis = _apply_listing_seed_strategy(analysis, state)
        except Exception as _exc:
            logger.warning("_decide_strategy: listing-seed arm skipped: %s", _exc)
        # Escalation: _derive_strategy is a pure function of the probe method, so
        # without this it re-picks the SAME failing strategy every retry (the old
        # LLM analyzer read strategies_tried; the deterministic one must too). If
        # the chosen strategy was already tried+failed, escalate to a more capable
        # one (http_requests -> http_navigation -> playwright; internal_api only
        # via the count gate, never via escalation). When the ladder is exhausted,
        # route to the exhausted path instead of re-picking (job-12 cycle 3).
        _all_tried = {
            (_t.get("strategy") if isinstance(_t, dict) else _t)
            for _t in (tried + _new_tried)
        }
        analysis, _exhausted_goto = _escalate_strategy(
            analysis, _all_tried, skip_approvals=bool(state.get("skip_approvals")),
            input_mode=str(state.get("input_mode") or ""),
        )
        # [T2.1/wave-13] Before routing out on an exhausted strategy ladder,
        # spend the SECOND axis: escalate the proxy tier and re-run the
        # derived strategy at it. Bounded (2 extra cycles max) and honest —
        # a different IP class is a new experiment, recorded as such.
        if _exhausted_goto:
            _tiered = _escalate_tier_axis(analysis)
            if _tiered is not None:
                analysis = _tiered
                _exhausted_goto = None
                _new_tried = _new_tried + [{
                    "strategy": analysis.get("strategy"),
                    "reason": "proxy-tier escalation after strategy-ladder exhaustion",
                    "tier": analysis.get("proxy_tier"),
                }]
                logger.warning(
                    "_decide_strategy: strategy ladder exhausted — escalating "
                    "proxy tier to %s and re-running %s (job %s)",
                    analysis.get("proxy_tier"), analysis.get("strategy"), job_id,
                )
        # [wave-67 S1] Pre-window transport re-verification — RE-ENTRIES only
        # (the first pick keeps the wave-28 revolve contract verbatim). A
        # measured block advances the ladder at probe cost; anything
        # inconclusive (transport error, 404, other 5xx) keeps today's pick.
        if (
            job_id
            and _prior_strategy
            and not _exhausted_goto
        ):
            _rv_conn = analysis.get("connectivity")
            _rv_method = (
                (_rv_conn.get("method_that_worked") if isinstance(_rv_conn, dict) else "")
                or ""
            )
            if not _rv_method:
                _rv_sa = state.get("site_analysis") or {}
                _rv_sa_conn = (
                    _rv_sa.get("connectivity") if isinstance(_rv_sa, dict) else {}
                ) or {}
                _rv_method = (
                    _rv_sa_conn.get("method_that_worked")
                    if isinstance(_rv_sa_conn, dict)
                    else ""
                ) or ""
            analysis, _new_tried, _exhausted_goto = _reverify_transport(
                analysis,
                url=str(state.get("product_url") or state.get("url") or ""),
                method_that_worked=_rv_method,
                all_tried=_all_tried,
                new_tried=_new_tried,
                job_id=job_id,
                skip_approvals=bool(state.get("skip_approvals")),
                input_mode=str(state.get("input_mode") or ""),
            )
        # [wave-67 S2] 0-URL discovery auto-pivot: the first zero-URL
        # discovery verdict re-ranks DISCOVERY itself — the next window's
        # phase 1 must attempt the deterministic sitemap rung FIRST
        # (src/sitemap_discovery; 1309: 6 windows / 7 cycles re-derived
        # render discovery while the site's sitemap held 9677 locs → 43
        # PDPs). One-shot: a prior sitemap lane that STILL returned 0 URLs
        # keeps today's behavior — the lane never loops.
        if isinstance(_prior_report, dict):
            _s2cov = _prior_report.get("discovery_coverage")
            if isinstance(_s2cov, dict):
                _s2found = _s2cov.get("found")
                if _s2found is None:
                    _s2found = _s2cov.get("discovered_urls")
                _s2_lane_done = (
                    str(
                        (state.get("scraper_analysis") or {}).get("discovery_lane")
                        or ""
                    ).strip().lower()
                    == "sitemap"
                )
                if (
                    _safe_found_count(_s2found) == 0
                    and str(_s2cov.get("stop_reason") or "") in _ZERO_URL_STOP_REASONS
                    and not _s2_lane_done
                    and str(analysis.get("discovery_lane") or "") != "sitemap"
                ):
                    analysis["discovery_lane"] = "sitemap"
                    analysis["strategy_justification"] = (
                        f"{str(analysis.get('strategy_justification') or '').strip()} "
                        f"| discovery pivot: 0 URLs from render/HTTP discovery "
                        f"(stop_reason={_s2cov.get('stop_reason')}) — phase 1 "
                        "must attempt the sitemap rung first "
                        "(src/sitemap_discovery)"
                    ).strip()
                    _log_event_row(
                        job_id,
                        "scraper_analyzer",
                        "[DISCOVERY-PIVOT] 0-URL discovery verdict "
                        f"(stop_reason={_s2cov.get('stop_reason')}) — stamping "
                        "the sitemap-first discovery lane onto the next window",
                    )
        if _exhausted_goto:
            logger.error(
                "_decide_strategy: all strategies tried+failed — routing to %s "
                "instead of re-picking the same one (job %s)",
                _exhausted_goto, job_id,
            )
        # Persist so downstream nodes/code_writer read the artifact from disk.
        try:
            root = _get_project_root()
            with open(os.path.join(root, "workspace", slug, "scraper_analysis.json"),
                      "w", encoding="utf-8") as f:
                json.dump(analysis, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            logger.warning("_decide_strategy: could not write scraper_analysis.json: %s", exc)

        update: dict[str, Any] = {"messages": [], "scraper_analysis": analysis}
        # [wave-24 W24-7] Cascade resolution honesty: route_after_testing's
        # strategy arm logs the neutral "strategy-ladder" decision BEFORE the
        # pick exists. Log the RESOLUTION here — "strategy-switch" only when
        # the strategy actually changed; "code-fix (strategy rerun)" when the
        # anti-bot authority or an exhausted ladder re-picked the same one
        # (394's playwright "switch" that wasn't). strategy_rerun rides to
        # the writer message builder, which swaps the template-rewrite hint
        # for edit-over-write framing on rerun cycles.
        _w24_rerun = bool(_prior_strategy) and (
            str(analysis.get("strategy") or "") == str(_prior_strategy)
        )
        update["strategy_rerun"] = _w24_rerun
        if _prior_strategy:
            _log_event_row(
                job_id,
                "scraper_analyzer",
                "[CASCADE] action={action} strategy={old}→{new} reason={why}".format(
                    action=(
                        "code-fix (strategy rerun)" if _w24_rerun else "strategy-switch"
                    ),
                    old=_prior_strategy,
                    new=analysis.get("strategy") or "",
                    why=(
                        "scraper_analyzer re-picked the same strategy"
                        if _w24_rerun
                        else "scraper_analyzer picked a different strategy"
                    ),
                ),
            )
        if _new_tried:
            update["strategies_tried"] = _new_tried  # append (Annotated[list, operator.add])
        # [wave-59 C7] Death-arrival rotation: a writer-retry arrival (the
        # writer stamped code_writer_error_count) whose deterministic pick
        # DELTAS from the dead strategy must not inherit the dead draft —
        # repairing a draft for an abandoned strategy is wasted windows, and
        # the edit-over-write / draft-finisher / read_file lanes all pull the
        # writer back into "finishing" it (wave-57 r3's exact lesson). Rotate
        # the dead draft aside and clear the EOW arm so the fresh template
        # rides the system prompt. Same-strategy picks keep the draft — the
        # strike-2 finisher arms own that path (wave-59 C4).
        if (
            _prior_strategy
            and not _w24_rerun
            and int(state.get("code_writer_error_count") or 0) > 0
        ):
            _rot = _archive_dead_strategy_draft(state, str(_prior_strategy))
            update["last_writer_template"] = ""
            _log_event_row(
                job_id,
                "scraper_analyzer",
                "[DEATH-ROTATION] strategy={old}→{new} after a writer death — "
                "rotated the dead draft aside ({archived}) and cleared the "
                "edit-over-write arm".format(
                    old=_prior_strategy,
                    new=analysis.get("strategy") or "",
                    archived=os.path.basename(_rot) if _rot else "no draft on disk",
                ),
            )
        _notify_phase(job_id, "scraper_analyzer", "done")
        if _exhausted_goto:
            # Command routing (bypasses conditional edges — the node decides):
            # mirror route_after_testing's exhausted arms — skip_approvals
            # intake jobs go to cleanup (honest failure, artifacts preserved);
            # jobs with approvals get the human "final retry feedback" gate.
            return Command(goto=_exhausted_goto, update=update)
        # [job-82 D6] Command routing, like the happy path above the exhausted
        # arm — a registered static scraper_analyzer → code_writer edge
        # shadowed the exhausted arm's goto with a ghost code_writer re-entry,
        # silently bypassing the never-retry-a-dead-strategy honesty rule
        # (job-12).
        return Command(goto="code_writer", update=update)
    except Exception:
        _notify_phase(job_id, "scraper_analyzer", "failed")
        raise


_STRATEGY_ESCALATION = ["http_requests", "http_navigation", "playwright", "internal_api"]

# [T2.1/wave-13] Second escalation axis: PROXY TIER. When the strategy ladder
# is exhausted, everything tried so far failed AT ONE NETWORK IDENTITY — a
# datacenter/residential IP is a genuinely different experiment, not the
# doomed re-run the exhaustion rule exists to stop. Tiers escalate sideways
# (none → datacenter → residential) BEFORE routing out; the derived strategy
# is re-run at the higher tier (code_writer reads scraper_analysis.proxy_tier
# and bakes it into the draft).
_PROXY_TIER_LADDER = ("none", "datacenter", "residential")


def _tier_configured(tier: str) -> bool:
    """Is a real proxy configured for this tier? An unconfigured tier would
    silently run unproxied — manufacturing the same experiment twice."""
    if tier == "none":
        return True
    try:
        from src.proxy import build_proxy_url

        return bool(build_proxy_url(tier))
    except Exception:
        return False


def _escalate_tier_axis(analysis: dict[str, Any]) -> dict[str, Any] | None:
    """One rung up the proxy-tier axis.

    Returns the UPDATED analysis (strategy unchanged, tier raised), or None
    when the tier ladder is also exhausted / the next tier has no configured
    proxy. Durability across cycles is handled by _derive_strategy, which
    honors a stronger prior tier.
    """
    current = str(analysis.get("proxy_tier") or "none") or "none"
    idx = _PROXY_TIER_LADDER.index(current) if current in _PROXY_TIER_LADDER else 0
    for nxt in _PROXY_TIER_LADDER[idx + 1:]:
        if not _tier_configured(nxt):
            continue
        analysis["proxy_tier"] = nxt
        analysis["no_proxy_flag"] = False
        analysis["strategy_justification"] = (
            f"Deterministic tier escalation: strategy ladder exhausted — "
            f"re-running {analysis.get('strategy')} at proxy tier {nxt} "
            f"(was {current})"
        )
        return analysis
    return None


# [wave-67 S1] Pre-window transport re-verification (cascade re-entries only).
# 1314/1285: the deterministic ladder committed FULL writer windows (23-27min
# each) + tester cycles to rungs whose transport a ~seconds probe could
# disprove. Before committing any writer window BEYOND THE FIRST, the picked
# rung's exact transport is re-measured live; a measured block advances the
# ladder through the same escalation machinery the cascade uses. First picks
# stay untouched (wave-28 revolve contract). The probe is advisory on
# anything inconclusive — the writer window remains the real verdict.
_TRANSPORT_REVERIFY_MAX_PROBES = 3

# Status codes that mean "this identity was refused" — the measured blocks a
# re-verification may act on. 404/410 (bad URL) and other 5xx (server noise)
# are deliberately excluded: advancing a rung cannot fix a missing page.
_BLOCK_STATUS_CODES = {401, 403, 407, 429, 503}

# A re-verification only arms on evidence that NAMES a real probe rung —
# the pick must rest on a measured transport for a re-measurement to mean
# anything. Synthetic/hermetic values ("browser", "") never arm it.
_REVERIFY_RUNG_PREFIXES = (
    "direct_http",
    "fingerprint_",
    "playwright_",
    "cloak_",
    "uc_chrome_",
    "uc_",
)

# [wave-67 S2] The zero-URL discovery family — a verdict in this set carried
# 0 discovered URLs, so the next window's discovery (not just the transport)
# is the thing that must change. Deliberately NOT the transport walls
# (navigate_throttled/all_tiers_blocked — own arms) and NOT code-bug labels.
_ZERO_URL_STOP_REASONS = {"empty_render", "empty_first_page", "dedup_flat"}


def _draft_is_substantial(draft_path: str) -> bool:
    """[wave-93.2 D2] A real writer-authored draft, by the scaffold module's
    own substance threshold (``SALVAGE_SEED_MIN_LINES``)."""
    from .scaffold import SALVAGE_SEED_MIN_LINES

    try:
        with open(draft_path, encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh) >= SALVAGE_SEED_MIN_LINES
    except OSError:
        return False


def _writer_edit_base(state: dict, slug: str, template_file: str) -> tuple[str, bool]:
    """The writer's embed base, decided once and testable in isolation.

    Returns ``(code, flipped_continuation)``. ``code`` is the EXISTING draft
    when the draft on disk is the work we want to continue — the node then
    embeds it in place of the pristine template (T2.5 edit-over-write) — or
    ``""`` when the writer should embed the template itself (fresh write).

    Arms, in order:
    - same-template parseable draft (classic T2.5 EOW — fix cycles);
    - [wave-81] lane-3 patch base (restored production scraper);
    - [wave-93.2 D2] flipped continuation — the analyzer's between-cycles
      template re-pick (strategy rung/tier/site-history flip) changed the
      pick while a parseable, substantial edited draft from THIS job is on
      disk. The scaffold is (now) refused for that draft; the edited draft
      must therefore be the fix input, byte-stable — reverting it to the raw
      scaffold is the prod yeti defect (writer received placeholders
      unsubstituted; previous cycle's edits lost).
    """
    from .draft_safety import draft_parses

    if not template_file:
        return "", False
    draft_path = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
    parses = draft_parses(draft_path)
    same_template = (
        str(state.get("last_writer_template") or "") == template_file and parses
    )
    lane3 = state.get("triage_lane") == "3_patch" and parses
    flipped_continuation = parses and not same_template and _draft_is_substantial(draft_path)
    if not (same_template or lane3 or flipped_continuation):
        return "", False
    try:
        with open(draft_path, encoding="utf-8", errors="replace") as ef:
            code = ef.read()
    except OSError:
        return "", False
    if flipped_continuation:
        logger.info(
            "[EOW] flipped continuation — template pick changed but a "
            "parseable, substantial draft from this job is on disk; the "
            "EDITED draft is the fix input (scaffold refused, byte-stable)"
        )
    return code, flipped_continuation


def _should_scaffold(state: dict, template_file: str, draft_path: str) -> bool:
    """[wave-67 W3] The write-mode scaffold decision, composed.

    Scaffold only when a template is selected AND the existing draft is not
    already the work we want to keep:
    - EOW base — same-template draft that PARSES (fix cycles continue it);
    - [wave-81] lane-3 edit base — a parseable draft restored from the
      production scraper (``last_writer_template`` is empty on a rerun's
      first window, so the same-template arm cannot fire; the triage lane
      stamp is what protects the base instead);
    - [wave-67 review m1] salvage seed — same-template draft that is
      UNPARSEABLE but substantial (wave-59 strike-2 repair finisher seeds
      from it; the scaffold must not eat the proven mechanism);
    - [wave-93.2 D2] fix-cycle persistence — a PARSEABLE, substantial draft
      is the next cycle's input no matter which template the analyzer
      re-picked between cycles (the yeti site-history flip class). The
      scaffold must never revert it to placeholders-unsubstituted raw
      template.

    Safety valve: an UNPARSEABLE lane-3 draft still scaffolds — a corrupt
    FM restore must never feed the writer garbage as its base (and an
    unparseable draft generally still scaffolds: garbage is not a base).
    """
    from .draft_safety import draft_parses
    from .scaffold import is_salvage_seed

    if not template_file:
        return False
    _draft_parses = draft_parses(draft_path)
    if str(state.get("last_writer_template") or "") == template_file and _draft_parses:
        return False  # EOW base — parseable continuation
    if state.get("triage_lane") == "3_patch" and _draft_parses:
        return False  # lane-3 edit base — the production scraper being patched
    if is_salvage_seed(state, template_file, draft_path):
        return False  # strike-2 salvage seed — leave it for the finisher
    if _draft_parses and _draft_is_substantial(draft_path):
        return False  # [wave-93.2 D2] fix-cycle draft — byte-stable input
    return True


def _safe_found_count(value: object) -> int:
    """[wave-67 review M1] Lenient ``found`` coercion — some producers emit
    ``discovered_urls`` as a LIST (route_after_testing.py:1612 defends the
    same field). A malformed count must degrade to the pivot's 0-arm, never
    crash ``_decide_strategy`` at the fix-cycle boundary."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        if isinstance(value, (list, tuple, set, dict)):
            return len(value)
        return 0


def _is_block_signature(data: Any) -> bool:
    """Conservative verdict: ONLY a measured block may advance a rung.

    Transport errors (the probe itself failed), successes, 404/410 and
    non-block 5xx all keep today's pick.
    """
    if not isinstance(data, dict) or data.get("success"):
        return False
    if data.get("transport_error"):
        return False
    if data.get("needs_akamai_bypass") or data.get("blocked"):
        return True
    try:
        return int(data.get("status_code") or 0) in _BLOCK_STATUS_CODES
    except Exception:
        return False


def _reverify_probe_rung(analysis: dict[str, Any], method_that_worked: str) -> str:
    """The ``/probe-single`` rung whose success the picked strategy presupposes.

    Empty string = no single rung represents this transport (internal_api's
    evidence is count-gated DATA evidence, not a transport measurement) —
    no re-verification is possible and today's behavior stands.
    """
    strategy = str(analysis.get("strategy") or "")
    tier = str(analysis.get("proxy_tier") or "none") or "none"
    meth = str(method_that_worked or "").strip()
    if not meth or not (
        meth.startswith(_REVERIFY_RUNG_PREFIXES) or meth == "browser_none"
    ):
        # No measured rung evidence — nothing to re-verify; today's
        # behavior stands.
        return ""
    if strategy == "http_requests":
        if meth.startswith(FINGERPRINT_METHOD_PREFIXES):
            # The fingerprint rung IS the pick's load-bearing evidence —
            # re-measure IT (plain direct_http would false-block a pick
            # whose whole point is the TLS-impersonation re-issue).
            return meth
        return "direct_http" if tier == "none" else f"direct_http_{tier}"
    if strategy == "http_navigation":
        # [wave-91] A uc rung re-measures ITSELF: uc_residential IS the
        # transport this pick presupposes (a cloak re-measure would re-run a
        # rung the ladder already failed before uc ever launched). The
        # uc_chrome_ exclusion preserves the legacy alias arm below — those
        # names are cloak aliases server-side.
        if meth.startswith("uc_") and not meth.startswith("uc_chrome_"):
            return meth
        if meth.startswith(STEALTH_METHOD_PREFIXES):
            # /navigate applies the cloak fingerprint server-side — the
            # cloak rung is the transport this pick presupposes.
            return f"cloak_{tier}"
        return f"playwright_{tier}"
    if strategy == "playwright":
        return f"playwright_{tier}"
    return ""


def _reverify_transport(
    analysis: dict[str, Any],
    *,
    url: str,
    method_that_worked: str,
    all_tried: set,
    new_tried: list,
    job_id: int,
    skip_approvals: bool,
    input_mode: str = "",
) -> tuple[dict[str, Any], list, str | None]:
    """Probe the picked rung; on a block signature, record + advance exactly
    as the tester-driven cascade would have, then re-verify the next pick.
    Advances through the SAME honesty rules as the tester cascade — including
    the wave-67 S3 url_list skip of ``http_navigation``.

    [wave-93.1 W93.1-4a] Same-cycle blocked-rung guard: the pick that STANDS
    when the probe budget is spent (goto=None → a committed writer window)
    never maps to a rung whose LATEST this-cycle verdict is a measured BLOCK
    — the guard advances the ladder (then the tier axis) at probe cost zero,
    exhausting honestly when nothing unblocked remains. A later CLEAN
    re-measure of the same rung clears the block (fresh evidence overrides;
    the wave-67 "re-verify the advanced pick" rescue is intact). The measured
    blocks travel on the analysis as ``reverify_blocked_rungs`` (RCA 2481
    seq 431-434 / 2482 seq 463-464 / 2647 seq 657-658).

    Bounded by ``_TRANSPORT_REVERIFY_MAX_PROBES``; when the budget is spent
    with rungs still standing, the LAST pick stands unverified — the probe
    never routes a job out on its own. Returns
    ``(analysis, new_tried, exhausted_goto)`` where ``exhausted_goto`` is
    the ladder/tier exhaustion handoff for the node's existing routing.
    """
    from .tools.probe_tools import probe_single_rung

    # [wave-93.1 W93.1-4a] The rungs whose LATEST this-cycle verdict is a
    # measured BLOCK (this call — the reverify runs once per _decide_strategy;
    # a later clean re-measure of the same rung removes it — fresh evidence
    # overrides, the wave-67 re-verify-the-advanced-pick contract stands).
    # Same-cycle scope is the guard: cross-cycle, the block-advances below
    # already record every blocked lane in strategies_tried, so a later
    # cycle's ladder skips them without extra state (routing functions cannot
    # mutate state anyway).
    blocked_rungs: list[str] = []

    def _restamp() -> None:
        # RCA stamp: travels on the committed analysis (scraper_analysis.json
        # / state) — the 2481/2482/2647 logs showed only the terminal CASCADE
        # row, with no record of WHICH rungs this cycle had measured. A
        # cleared set removes the key entirely (a fresh clean verdict leaves
        # no phantom block behind the committed pick).
        if blocked_rungs:
            analysis["reverify_blocked_rungs"] = sorted(set(blocked_rungs))
        else:
            analysis.pop("reverify_blocked_rungs", None)

    for _ in range(max(1, int(_TRANSPORT_REVERIFY_MAX_PROBES))):
        rung = _reverify_probe_rung(analysis, method_that_worked)
        pick = str(analysis.get("strategy") or "")
        if not rung or not url:
            return analysis, new_tried, None
        data = probe_single_rung(url, rung, job_id=job_id)
        if not _is_block_signature(data):
            if data.get("success"):
                # a CLEAN re-measure of a rung this cycle earlier blocked is
                # fresh evidence — the block no longer stands (the wave-67
                # "re-verify the advanced pick" rescue stays intact).
                if rung in blocked_rungs:
                    blocked_rungs.remove(rung)
                    _restamp()
                _log_event_row(
                    job_id,
                    "scraper_analyzer",
                    f"[TRANSPORT-REVERIFY] rung {rung} clean — committing the "
                    f"{pick} pick to its writer window",
                )
            else:
                logger.info(
                    "_reverify_transport: probe of %s inconclusive (http=%s, not "
                    "a block signature) — keeping the %s pick (job %s)",
                    rung, data.get("status_code"), pick, job_id,
                )
            return analysis, new_tried, None
        try:
            status = int(data.get("status_code") or 0)
        except (TypeError, ValueError):
            status = 0  # block-signature without a usable code — log it as 0
        blocked_rungs.append(rung)
        _restamp()
        _log_event_row(
            job_id,
            "scraper_analyzer",
            f"[TRANSPORT-REVERIFY] rung {rung} BLOCKED (http={status}"
            + (", akamai" if data.get("needs_akamai_bypass") else "")
            + f") — advancing the ladder at probe cost instead of committing "
            f"a {pick} writer window",
        )
        new_tried.append({
            "strategy": pick,
            "reason": (
                f"transport re-verification blocked (probe rung {rung} → "
                f"http {status})"
            ),
            "tier": analysis.get("proxy_tier"),
        })
        _all = set(all_tried) | {pick}
        analysis, exhausted = _escalate_strategy(
            analysis, _all, skip_approvals=skip_approvals, input_mode=input_mode
        )
        if exhausted:
            tiered = _escalate_tier_axis(analysis)
            if tiered is not None:
                analysis = tiered
                new_tried.append({
                    "strategy": analysis.get("strategy"),
                    "reason": (
                        "transport re-verification: proxy-tier escalation "
                        f"to {analysis.get('proxy_tier')} after ladder "
                        "exhaustion"
                    ),
                    "tier": analysis.get("proxy_tier"),
                })
                continue
            return analysis, new_tried, exhausted
    # [wave-93.1 W93.1-4a] Budget-spent COMMIT guard: the probe budget is
    # spent, but the pick that is about to stand (goto=None → a committed
    # writer window) must not be a lane whose mapped rung THIS cycle measured
    # BLOCKED (the seq 463→464 shape: playwright_residential BLOCKED, then
    # "strategy-switch http_navigation→playwright"). Advance the ladder once
    # more at probe cost zero — strategy axis, then the tier axis — until the
    # standing pick's rung is unmeasured, or the ladder exhausts honestly
    # (routes to cleanup/human_approval instead of a doomed writer window).
    _guard_hops = 0
    while _guard_hops < 8:  # bounded: strategy ladder × tier ladder
        _guard_hops += 1
        standing = _reverify_probe_rung(analysis, method_that_worked)
        if not standing or standing not in blocked_rungs:
            break
        _pick = str(analysis.get("strategy") or "")
        analysis, exhausted = _escalate_strategy(
            analysis,
            set(all_tried) | {_pick},
            skip_approvals=skip_approvals,
            input_mode=input_mode,
        )
        new_tried.append({
            "strategy": analysis.get("strategy"),
            "reason": (
                f"transport re-verification: skipped a lane whose rung "
                f"({standing}) was measured BLOCKED this cycle"
            ),
            "tier": analysis.get("proxy_tier"),
        })
        if exhausted:
            tiered = _escalate_tier_axis(analysis)
            if tiered is not None:
                analysis = tiered
                new_tried.append({
                    "strategy": analysis.get("strategy"),
                    "reason": (
                        "transport re-verification: proxy-tier escalation "
                        f"to {analysis.get('proxy_tier')} after ladder "
                        "exhaustion"
                    ),
                    "tier": analysis.get("proxy_tier"),
                })
                continue
            return analysis, new_tried, exhausted
    logger.warning(
        "_reverify_transport: probe budget spent — the %s pick stands "
        "unverified (job %s)", analysis.get("strategy"), job_id,
    )
    return analysis, new_tried, None


def _escalate_strategy(
    analysis: dict[str, Any],
    all_tried: set,
    *,
    skip_approvals: bool = False,
    input_mode: str = "",
) -> tuple[dict[str, Any], str | None]:
    """Escalate a tried+failed strategy, honestly.

    Returns ``(analysis, goto)``. ``goto`` is None on the normal path, or the
    node to route to when NO untried strategy remains: "cleanup" under
    skip_approvals (intake jobs — human_approval would auto-approve and loop),
    else "human_approval".

    Honesty rules on top of the old ladder:
    - Never escalate INTO ``internal_api``. Evidence-backed internal_api is
      CHOSEN directly by _derive_strategy's count gate; the old code let a
      failed playwright escalate into it with no evidence check
      (_ESCALATION[3:] hole) — manufacturing the doomed strategy the gate
      just declined.
    - [wave-67 S3] Never escalate INTO ``http_navigation`` for
      ``input_mode="url_list"``. User-supplied item URLs leave nothing to
      discover — the rung can only replay the same PDP fetches (1285
      discogs: a full 32.3min writer window spent on remaps=0 before the
      ladder reached the playwright rung that passed on its first draft).
    - Never re-pick the tried+failed strategy when the ladder is exhausted.
      The old code fell through and returned the SAME strategy (job-12
      cycle 3: 10 min / 49 tool calls / zero writes). Downward rungs are
      also not manufactured: re-running internal_api as http_requests
      against a CSR page is the exact "doomed strategy" failure.
    """
    chosen = analysis.get("strategy")
    if chosen not in all_tried:
        return analysis, None
    _skip_nav = input_mode.strip().lower() == "url_list"
    idx = _STRATEGY_ESCALATION.index(chosen) if chosen in _STRATEGY_ESCALATION else -1
    for nxt in _STRATEGY_ESCALATION[idx + 1:]:
        if nxt == "internal_api":
            continue
        if _skip_nav and nxt == "http_navigation":
            continue
        if nxt not in all_tried:
            for k in ("strategy", "scraping_mechanism", "scraping_method", "recommended_strategy"):
                analysis[k] = nxt
            analysis["strategy_justification"] = (
                f"Deterministic escalation: {chosen} tried+failed -> {nxt}"
            )
            return analysis, None
    analysis["strategy_justification"] = (
        f"Deterministic: strategy ladder exhausted — all strategies tried+failed "
        f"(tried: {sorted(all_tried)}), no untried strategy remains; "
        f"routing out instead of re-picking {chosen}"
    )
    return analysis, ("cleanup" if skip_approvals else "human_approval")


# [job-65 phase 3a] How many times a zero-item execution may recycle through
# the strategy ladder. 1: the first zero-item execution gets a strategy switch;
# a second one finalizes honestly instead of looping.
_EXECUTION_RECYCLE_MAX = 1


def _url_list_zero_row_should_recycle(
    input_mode: str, status: str, items: int, *, error_message: str = ""
) -> bool:
    """[wave-56 F4] Is this a url_list zero-row run the ladder should see?

    books 579: a url_list execution extracted 0 of 11 seeds and went STRAIGHT
    to cleanup — the mode gate here refused the recycle because url_list has
    "no discovery phase to recycle". But the zero rows were an extraction /
    transport shape (the tester had PASSed the draft), exactly the class the
    job-65 ladder exists for. A SUCCESS zero always qualifies; a FAILED zero
    only when the F4 scope-gate diagnostic fired (its "zero-yield" marker) —
    a traceback FAILED run is a code problem and stays cleanup's subject.
    """
    if str(input_mode or "").strip().lower() != "url_list":
        return False
    if int(items or 0) != 0:
        return False
    if str(status or "").strip().upper() == "SUCCESS":
        return True
    return "zero-yield" in str(error_message or "")


def _park_browser_unavailable(state: ScrapeState) -> Command:
    """[wave-16 B3] Dependency park — browser_service itself cannot serve.

    Terminal like the captcha/akamai park (check_accessibility), but
    NON-terminal on the job row: the status written is browser_unavailable
    (resumable), the beat resumer (tasks.resume_browser_unavailable_jobs)
    re-dispatches the row once /health recovers, and check_tracker's skip
    flags make that re-run resume from the right phase. _finalize_job skips
    browser_unavailable rows so its COMPLETED/FAILED ladder cannot overwrite
    the park.
    """
    job_id = state.get("job_id", 0)
    detail = str(
        state.get("browser_unavailable_detail")
        or state.get("error_message")
        or ""
    )
    if not detail:
        # route_after_testing's park arm arrives via a routing function, which
        # cannot mutate state — recover the reason from the test report.
        _cov = state.get("test_report")
        _cov = _cov.get("discovery_coverage") if isinstance(_cov, dict) else {}
        if isinstance(_cov, dict) and _cov.get("stop_reason") == "navigate_unavailable":
            detail = "discovery ended navigate_unavailable (browser_service /navigate down)"
    detail = detail or "browser_service unavailable"
    from .tools.browser_http import park_job_for_browser_service

    park_job_for_browser_service(
        job_id,
        f"browser_service unavailable — job parked, auto-resumes when it "
        f"recovers. Detail: {detail}",
    )
    _notify_phase(job_id, "parked_browser_service", "done")
    logger.warning(
        "park_browser_unavailable: job %s parked (browser_service down): %s",
        job_id, detail[:200],
    )
    return Command(
        update={"error_message": f"browser_service unavailable: {detail}"[:2000]},
        goto=END,
    )


# [wave-53 candidate 10] Provider-class death notes: the LLM gateway is the
# thing that died (connection resets, 429 rate/usage limits, provider-side
# timeouts, 5xx), not the site and not the strategy. Provider outages are
# time-slices (~10-30 min on 2026-10-02's measurements), so the honest move is
# to PARK and re-drive later instead of finalizing FAILED on a fully-paid
# probe+traverse+derivation. Deliberately narrow: "wall-clock" deaths have
# their own escalation ladder (W30/T12) and never park, and an unclassifiable
# note keeps the existing cleanup failure.
_PROVIDER_DEAD_SIGNATURES = (
    "connection error",
    "429",
    "rate limit",
    "usage limit",
    "internal server error",
    "server error",
    "timed out",
    "apitimeout",
    "overloaded",
    # [2026-11-05 F3] Mid-stream transport deaths (chemistwarehouse L92: the
    # writer died twice on "peer closed connection without sending complete
    # message body (incomplete chunked read)") arrive as BARE httpx exception
    # text — llm.py's retry loop re-raises the last exception, so str(exc) is
    # all the note ever carries. They are provider time-slices exactly like
    # the connection errors above; finalizing FAILED threw away a fully-paid
    # probe+traverse+derivation.
    "peer closed connection",
    "incomplete chunked read",
)

# [2026-11-05 F3] The CLASS-name arm: `_error_class` carries
# `type(exc).__name__` (written at the invocation wrappers) and survives even
# when the note string is a bare re-raised transport error. Literal tuple =
# webapp/agents/llm.py `_TRANSIENT_ERRORS` (the httpx leaf classes arrive via
# TransportError ancestry). Deliberately NARROW — see the exclusion set below.
_PROVIDER_DEAD_CLASSES = (
    "RemoteProtocolError",
    "ReadError",
    "ConnectError",
    "WriteError",
    "TransportError",
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
)

# Deaths with their OWN escalation ladders must never open the park arm, even
# when a note string collides: wall-clock feeds W30/T12, BudgetRefused feeds
# the F2 economics ladder, ExecutionLeaseLostError feeds the lease watchdog.
_PROVIDER_NEVER_PARK_CLASSES = (
    "WallClockTimeout",
    "BudgetRefused",
    "ExecutionLeaseLostError",
)


def _is_provider_dead_note(note: str) -> bool:
    """True when a writer-death note names the LLM gateway as the killer."""
    text = (note or "").lower()
    if not text or "wall-clock" in text:
        return False
    return any(sig in text for sig in _PROVIDER_DEAD_SIGNATURES)


def _park_provider_dead(state: ScrapeState) -> Command:
    """[wave-53 candidate 10] Provider park — the writer died twice on a
    provider-class error with no draft.

    Twin of _park_browser_unavailable: NON-terminal on the job row
    (STATUS_PROVIDER_DEAD, last_parked_at stamps the episode), the beat
    resumer (tasks.resume_provider_dead_jobs) re-dispatches after
    PROVIDER_REDRIVE_DELAY_S, and check_tracker's skip flags make that re-run
    resume from the preserved probe/traverse/strategy artifacts. At the
    re-drive cap (redispatch_count >= tasks.PROVIDER_REDRIVE_MAX) the row
    finalizes FAILED with an honest exhausted message instead of parking.
    """
    job_id = state.get("job_id", 0)
    detail = str(
        state.get("provider_dead_detail")
        or state.get("error_message")
        or "provider unavailable"
    )
    try:
        from scraper.models import _TERMINAL_JOB_STATUSES, ScrapeJob
        from scraper.tasks import PROVIDER_REDRIVE_MAX

        job = ScrapeJob.objects.filter(pk=job_id).first()
        if job is None:
            logger.error(
                "park_provider_dead: job %s row missing — falling through to "
                "the normal failure path", job_id,
            )
            return Command(goto="cleanup", update={"messages": []})
        if (job.redispatch_count or 0) >= PROVIDER_REDRIVE_MAX:
            job.status = ScrapeJob.STATUS_FAILED
            job.error_message = (
                f"{detail} — provider-dead park exhausted after "
                f"{job.redispatch_count} re-drives. Finalized honestly; "
                f"re-drive manually when the provider window is stable."
            )[:2000]
            job.completed_at = timezone.now()
            job.save(update_fields=["status", "error_message", "completed_at"])
            logger.warning(
                "park_provider_dead: job %s exhausted %d re-drives — "
                "finalized failed", job_id, job.redispatch_count,
            )
            return Command(goto=END, update={"messages": []})
        # [wave-93.1 R-N1 follow-up] NEVER re-park a TERMINAL row (the feeder
        # into the W93.1-5 latch). The fresh last_parked_at stamp stays — a
        # park is an episode start (job-545 finding below).
        ScrapeJob.objects.filter(pk=job_id).exclude(
            status__in=_TERMINAL_JOB_STATUSES
        ).update(
            status=ScrapeJob.STATUS_PROVIDER_DEAD,
            error_message=detail[:2000],
            # Fresh stamp EVERY park: a park is an episode start, and the
            # resumer's 25-min delay runs from it. (Coalesce here kept park
            # #1's timestamp — job-545 live finding: park #2 inherited the
            # elapsed delay and re-drove immediately instead of waiting a
            # fresh window.)
            last_parked_at=float(time.time()),
        )
        logger.warning(
            "park_provider_dead: job %s parked (provider dead, re-drive %d of "
            "%d scheduled in ~25 min): %s",
            job_id, (job.redispatch_count or 0) + 1, PROVIDER_REDRIVE_MAX,
            detail[:200],
        )
    except Exception as exc:
        # A park that fails falls back to the normal failure path — the job
        # must never vanish into an unparked limbo because the park itself
        # blew up.
        logger.error(
            "park_provider_dead(job=%s) failed: %s — falling through to "
            "cleanup", job_id, exc,
        )
        return Command(goto="cleanup", update={"messages": []})
    _notify_phase(job_id, "parked_provider_dead", "done")
    return Command(goto=END, update={"messages": []})


_SHORTFALL_REMEDIATION_MAX = 1  # [wave-36 Fix 3] own budget, separate from
# _EXECUTION_RECYCLE_MAX (transport/strategy ladder) — never consume that one.


def _execution_shortfall_reason(state: ScrapeState, items: int) -> str | None:
    """[wave-36 Fix 3] Scope-adjusted shortfall verdict, ``_volume_gap``
    semantics (route_after_testing._volume_gap). Returns a reason string when
    the run is a remediation candidate, else None. The zero-item arms own
    ``items == 0`` — this gate only judges a partial delivery:
    ``0 < items < 0.25 × expected`` with ``expected = discovered_urls``
    (scope-narrowed runs NEVER qualify — success-by-design), and discovery
    must have covered ≥2 pages (items_per_page denominator)."""
    if items <= 0:
        return None
    cov = state.get("discovery_coverage") if isinstance(
        state.get("discovery_coverage"), dict
    ) else {}
    if not cov.get("ran_phase1", True):
        return None
    try:
        discovered = int(
            cov.get("found") or len(cov.get("discovered_urls") or []) or 0
        )
    except (TypeError, ValueError):
        return None
    if discovered <= 0:
        return None
    scope = (state.get("scope") or "").strip().lower()
    if scope in ("firstn", "filter") or (state.get("scope_value") or "").strip():
        return None  # scope-narrowed: never recycle a scope-satisfied run
    nav = state.get("navigation_analysis")
    ep = (nav.get("api_endpoint") or {}) if isinstance(nav, dict) else {}
    ipp = ep.get("items_per_page")
    if not isinstance(ipp, int) or isinstance(ipp, bool) or ipp <= 0:
        ipp = cov.get("items_per_page")
        if not isinstance(ipp, int) or isinstance(ipp, bool) or ipp <= 0:
            return None  # no page-size denominator → gate stays silent
    if discovered < 2 * ipp:
        return None  # under two pages covered — volume is unknowable
    if items >= 0.25 * discovered:
        return None
    return (
        f"extraction shortfall: discovery found {discovered} URLs (≥2 pages "
        f"of {ipp}) but the run shipped only {items} (<25% of expected)"
    )


def _execution_code_fixable(output_file: str, items: int) -> bool:
    """[wave-36 Fix 3] Is the shortfall the draft's own doing (writer can fix
    it) rather than the site's? Signature: the draft's output metadata records
    MORE failed products than it shipped AND at least one soft-block
    escalation (Fix 2's ``json_no_items`` keeps that counter meaningful for
    JSON walls). Unreadable metadata → NOT code-fixable (honest default)."""
    try:
        with open(output_file, encoding="utf-8") as fh:
            data = json.load(fh)
        meta = (data or {}).get("metadata") or {}
        failed = int(meta.get("failed_products") or 0)
        escalations = int(meta.get("soft_block_escalations") or 0)
    except Exception:
        return False
    return failed > max(items, 0) and escalations >= 1


def _route_after_execution(state: ScrapeState):
    """Execution-phase strategy recycle on zero-item discovery failure.

    The testing ladder verifies a draft works — then the EXECUTION run can
    still see zero items. Job-65 citybeach: the tester discovered 1,317 URLs,
    the execution fetched the same listing minutes later and got
    200-but-zero-links; nothing in the graph tried a different strategy and
    the job finalized 0 items. When the execution output shows a FAIL-class
    discovery coverage stop_reason, the draft's OWN in-run recovery (45s
    retry, proxy-ladder escalation, JSON-LD ItemList fallback) has already run
    and failed — the strategy cannot see this site's items. This node recycles
    ONCE through scraper_analyzer with the failed strategy recorded, so
    ``_escalate_strategy`` picks the next rung and a fresh
    code_writer → code_tester pass runs it.

    Everything else goes to cleanup as before: real items (the normal path),
    plain crashes (code bugs the strategy ladder cannot fix — the finalize
    gate reports them), url_list jobs (no discovery phase to blame), a
    coverage stop_reason outside the FAIL class (exhaustion-flavored
    signatures are Phase 2's test-time gate, not an execution verdict), and
    the second zero-item execution (recycle budget spent — finalize honestly
    with execution_status FAILED so cleanup does not promote a 0-item scraper).
    [T2.10] One widening: a FAILED execution whose failure IS the
    zero-discovery verdict (template DISCOVERY_ZERO rc=3, tagged by
    run_execution) recycles like the SUCCESS zero — the ladder, not cleanup,
    owns an access failure.
    """
    job_id = state.get("job_id", 0)
    status = state.get("execution_status", "")
    try:
        items = int(state.get("product_count") or 0)
    except (TypeError, ValueError):
        items = 0
    cov = state.get("discovery_coverage") if isinstance(
        state.get("discovery_coverage"), dict
    ) else {}
    stop_reason = str(cov.get("stop_reason") or "")

    # [wave-36 Fix 3] keep-better — the prior artifact from a shortfall
    # remediation wins when the retry delivered LESS (a delivering result is
    # never converted to FAIL by a recycle). Sits above every other arm:
    # restoring prior items also pre-empts a second zero-item strategy recycle.
    _prior_file = state.get("prior_output_file") or ""
    try:
        _prior_count = int(state.get("prior_product_count") or 0)
    except (TypeError, ValueError):
        _prior_count = 0
    if _prior_file and _prior_count > 0 and items < _prior_count:
        logger.warning(
            "_route_after_execution: keep-better (job %s) — remediation "
            "delivered %d < prior %d; restoring the prior artifact",
            job_id, items, _prior_count,
        )
        return Command(goto="cleanup", update={
            "output_file": _prior_file,
            "product_count": _prior_count,
            "item_count": _prior_count,
            "execution_status": "SUCCESS",
            "prior_output_file": "",
            "prior_product_count": 0,
        })

    if status == "SUCCESS" and items > 0:
        # [wave-36 Fix 3] shortfall gate — a SUCCESS run that shipped a sliver
        # of what discovery found. Zero items never reach here (zero arms own
        # it); scope-narrowed runs never qualify (_execution_shortfall_reason).
        _short = _execution_shortfall_reason(state, items)
        if _short:
            if int(state.get("shortfall_remediation_count") or 0) < (
                _SHORTFALL_REMEDIATION_MAX
            ):
                if _execution_code_fixable(
                    state.get("output_file") or "", items
                ):
                    prior_strategy = (state.get("scraper_analysis") or {}).get(
                        "strategy", ""
                    )
                    report = state.get("test_report")
                    recycled_report = (
                        dict(report) if isinstance(report, dict) else {}
                    )
                    recycled_report.update({
                        "overall_assessment": "FAIL",
                        "ready_for_execution": False,
                        "feedback_for_writer": (
                            "EXECUTION SHORTFALL REMEDIATION — the draft ran "
                            f"clean but shipped only {items} items against "
                            f"ample discovery ({_short}). Its own metadata "
                            "records failed per-item fetches after soft-block "
                            "escalations: harden the EXTRACTION side (retry/"
                            "fallback per item, tolerate soft-404 shapes, "
                            "keep rows whose partial fields exist). Discovery "
                            "is healthy — do NOT re-derive the listing URLs."
                        ),
                    })
                    logger.warning(
                        "_route_after_execution: extraction shortfall (job %s, "
                        "%d items) — remediating through the writer",
                        job_id, items,
                    )
                    return Command(goto="scraper_analyzer", update={
                        "shortfall_remediation_count": (
                            int(state.get("shortfall_remediation_count") or 0)
                            + 1
                        ),
                        "prior_output_file": state.get("output_file") or "",
                        "prior_product_count": items,
                        "strategies_tried": [{
                            "strategy": prior_strategy,
                            "reason": _short,
                        }],
                        "test_report": recycled_report,
                    })
            # Bound spent or not code-fixable: honest SUCCESS + loud warning
            # in the coverage metadata the tester's reader already surfaces.
            _cov = state.get("discovery_coverage")
            _cov = dict(_cov) if isinstance(_cov, dict) else {}
            _cov["shortfall_warning"] = _short
            logger.warning(
                "_route_after_execution: extraction shortfall NOT remediated "
                "(job %s, %d items) — %s", job_id, items, _short,
            )
            return Command(goto="cleanup", update={"discovery_coverage": _cov})
        # [wave-36 F18] A scope-narrowed SUCCESS writes the cap into the
        # coverage metadata — the tester's coverage reader then sees WHY the
        # count sits below discovery (10-of-70 at firstn/10 is the cap, not a
        # gap).
        _scope = (state.get("scope") or "").strip().lower()
        if _scope in ("firstn", "filter") or (state.get("scope_value") or "").strip():
            _cov = state.get("discovery_coverage")
            _cov = dict(_cov) if isinstance(_cov, dict) else {}
            try:
                _limit = int((state.get("scope_value") or "").strip() or 0)
            except (TypeError, ValueError):
                _limit = 0
            _cov["capped_by_scope"] = {
                "scope": _scope,
                "scope_value": state.get("scope_value") or "",
                "limit": _limit,
            }
            return Command(goto="cleanup", update={"discovery_coverage": _cov})
        return Command(goto="cleanup")
    # [wave-16 B3] Dependency park — browser_service itself could not serve
    # this run (pre-flight unhealthy, classified 502/503 with an infra
    # error_class, or discovery ended navigate_unavailable — run_execution
    # normalizes ALL of these into a navigate_unavailable coverage verdict).
    # The strategy was never given a fair window, so park instead of the
    # crash-cleanup or the strategy ladder — neither can fix a dead gateway.
    # The park is non-terminal: the beat resumer re-dispatches once /health
    # recovers. Runs that extracted items regardless are a real result
    # (transient nav noise that recovered), not an outage — they never park.
    # (route_after_testing's tester-side park uses the browser_unavailable_
    # detail state flag instead — different node, different failure surface.)
    if (not (status == "SUCCESS" and items > 0)) and (
        stop_reason == "navigate_unavailable"
    ):
        logger.warning(
            "_route_after_execution: browser_service unavailable (job %s, "
            "stop_reason=%s) — parking for auto-resume", job_id, stop_reason,
        )
        return Command(goto="park_browser_unavailable")
    # [wave-37 W37-NEW-F] Site-side auth wall (stop_reason=auth_wall, stamped
    # by the tester's discovery probe or the draft's own discovery) — no
    # strategy rung can sign in, so the ladder must never see it. Normalize
    # honestly: FAILED cleanup, like the tester's cleanup-fail arm.
    if (not (status == "SUCCESS" and items > 0)) and stop_reason == "auth_wall":
        logger.warning(
            "_route_after_execution: auth wall (job %s) — site requires "
            "sign-in; honest cleanup, no strategy recycle", job_id,
        )
        return Command(goto="cleanup", update={
            "execution_status": "FAILED",
            "error_message": (
                "Site requires sign-in; not scrapeable anonymously "
                "(discovery stop_reason=auth_wall)."
            )[:2000],
        })
    # [T2.10/wave-13] A FAILED execution is not automatically a code problem:
    # the http_navigation template exits 3 with DISCOVERY_ZERO when Phase 1
    # ran cleanly and saw no item URLs — run_execution tags EXACTLY that shape
    # (rc=3 / stderr marker) with ``no_fresh_output``. That is the SAME
    # strategy verdict as the SUCCESS zero — a clean-zero execution that
    # rc!=0'd used to fly straight past this recycle into cleanup (job-85's
    # trap). Admit ONLY runs carrying the run_execution tag: a raw FAIL-class
    # stop_reason is NOT enough, or a rc=1 traceback whose run happened to
    # record empty_first_page coverage would be misread as an access problem
    # and recycled (tracebacks are code problems; the ladder cannot fix them).
    from .nodes.route_after_testing import _COVERAGE_FAIL_STOP_REASONS

    _zero_discovery_failed = (
        status != "SUCCESS"
        and items == 0
        and bool(state.get("no_fresh_output"))
    )
    if (status != "SUCCESS" or items != 0) and not _zero_discovery_failed:
        # [wave-56 F4] url_list zero-row runs (books 579) are the one
        # exception — see _ul_recycle below. Everything else crashed /
        # stalled / no-output is a code problem, not a strategy problem —
        # the ladder cannot fix a traceback.
        _ul_recycle = _url_list_zero_row_should_recycle(
            state.get("input_mode") or "", status, items,
            error_message=str(state.get("error_message") or ""),
        )
        if not _ul_recycle:
            return Command(goto="cleanup")
    else:
        _ul_recycle = _url_list_zero_row_should_recycle(
            state.get("input_mode") or "", status, items,
            error_message=str(state.get("error_message") or ""),
        )
    if (state.get("input_mode") or "") not in (
        "list_page", "navigation", "search_term"
    ) and not _ul_recycle:
        return Command(goto="cleanup")  # url_list with items: nothing to recycle

    # [wave-34 F6] Phase-2-only collapse (prod 624 brooksrunning): Phase 1
    # discovered URLs at execution but extraction yielded ZERO rows, yet rc=0
    # under a healthy-flavored stop_reason (max_pages_hit — partly our own
    # --limit cap masquerading as the template's "max_pages_hit"). Nothing in
    # the graph treated it as a failure: no recycle, execution_status stayed
    # SUCCESS (a success writer-memory entry + skill-learn pass rode along),
    # and finalize failed the job with zero recovery. Discovered-but-empty is
    # the extraction side's failure, not the discovery side's — recycle like
    # any other zero-item verdict.
    if (
        status == "SUCCESS"
        and items == 0
        and int(cov.get("found") or 0) == 0
        and int(cov.get("discovered_urls") or 0) > 0
    ):
        logger.warning(
            "_route_after_execution: Phase-2-only collapse (job %s) — "
            "discovered %s URLs, extracted 0 rows (stop_reason=%r) → "
            "recycling as extraction_empty",
            job_id, cov.get("discovered_urls"), stop_reason,
        )
        stop_reason = "extraction_empty"

    # [wave-34 F6] extraction_empty is execution-only (written just above);
    # limit_hit is the template's honest "we capped ourselves" verdict
    # (templates/http_navigation_scraper.py no longer borrows max_pages_hit
    # for the --limit arm). Both are FAIL-class HERE; the tester-side
    # _COVERAGE_FAIL_STOP_REASONS set is deliberately untouched.
    _exec_fail_reasons = _COVERAGE_FAIL_STOP_REASONS | {"extraction_empty", "limit_hit"}
    # [wave-56 F4] A url_list zero-row run IS the fail shape regardless of the
    # stop_reason flavor — url_list has no discovery coverage to classify.
    if stop_reason not in _exec_fail_reasons and not _ul_recycle:
        logger.warning(
            "_route_after_execution: 0 items but stop_reason=%r is not a "
            "FAIL-class coverage reason — cleanup (job %s)", stop_reason, job_id,
        )
        return Command(goto="cleanup")
    if int(state.get("execution_recycle_count") or 0) >= _EXECUTION_RECYCLE_MAX:
        update: dict[str, Any] = {
            "execution_status": "FAILED",
            "error_message": (
                f"Execution produced 0 items again after a strategy recycle "
                f"(stop_reason={stop_reason}); the strategy ladder cannot see "
                f"this site's items."
            )[:2000],
        }
        logger.error(
            "_route_after_execution: zero-item execution AFTER recycle → "
            "honest cleanup (job %s, stop_reason=%s)", job_id, stop_reason,
        )
        return Command(goto="cleanup", update=update)

    prior_strategy = (state.get("scraper_analysis") or {}).get("strategy", "")
    if not prior_strategy:
        logger.error(
            "_route_after_execution: zero-item execution but no prior strategy "
            "on state — cannot escalate, cleanup (job %s)", job_id,
        )
        return Command(goto="cleanup")

    _reason = f"execution zero-items: stop_reason={stop_reason}"
    if _ul_recycle:
        _reason = f"execution zero-items (url_list): stop_reason={stop_reason}"
    report = state.get("test_report")
    recycled_report = dict(report) if isinstance(report, dict) else {}
    # The writer retry must know the draft EXECUTED and still saw nothing
    # — otherwise a passing tester report reads as "nothing to fix".
    if _ul_recycle:
        _recycle_feedback = (
            "EXECUTION RECYCLE (url_list) — the draft passed testing but "
            "extracted 0 of the submitted seed URLs AT EXECUTION "
            f"(stop_reason={stop_reason}). The transport/hydration layer is "
            "being escalated; rebuild the FETCH layer for the new strategy. "
            "The seed list is the user's — keep seed loading intact and make "
            "every seed produce an extracted row or an honest per-seed failure."
        )
    else:
        _recycle_feedback = (
            "EXECUTION RECYCLE — the draft passed testing but its Phase-1 "
            f"discovery found 0 URLs AT EXECUTION (stop_reason={stop_reason}). "
            "The strategy is being escalated; rebuild the discovery path for "
            "the new strategy. Keep the shared discovery module wiring intact "
            "and re-derive the listing URLs/selectors for it."
        )
    recycled_report.update({
        "overall_assessment": "FAIL",
        "ready_for_execution": False,
        "feedback_for_writer": _recycle_feedback,
    })
    update = {
        "execution_recycle_count": int(
            state.get("execution_recycle_count") or 0
        ) + 1,
        # Annotated add-channel: appends, and _decide_strategy's dupe guard
        # sees it so _escalate_strategy moves up the ladder.
        "strategies_tried": [{"strategy": prior_strategy, "reason": _reason}],
        "test_report": recycled_report,
    }
    _notify_phase(job_id, "scraper_analyzer", "running")
    logger.warning(
        "_route_after_execution: zero-item execution (stop_reason=%s) — "
        "recycling strategy '%s' through the ladder (job %s, recycle %d/%d)",
        stop_reason, prior_strategy, job_id,
        update["execution_recycle_count"], _EXECUTION_RECYCLE_MAX,
    )
    return Command(goto="scraper_analyzer", update=update)


# [wave-48 T2 → wave-48b] Client-rendered-listing flip — originally gated
# behind LISTING_ANCHOR_FLOOR for the local e2e. The env gate was REMOVED
# (owner call, wave-45b rule: an env var is not a proper switch — the
# reviewed merge/deploy is the switch; revert the commit to disable). The
# telemetry stamp that feeds it (``listing_client_rendered``) is always-on.


def _derive_strategy(state: ScrapeState) -> dict[str, Any]:
    """Map probe_result.connectivity.method_that_worked to a scraping strategy.

    Mirrors the mapping the old LLM scraper_analyzer was prompted with:
      - direct_http  -> http_requests (proxy none), unless discovery is form-POST-only
        (the requests template can't POST forms) -> http_navigation
      - browser_none -> http_navigation (proxy none)
      - uc_chrome_* / cloak_* -> http_navigation, proxy from the method suffix
    """
    probe = state.get("probe_result") or {}
    if not isinstance(probe, dict):
        probe = {}
    conn = probe.get("connectivity") or {}
    method = (conn.get("method_that_worked") if isinstance(conn, dict) else "") or ""
    # Fallback to site_analysis connectivity (probe may be sparse on resume).
    if not method:
        _sa = state.get("site_analysis") or {}
        _sa_conn = (_sa.get("connectivity") if isinstance(_sa, dict) else {}) or {}
        method = (
            (_sa_conn.get("method_that_worked") if isinstance(_sa_conn, dict) else "")
            or ""
        )
    method = method or ""

    # Anti-bot signal: explicit flag OR only-working-method is a stealth browser.
    _ab = probe.get("anti_bot") or {}
    anti_bot = isinstance(_ab, dict) and bool(_ab.get("detected"))
    if not anti_bot and method.startswith(STEALTH_METHOD_PREFIXES):
        anti_bot = True

    # [wave-93 item 3] Site-history flip signal — computed EARLY because the
    # mechanism_reassessment suppression below needs it before the override
    # block. Gate (plan §3b.1): only PLAIN/HTTP-or-empty measured methods are
    # eligible — direct_http* / fingerprint_* / browser_none / empty (sparse
    # resume + archived shapes need no live measurement). Stealth/uc methods
    # are already stealth-proven browser picks, and playwright_*-measured
    # hosts are deliberately OUTSIDE the positive gate [N12 scope]: neither
    # flips on history.
    if (
        (
            method.startswith("direct_http")
            or method.startswith(FINGERPRINT_METHOD_PREFIXES)
            or method == "browser_none"
            or not method
        )
        and not method.startswith(STEALTH_METHOD_PREFIXES)
    ):
        _hist = site_history_flip_signal(state)
        # [wave-93 N6] positive arm: a prior COMPLETED uc run on this domain.
        # Mutually exclusive with the negative signal by construction (that
        # one requires ZERO completions), so it is consulted only when the
        # negative arm came back empty — no wasted query on the flip path.
        _pos = site_history_positive_signal(state) if _hist is None else None
    else:
        _hist = None
        _pos = None
    _hist_applied = False  # set by the flip block (LAST in the cascade)
    _pos_applied = False   # [N6] set when the POSITIVE signal drove the flip

    # [wave-17 S4/S14] LISTING evidence (advisory listing probe, written by
    # check_accessibility) + the measured access recipe. The main ladder
    # probes the SAMPLE PDP; for discovery-mode jobs the endpoint phase 1
    # actually needs is the listing — and prod-289 proved a PDP that fetches
    # fine over plain HTTP says NOTHING about the listing (429/429/403/403 on
    # every HTTP tier while the browser rung — never tried by that job —
    # reaches it). From here on, both measurements travel with the strategy.
    _probe_listing = probe.get("listing_connectivity") if isinstance(probe, dict) else None
    if not isinstance(_probe_listing, dict):
        _probe_listing = {}
    _listing_method = str(_probe_listing.get("method_that_worked") or "")
    _listing_needs_browser = bool(_probe_listing.get("needs_browser"))
    # [wave-48 T2] yield verdict from the advisory listing probe (stamped
    # always-on by run_listing_probe_advisory). Read in BOTH duplicated
    # listing-evidence blocks on purpose — this function carries a known
    # copy-paste of the block (5667/5721) and any consumer of it must stay
    # copy-identical so a future de-duplication can't strand one side.
    _lcr = bool(_probe_listing.get("listing_client_rendered"))
    _lcr_reason = str(_probe_listing.get("client_rendered_reason") or "")

    # Proxy tier from the method suffix (mirrors the prompt mapping).
    if "residential" in method:
        proxy_tier = "residential"
    elif "datacenter" in method:
        proxy_tier = "datacenter"
    else:
        proxy_tier = "none"
    # [T2.1/wave-13] Tier durability: a previously-escalated tier must survive
    # re-derivation — the probe method doesn't change between cycles, so a
    # pure re-derive would silently drop back to the probe's tier and repeat
    # the exact experiment that exhausted the ladder. Honor the STRONGER of
    # the two (probe evidence vs. escalation); a downgrade never happens.
    try:
        _prior_tier = str(
            (state.get("scraper_analysis") or {}).get("proxy_tier") or ""
        )
    except Exception:
        _prior_tier = ""
    if (
        _prior_tier in _PROXY_TIER_LADDER
        and proxy_tier in _PROXY_TIER_LADDER
        and _PROXY_TIER_LADDER.index(_prior_tier)
        > _PROXY_TIER_LADDER.index(proxy_tier)
    ):
        proxy_tier = _prior_tier
    # [wave-17 S4/S17] Per-class egress tiers. The S4 single-tier raise ("the
    # listing's tier wins for BOTH phases") is wrong on crocs-class sites,
    # where the two URL classes measure DIFFERENT working identities: listing
    # opens only via cloak_residential while the PDP needs cloak_datacenter —
    # raising the extraction tier to residential made every phase-2 fetch a
    # perpetual 403 challenge (title fell back to the domain placeholder,
    # price empty, measured live 2026-09-03). The recipe now carries BOTH
    # measured tiers: proxy_tier = the PDP's (phase 2, the output-producing
    # phase), discovery_proxy_tier = the listing's (phase 1). Sites where one
    # tier serves both classes get equal values and behave exactly as before.
    _discovery_tier = proxy_tier
    for _t in ("residential", "datacenter"):
        if _listing_method.endswith(f"_{_t}"):
            _discovery_tier = _t
            break

    # [wave-17 S4/S14] LISTING evidence (advisory listing probe, written by
    # check_accessibility) + the measured access recipe. The main ladder
    # probes the SAMPLE PDP; for discovery-mode jobs the endpoint phase 1
    # actually needs is the listing — and prod-289 proved a PDP that fetches
    # fine over plain HTTP says NOTHING about the listing (429/429/403/403 on
    # every HTTP tier while the browser rung — never tried by that job —
    # reaches it). From here on, both measurements travel with the strategy.
    _probe_listing = probe.get("listing_connectivity") if isinstance(probe, dict) else None
    if not isinstance(_probe_listing, dict):
        _probe_listing = {}
    _listing_method = str(_probe_listing.get("method_that_worked") or "")
    _listing_needs_browser = bool(_probe_listing.get("needs_browser"))
    # [wave-48 T2] yield verdict from the advisory listing probe (stamped
    # always-on by run_listing_probe_advisory). Read in BOTH duplicated
    # listing-evidence blocks on purpose — this function carries a known
    # copy-paste of the block (5667/5721) and any consumer of it must stay
    # copy-identical so a future de-duplication can't strand one side.
    _lcr = bool(_probe_listing.get("listing_client_rendered"))
    _lcr_reason = str(_probe_listing.get("client_rendered_reason") or "")

    meth = method.lower()
    # Listing-page JS-rendering signal (navigate_explore._verify_rendering, propagated
    # via navigate_synthesize). "csr" = item links only appear after JS rendering, so
    # http_requests can't reach them → pick a browser strategy upfront. Fixes the
    # ayahealthcare class: homepage reachable via direct_http but listings JS-rendered.
    _nav = state.get("navigation_analysis") or {}
    _rendering = (_nav.get("rendering_verified") if isinstance(_nav, dict) else None) or "unknown"
    # Embedded-JSON data-model signal (navigate_explore detector → navigate_synthesize).
    # Surfaced on scraper_analysis so code_writer sees it in one place and it survives
    # retries. "embedded_json" = items live in a <script> JSON blob in the listing page,
    # NOT detail pages — a third data model. The strategy itself still comes from the
    # rendering cascade above (ssr→http_requests / csr→http_navigation); this only tags
    # the model so code_writer extracts records from the listing JSON (no per-detail Phase 2).
    _data_source = (_nav.get("data_source") if isinstance(_nav, dict) else None) or "none"
    _embedded_json = (_nav.get("embedded_json") if isinstance(_nav, dict) else None) or None
    # JS-rendered listing → browser-backed strategy, REGARDLESS of how the probe
    # reached the page (method_that_worked). The listing's render need is
    # independent of probe access: a site whose homepage is reachable via
    # cloak_none can still have a Coveo/React listing that http_navigation's
    # /navigate (2s render wait) can't surface. The previous gate nested this
    # inside `if meth == "direct_http"`, so a cloak_none probe bypassed it and
    # picked http_navigation for a Coveo site → 0 discovered.
    if _rendering == "browser":
        # browser_traverse ran (rendering=browser), but that ALONE doesn't mean the
        # listing is JS-rendered — a form-POST→SSR site (locumtenens) is HTTP-
        # reachable via POST replay and must stay on http_requests. Only a GET-
        # navigated listing that needed the browser to render (Coveo/React) needs
        # playwright. Distinguish by the discovery form method the traverser recorded:
        # POST → SSR results → http_requests; GET → JS-rendered listing → playwright.
        _form_method = ""
        _search = _nav.get("search") if isinstance(_nav, dict) else None
        if isinstance(_search, dict):
            _form_method = (_search.get("form_method") or "").upper()
        if _form_method == "POST":
            strategy = "http_requests"
        elif method.startswith(FINGERPRINT_METHOD_PREFIXES):
            # [wave-28/job-524 revolve] A fingerprint_* method_that_worked
            # means the plain-HTTP rung was rejected and curl_cffi TLS
            # impersonation answered — an HTTP transport, measured. The
            # fingerprint rungs splice in BEFORE the playwright rungs in the
            # probe ladder, so unlike the stealth case below this does NOT
            # prove browsers are blocked, but it proves plain `requests` is:
            # derive the HTTP strategy that rides src/http_fetch's ladder
            # (whose final tier IS the fingerprint re-issue — the job-66
            # birkenstock shape). Bare playwright here is at best unproven
            # (revolve's navigator measured it dying on VerifyHuman.jsp) and
            # burned the writer's whole budget twice.
            strategy = "http_requests"
        elif method.startswith(STEALTH_METHOD_PREFIXES):
            # [job-83 woolworths] The probe's escalation ladder tries every
            # playwright tier BEFORE it reaches a working uc_chrome/cloak
            # method — so a stealth method_that_worked means every playwright
            # tier that ran was BLOCKED (woolworths: playwright_none/
            # datacenter/residential all failed; uc_chrome_none + uc_chrome_
            # residential succeeded). Bare playwright cannot render here, and
            # _enforce_anti_bot_strategy deliberately leaves it unrewritten.
            # Derive the probe-proven browser flavor instead: http_navigation's
            # /navigate applies the cloak fingerprint server-side.
            strategy = "http_navigation"
        else:
            strategy = "playwright"
    elif _rendering == "csr":
        # navigate_explore._verify_rendering: lighter CSR where the server-side
        # /navigate render surfaces the links.
        strategy = "http_navigation"
    elif meth == "direct_http" and not _is_form_only_discovery(state, state.get("url", "")):
        strategy = "http_requests"
    elif meth.startswith(FINGERPRINT_METHOD_PREFIXES):
        # [wave-28/job-524] No rendering evidence (or CSR handled above): the
        # browser-backed default is wrong for a fingerprint-proven site — the
        # only measured-working transport is TLS-impersonated HTTP.
        strategy = "http_requests"
    else:
        # browser_none, uc_chrome_*, cloak_*, or form-only direct_http → browser-backed.
        strategy = "http_navigation"

    # API-strategy override: when browser_traverse captured a backend JSON data API
    # (data_source == "api" + an api_endpoint), the items come from that API — use
    # internal_api (HTTP + JSON paginated loop), NOT http_requests/http_navigation.
    # This aligns scraper_analysis.strategy with the api_section + api_scraper.py
    # template hint build_code_writer_message already emits; without it, code_writer
    # follows the http_requests strategy field and builds a listing-paginating scraper
    # that hangs on CSR pages with no paginated listing (aya).
    _nav_api = (_nav.get("api_endpoint") if isinstance(_nav, dict) else None) or {}
    _nav_api = _nav_api if isinstance(_nav_api, dict) else {}
    # Gate on the API being a REAL data source for this query — POSITIVE COUNT
    # EVIDENCE required:
    #   - items_per_page > 0, AND
    #   - count is a positive int (> 0).
    # items_per_page>0 is nearly vacuous as a signal: verify_api returns no
    # descriptor at all unless it found a non-empty dict-array, then sets
    # items_per_page = len(items) >= 1 — so every descriptor ever emitted
    # satisfies it. The ketchcdn consent-config poison yielded
    # items_per_page=5 from a 5-element array inside the CMP blob. count>0 is
    # the gate's one real discriminator:
    #   - count > 0   (aya: 26955)                              -> pass
    #   - count null  (ketchcdn consent config, useinsider personalization,
    #                  sidley taxonomy, zquiet heatmap)          -> rejected
    #   - count == 0  (Coveo explicit zero, lw.com)              -> rejected
    # The explicit-zero check predates this gate (lw.com regression:
    # totalCount=0 yet ~15 sample items -> internal_api -> 1 item vs
    # playwright's 20); the null rejection is the job-12 fix.
    # Honest scope: this is a NO-COUNT filter, not a full poison filter — an
    # endpoint reporting a real-looking total while returning non-item records
    # (review widgets, totalResults:N) still passes; catching that class needs
    # content-evidence verification (sample_keys/content_type, now retained by
    # _project_api_endpoint), not a weaker count rule. Legit no-total APIs
    # (Shopify /products.json feeds, cursor-paginated APIs) are downgraded to
    # the next strategy BY DESIGN; code_writer's catalog guidance can still
    # reach the feed directly.
    _api_items = _nav_api.get("items_per_page")
    _api_count = _nav_api.get("count")
    if (
        _data_source == "api"
        and (_nav_api.get("url") or _nav_api.get("api_url"))
        and isinstance(_api_items, int)
        and not isinstance(_api_items, bool)
        and _api_items > 0
        and isinstance(_api_count, int)
        and not isinstance(_api_count, bool)
        and _api_count > 0
    ):
        strategy = "internal_api"

    # Evidence precedence (job-12 fix S3): when the descriptor carries NO
    # positive count evidence (the gate above declined internal_api), an
    # explicit mechanism verdict produced by the content/product analysis
    # outranks this function's heuristic cascade. Priceline shipped
    # mechanism_reassessment.recommended="playwright" with OCC-interception
    # instructions while the consent-config descriptor dragged the strategy
    # elsewhere — the measured-page verdict was already on disk and must win.
    # Browser/HTTP strategy names ONLY: a recommendation can never re-arm
    # internal_api past the count gate (measured evidence outranks opinion,
    # and poison descriptors report opinions too).
    _rec_recommended = ""
    _rec_key = ""
    for _pa_key in ("content_analysis", "product_analysis"):
        _pa = state.get(_pa_key)
        if isinstance(_pa, dict):
            _mr = _pa.get("mechanism_reassessment")
            if isinstance(_mr, dict):
                # T1.5: the key-alias version read ONLY `.recommended` — the
                # next synonym the analyzer model coins is silently dropped
                # again (the exact drift class S3 was written to close). Two
                # halves, in order:
                #   1. verdict keys (known verdict-bearing names, fixed order);
                #   2. a bounded VALUE scan over the remaining keys.
                # The bare value-match a critic proposed is WORSE than either:
                # origin-marking keys (original_recommendation,
                # site_analyzer_said) carry the OLD verdict as their VALUE, so
                # an unfiltered scan flips strategy to the very thing the
                # reassessment argued against. Excluded here. Exact-token +
                # enum-only stays (a contaminated artifact must not become
                # self-confirming); ambiguous (≥2 distinct candidates) is
                # ignored, not guessed.
                _MR_VERDICT_KEYS = (
                    "recommended", "reassessed_mechanism", "recommended_mechanism",
                )
                _MR_ORIGIN_TOKENS = ("original", "said", "previous", "prior", "old", "was")
                _MR_ENUM = ("http_requests", "http_navigation", "playwright")
                for _k in _MR_VERDICT_KEYS:
                    _v = str(_mr.get(_k) or "").strip().lower()
                    if _v in _MR_ENUM:
                        _rec_recommended = _v
                        _rec_key = _k
                        break
                if not _rec_recommended:
                    _candidates: list[str] = []
                    for _mk, _mv in _mr.items():
                        if any(_tok in str(_mk).lower() for _tok in _MR_ORIGIN_TOKENS):
                            continue
                        _mv_s = str(_mv or "").strip().lower()
                        if _mv_s in _MR_ENUM and _mv_s not in _candidates:
                            _candidates.append(_mv_s)
                    if len(_candidates) == 1:
                        _rec_recommended = _candidates[0]
                        _rec_key = "value-scan"
                    elif len(_candidates) > 1:
                        logger.warning(
                            "_derive_strategy: ambiguous mechanism_reassessment "
                            "values %s — ignored (job-level state key %s)",
                            _candidates, _pa_key,
                        )
                if _rec_recommended:
                    break
    # [job-114 citychic / job-115 sephora.cz] Probe-proven stealth outranks the
    # reassessment OPINION. The probe ladder tries every playwright tier AND
    # every direct-http tier BEFORE it reaches a working uc_chrome/cloak method
    # — so a stealth method_that_worked MEASURES that bare playwright and plain
    # requests are blocked. The product-analyzer's prose verdict ("recommend
    # playwright") is an opinion about that same measurement and cannot
    # un-disprove it (both jobs shipped doomed playwright drafts this way —
    # 114's override literally read: mechanism_reassessment[recommended]='
    # playwright' outranks count=None descriptor). On a stealth-proven site the
    # override is therefore SUPPRESSED — never applied, not even capped: it
    # must not trample the cascade's POST-form http_requests pick either
    # (POST replay is not probe-disproven; locumtenens contract). Non-stealth
    # sites keep the job-12 priceline semantics untouched — there the
    # reassessment carries a genuinely measured page verdict this heuristic
    # cascade never ran.
    _override_suppressed = bool(
        method.startswith(STEALTH_METHOD_PREFIXES)
        or method.startswith(FINGERPRINT_METHOD_PREFIXES)
        or bool(_hist)
        or bool(_pos)  # [N6] the positive flip outranks the prose opinion too
    )
    _strategy_source = ""
    if (
        _rec_recommended in ("http_requests", "http_navigation", "playwright")
        and not (
            isinstance(_api_count, int)
            and not isinstance(_api_count, bool)
            and _api_count > 0
        )
        and strategy != _rec_recommended
    ):
        if _override_suppressed:
            # [T1.10/wave-13] This string must NOT contain the
            # "mechanism_reassessment" token: subagents._suppress_mechanism_
            # reassessment reads that token as "the verdict was APPLIED" and
            # renders the contradicting block into the writer seed — the
            # suppression branch was defeating its own suppression (jobs
            # 114/115 shipped doomed playwright drafts even after N13 because
            # the writer still read "recommend playwright" here). "ignored" +
            # "stealth-proven" stay (pinned by test_job83_job88_classes).
            if method.startswith(FINGERPRINT_METHOD_PREFIXES):
                # [wave-28] Fingerprint-honest wording: the playwright rungs
                # may not have run (they splice in AFTER the fingerprint
                # rungs), so we must not claim they were "disproved" — the
                # measured fact is that plain-HTTP TLS was rejected and the
                # impersonated client answered.
                _strategy_source = (
                    f"; product-analyzer verdict[{_rec_key}]={_rec_recommended!r} "
                    f"ignored — stealth-proven probe measured TLS-impersonated "
                    f"HTTP as the working transport"
                )
            elif _hist:
                # [wave-93 item 3] History-based suppression: the method was
                # plain/empty (the flip gate), so NOTHING was stealth-proven
                # — the measured fact is this domain's crawl record. Wording
                # constraints (plan §3b.2): no "mechanism_reassessment" token
                # (T1.10, pinned by test_job83_job88_classes) and no
                # stealth-proven claim (wave-28 fingerprint-wording rule).
                _strategy_source = (
                    f"; product-analyzer verdict[{_rec_key}]={_rec_recommended!r} "
                    f"ignored — site-history measured plain-transport crawl "
                    f"blocks ({_hist['block_jobs']} jobs) on this domain"
                )
            else:
                _strategy_source = (
                    f"; product-analyzer verdict[{_rec_key}]={_rec_recommended!r} "
                    f"ignored — stealth-proven probe disproved playwright and "
                    f"http_requests at every probe tier"
                )
        else:
            strategy = _rec_recommended
            _strategy_source = (
                f"; mechanism_reassessment[{_rec_key}]={_rec_recommended!r} "
                f"outranks count={_api_count!r} descriptor"
            )

    # [wave-17 S4] A browser-only LISTING upgrades the DISCOVERY transport:
    # http_requests' phase 1 fetches listings over plain HTTP, which the
    # listing probe just measured as blocked. http_navigation's phase 1 goes
    # through browser_service /navigate (browser rung) — phase 2 rides the
    # same recipe (proven: the recipe that opens the listing opens the PDPs).
    # Upgrades only — never downgrades, never touches internal_api (API
    # evidence outranks; the count gate already decided with content proof).
    if _listing_needs_browser and strategy == "http_requests":
        strategy = "http_navigation"
        _strategy_source += (
            "; listing probe measured every HTTP rung blocked on the listing "
            "while a browser rung reached it — discovery rides the browser rung"
        )

    # [wave-48 T2 → wave-48b] A CLIENT-RENDERED listing starves http_requests'
    # phase 1 exactly like a blocked one — the listing probe's byte floor
    # measured reachability, not yield (job 1082 wonderbly: 142KB Astro+Algolia
    # shell, 0 grid anchors, shipped 2 of firstn/10 as COMPLETED). Same upgrade
    # shape as the seam above, unconditional (wave-45b: the merge is the
    # switch). Guards:
    #   - strategy == "http_requests" only — never touches internal_api
    #     (API evidence outranks) or a strategy already browser-lane;
    #   - NOT on a stealth/fingerprint-proven method (job-524 revolve): a
    #     fingerprint win measures that plain HTTP was REJECTED and
    #     TLS-impersonated HTTP answered — upgrading discovery to a vanilla
    #     browser lane the probe never proved repeats that burn;
    #   - NOT on a form-POST-discovered listing (locumtenens replay
    #     contract): the cascade deliberately keeps those on http_requests
    #     because http_navigation's phase 1 cannot replay the POST.
    #   [wave-52 job-523 briscoes] The fingerprint guard's premise is "the
    #     browser rungs AFTER fingerprint never ran — nothing is proven about
    #     browsers". Inside the _rendering == "browser" cascade that premise
    #     is false: browser_traverse rendered the listing and extracted item
    #     URLs from it (523: 20 product URLs off the MCP browser while the
    #     raw TLS-HTTP shell carried ZERO /product/ anchors). In that
    #     measured shape the LCR flip fires on fingerprint methods too —
    #     TLS-HTTP can FETCH the shell but can never DISCOVER in it. The
    #     revolve concern stays honored: http_navigation's /navigate applies
    #     the fingerprint server-side and access_recipe.fingerprint_profile
    #     travels (the profile is re-derived below from the same method).
    #     The STEALTH guard stays absolute: those rungs mean every browser
    #     tier measured BLOCKED (job-83 woolworths) — and the stealth branch
    #     above already derives http_navigation there anyway.
    #   [wave-52 job-524 citychic] The LCR stamp is not the only browser-lane
    #     proof. 524's traverse rendered the listing and extracted 20 item
    #     URLs, but the raw TLS shell carried item anchors so the static LCR
    #     detector stayed silent — the fingerprint exception then never fired
    #     and the job shipped http_requests anyway (a template that cannot
    #     discover in the shell it can fetch). So the flip's first gate
    #     accepts EITHER evidence: the LCR stamp, or rendering==browser WITH
    #     traverse-extracted item URLs. The revolve discriminator is exactly
    #     the items: revolve's browser RENDERED but extracted NOTHING (it was
    #     dying on VerifyHuman.jsp) — rendered-but-zero-items stays
    #     http_requests. Fingerprint methods keep the arm (the exception
    #     above is the only http_requests+browser shape that matters here);
    #     the POST contract still outranks everything.
    _flip_search = (
        _nav.get("search") if isinstance(_nav, dict) else None
    ) or {}
    _flip_il = (
        _nav.get("item_links") if isinstance(_nav, dict) else None
    ) or {}
    _traverse_items = len(_flip_il.get("url_examples") or [])
    if (
        (
            _lcr
            or (_rendering == "browser" and _traverse_items > 0)
        )
        and strategy == "http_requests"
        and (
            not method.startswith(
                (*STEALTH_METHOD_PREFIXES, *FINGERPRINT_METHOD_PREFIXES)
            )
            or (_rendering == "browser" and method.startswith(FINGERPRINT_METHOD_PREFIXES))
        )
        and str(_flip_search.get("form_method") or "").upper() != "POST"
    ):
        strategy = "http_navigation"
        if _lcr:
            _strategy_source += (
                "; listing probe measured ZERO item anchors in a content-rich "
                "non-JS shell — client-rendered listing (job-1082 class), "
                "discovery rides the browser lane"
            )
        else:
            _strategy_source += (
                "; browser traverse rendered the listing and extracted "
                f"{_traverse_items} item URLs from it (job-524 class) — "
                "TLS-HTTP can fetch the shell but cannot discover in it, "
                "discovery rides the browser lane"
            )

    # [wave-93 item 3] SITE-HISTORY FLIP — LAST in the cascade (after the
    # listing-needs-browser upgrade and the LCR flip, before the tier-purity
    # block: purity skips browser-shaped strategies, and the recipe computed
    # below then sees method uc_residential + tier residential -> stealth
    # "uc"). Measured crawl-failure history outranks the probe's small-burst
    # method: a plain/HTTP transport can sustain a 3-5 fetch burst yet still
    # be PX-walled at item ~12 of a real crawl (yeti.com: 5 failed prod
    # jobs on plain transports, zero successes ever; jobs 2425+2427 both
    # 0/156 AFTER the probe passed fingerprint rungs).
    #   [B2] The gate is on the METHOD only — the tier is stamped
    #   unconditionally: yeti's documented shapes include
    #   fingerprint_chrome_residential, and fp_residential is TLS-
    #   impersonated HTTP, precisely the transport that got walled 0/156.
    #   A prior-tier gate (v1's `proxy_tier in ("none", "datacenter")`)
    #   excluded that shape on the first derivation AND on every retry
    #   (S17 durability re-raises it).
    #   [decided] The count-proven internal_api pick is NEVER flipped: the
    #   predicate requires the final strategy in (http_requests,
    #   http_navigation) — internal_api sites are byte-identical.
    if (_hist or _pos) and strategy in ("http_requests", "http_navigation"):
        from urllib.parse import urlparse as _up

        try:
            _hist_domain = registrable_domain(
                _up(str(state.get("url") or "")).netloc.lower()
            )
        except Exception:
            _hist_domain = ""
        strategy = "http_navigation"
        proxy_tier = "residential"        # stamped unconditionally [B2]
        _discovery_tier = "residential"   # [C4] phase-1 discovery rides UC too
        method = "uc_residential"         # EFFECTIVE method (probe_result
        # stays honest — only the analysis carries the flipped identity).
        anti_bot = True
        _hist_applied = True
        if _pos and not _hist:
            # [wave-93 N6] POSITIVE arm: the transport that COMPLETED
            # derives next — a prior completed run proves this exact
            # identity sustains a crawl on the domain.
            _pos_applied = True
            _strategy_source += (
                f"; site-history positive: {_pos['completed_jobs']} prior "
                f"COMPLETED job(s) on {_hist_domain or 'this domain'} ran "
                "the uc transport — flipped the plain pick to "
                "http_navigation + uc_residential on the residential tier"
            )
        else:
            _strategy_source += (
                f"; site-history flip: {_hist['block_jobs']} prior failed jobs "
                f"on {_hist_domain or 'this domain'} measured plain-transport "
                "crawl blocks with zero completions — flipped to "
                "http_navigation + uc_residential on the residential tier"
        )

    # Discovery config: propagate the navigator's pagination detection so the
    # template uses the RIGHT config_for_* preset (load_more vs page_param vs
    # next_button) — deterministic, not code_writer's guess.
    _disc_pag = (_nav.get("discovery") or {}).get("pagination") if isinstance(_nav, dict) else None
    if not _disc_pag:
        _disc_pag = _nav.get("pagination") if isinstance(_nav, dict) else None
    _discovery_config = None
    if isinstance(_disc_pag, dict) and _disc_pag.get("type"):
        # The navigator (navigate_explore.py) emits `page_param`/`page_size` for
        # offset_param (?start=0&sz=24); other paths emit canonical
        # `page_param_name`/`items_per_page`. Accept BOTH so offset_param values
        # reach config_for_page_param via discovery_config.json instead of being
        # silently dropped (graph.py field-name pipeline bug).
        _discovery_config = {
            "type": _disc_pag.get("type"),
            "page_param_name": _disc_pag.get("page_param_name") or _disc_pag.get("page_param"),
            "items_per_page": _disc_pag.get("items_per_page") or _disc_pag.get("page_size"),
            "next_button_selector": _disc_pag.get("next_button_selector"),
            "max_pages": _disc_pag.get("max_pages"),
        }

    # [T3.4-restricted/wave-13] The probe method's tier suffix describes the
    # BROWSER experiment that worked. A pure-HTTP strategy on a NON-stealth
    # method must not inherit it — the writer would otherwise bake a paid
    # proxy tier into a requests/API draft whose access path (POST replay,
    # backend API) the probe never disproved. Stealth-proven methods KEEP
    # their tier: the probe measured that every direct tier was blocked, and
    # an http draft faces the same wall.
    _browser_shaped = strategy in (
        "playwright", "http_navigation", "stealth_browser",
        "seleniumbase_uc", "undetected_chromedriver",
    )
    # Fingerprint-proven methods KEEP their tier like stealth ones: the ladder
    # ran (and failed) every rung below `fingerprint_*_<tier>`, so a proxied
    # fingerprint success is measured evidence the unproxied one is blocked —
    # [wave-28] and http_fetch's fingerprint tier itself rides the residential
    # exit, so the tier must survive into the draft's env staging.
    if (
        not _browser_shaped
        and not method.startswith(STEALTH_METHOD_PREFIXES)
        and not method.startswith(FINGERPRINT_METHOD_PREFIXES)
    ):
        proxy_tier = "none"

    # [wave-17 S14] The MEASURED rung travels with the analysis: top-level
    # method_that_worked (every downstream reader used to re-derive it from
    # the nested connectivity dict or lose it entirely) plus an access_recipe
    # — the stealth/tier identity the probe/listing probe actually proved —
    # so code_writer seeds, template placeholders and run-time env staging
    # all draw from ONE measured source instead of re-guessing.
    #
    # [wave-17 S22] A listing probe BLOCKED on every rung is anti-bot evidence
    # in itself: every identity, stealth ones included, was refused with
    # block-class statuses. One clean PDP snapshot (anti_bot.detected=False —
    # the challenge is per-URL-class and the PDP happened to answer) cannot
    # out-vote it. crocs 2026-09-04: PDP answered clean once → stealth="none"
    # → the draft launched VANILLA Chromium against a Cloudflare listing the
    # same session's product_analyzer watched challenge twice, and the run
    # burned before it started. The rungs' own per-attempt `blocked` verdict
    # is the signal (a plain 404 sets blocked=False — never folded in).
    _listing_block_evidence = isinstance(_probe_listing, dict) and any(
        bool(a.get("blocked"))
        for a in (_probe_listing.get("attempts") or [])
        if isinstance(a, dict)
    )
    anti_bot = bool(anti_bot or _listing_block_evidence)
    _stealth_proven = method.startswith(STEALTH_METHOD_PREFIXES) or (
        _listing_method.startswith(STEALTH_METHOD_PREFIXES)
    )
    # [wave-91 D6] The uc flavor travels in the recipe: "uc" ONLY when the
    # PDP's measured rung is a uc_ rung AND its tier is residential (the
    # relay is residential-only; uc_residential is the only uc rung). ANY
    # other combination — PDP cloak + listing uc, uc listing + PDP
    # cloak_datacenter — keeps the cloak expression below; a uc flavor with a
    # non-residential tier is forbidden. The uc branch sits FIRST so the
    # widening (uc_* is now stealth-proven) cannot fold uc into cloak.
    _recipe_stealth = (
        "uc"
        if (method.startswith("uc_") and proxy_tier == "residential")
        else (
            "cloak"
            if (
                _stealth_proven
                or (_listing_needs_browser and _browser_shaped)
                or (anti_bot and _browser_shaped)
            )
            else "none"
        )
    )
    analysis: dict[str, Any] = {
        "strategy": strategy,
        "scraping_mechanism": strategy,
        "scraping_method": strategy,
        "recommended_strategy": strategy,
        "proxy_tier": proxy_tier,
        "method_that_worked": method or None,
        "access_recipe": {
            "stealth": _recipe_stealth,
            "proxy_tier": proxy_tier,
            "discovery_proxy_tier": _discovery_tier,
            "needs_browser": _browser_shaped or _listing_needs_browser,
            # T0.4: the measured impersonation profile travels with the
            # recipe — PDP rung first, listing rung as fallback. Tier-2's
            # fingerprint reroute reads this instead of re-parsing rungs.
            "fingerprint_profile": _fingerprint_profile(method)
            or _fingerprint_profile(_listing_method),
            "listing_probe": bool(_probe_listing),
            "evidence": (
                f"pdp_method={method or 'none'}; listing_method="
                f"{_listing_method or ('blocked' if _probe_listing else 'not_probed')}"
                + (
                    f"; listing_client_rendered={_lcr_reason or 'yes'}"
                    if _lcr
                    else ""
                )
            ),
        },
        "connectivity": {"method_that_worked": method},
        "anti_bot": {"detected": anti_bot},
        "confidence_score": 0.9,
        "data_source": _data_source,
        "embedded_json": _embedded_json,
        "api_endpoint": _nav_api,
        "discovery_config": _discovery_config,
        "strategy_justification": (
            f"Deterministic: method_that_worked={method or 'unknown'} -> {strategy} "
            f"(proxy={proxy_tier}, anti_bot={anti_bot}, rendering={_rendering}, "
            f"data_source={_data_source}){_strategy_source}"
        ),
    }
    if _hist_applied:
        # [wave-93 item 3] Provenance stamp. Every flipped key above was
        # stamped by the cascade mutating in place (strategy /
        # scraping_mechanism / scraping_method / recommended_strategy /
        # proxy_tier / method_that_worked / connectivity.method_that_worked /
        # access_recipe{stealth, proxy_tier, discovery_proxy_tier,
        # needs_browser, fingerprint_profile} / anti_bot.detected), so the
        # return construction stays the UNCHANGED normal path (plan §3e).
        # Only NEW keys are written here; confidence_score, data_source,
        # embedded_json, api_endpoint, discovery_config, listing_connectivity
        # and critical_fix are correctly untouched [N13]. state["probe_result"]
        # is never mutated — the measured probe record stays honest [§3c].
        # [N6] the positive arm stamps its own source/keys — the analysis
        # shape mirrors the negative one so consumers need no new branches.
        if _pos_applied:
            analysis["strategy_source"] = "site_history_positive"
            analysis["history_completed_jobs"] = _pos["completed_jobs"]
            analysis["access_recipe"]["history"] = {
                "source": "site_history_positive",
                "positive_method": _pos["positive_method"],
                "completed_jobs": _pos["completed_jobs"],
            }
        else:
            analysis["strategy_source"] = "site_history"
            analysis["history_block_jobs"] = _hist["block_jobs"]
            analysis["access_recipe"]["history"] = {
                "source": "site_history",
                "block_jobs": _hist["block_jobs"],
                "sample_errors": _hist["sample_errors"],
            }
    if _probe_listing:
        analysis["listing_connectivity"] = _probe_listing

    # On retry, carry a critical_fix synthesized from the prior crash so code_writer
    # makes a targeted fix (the read-only analyzer that authored critical_fix is gone).
    _tr = state.get("test_report") or {}
    _crash = (_tr.get("crash_error") or "") if isinstance(_tr, dict) else ""
    # code_tester nests crash info at script_checks.crash_error (not top-level).
    if not _crash and isinstance(_tr, dict):
        _sc = _tr.get("script_checks")
        if isinstance(_sc, dict):
            _crash = _sc.get("crash_error") or _sc.get("error_message") or ""
    if _crash:
        analysis["critical_fix"] = {
            "issue": f"Previous scraper crashed: {str(_crash)[:300]}",
            "root_cause": "See crash above — the scraper hit this error during testing.",
            "fix": "Make a MINIMAL, targeted fix for THIS error; do NOT rewrite from scratch.",
        }
    return analysis


def _is_form_only_discovery(state: dict, url: str) -> bool:
    """True when discovery requires POSTing a form the requests template can't do.

    Generic — keys on structural signals in navigation_analysis (no category_links
    + POST/CSRF search or form-method filters), excluding sites with a same-domain
    JSON API (those use internal_api). Mirrors the old prompt override.
    """
    nav = state.get("navigation_analysis") or {}
    if not isinstance(nav, dict):
        return False
    categories = nav.get("categories") or {}
    category_links = (
        categories.get("category_links") if isinstance(categories, dict) else None
    ) or []
    search = nav.get("search") or {}
    filters = nav.get("filters") or {}
    form_only = (
        (not category_links)
        and (
            (isinstance(search, dict) and search.get("classic_search_method") == "post")
            or (isinstance(search, dict) and bool(search.get("classic_search_requires_csrf")))
            or (isinstance(filters, dict) and filters.get("method") == "form")
        )
    )
    if not form_only:
        return False
    from urllib.parse import urlparse as _urlparse

    api = nav.get("api_endpoint") or {}
    api_url = (api.get("url") or "") if isinstance(api, dict) else ""
    if api_url:
        api_host = _urlparse(api_url).hostname or ""
        site_host = _urlparse(url).hostname or ""
        if api_host and site_host and api_host == site_host:
            return False
    return True



def _fix_scraper_syntax(
    agent, state: ScrapeState, config: RunnableConfig, job_id: int, slug: str,
    max_tries: int = 3,
) -> None:
    """Re-invoke code_writer to fix syntax errors in scraper_draft.py.

    code_writer has no shell tool to self-validate parseability, so the node
    does it: ast.parse the scraper, and on SyntaxError feed the exact error
    (line + message) back to code_writer for an immediate fix. This keeps
    syntax errors out of code_tester's path — code_tester should test
    FUNCTIONALITY, not parseability. Best-effort: if still unparseable after
    max_tries, return and let code_tester catch it (the prior behavior).
    """
    import ast

    from langchain_core.messages import HumanMessage

    scraper_path = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
    for attempt in range(max_tries):
        if not os.path.isfile(scraper_path):
            return
        try:
            with open(scraper_path, errors="ignore") as fh:
                ast.parse(fh.read())
            if attempt > 0:
                logger.info(
                    "_invoke_code_writer: syntax fixed after %d attempt(s) (job %s)",
                    attempt, job_id,
                )
            return  # parses clean
        except SyntaxError as exc:
            logger.warning(
                "_invoke_code_writer: syntax error (attempt %d/%d) in scraper_draft.py line %s: %s",
                attempt + 1, max_tries, exc.lineno, exc.msg,
            )
            line_ctx = f"  { (exc.text or '').strip() }" if exc.text else ""
            fix_msg = [HumanMessage(content=(
                f"Your `workspace/{slug}/scraper_draft.py` has a Python syntax error and will not run:\n"
                f"  **Line {exc.lineno}: {exc.msg}**\n{line_ctx}\n\n"
                f"Read `workspace/{slug}/scraper_draft.py`, locate the error near line {exc.lineno}, "
                f"and use `edit_file` to fix ONLY the parse error — do NOT rewrite the whole scraper. "
                f"Common causes: unclosed bracket/parenthesis/quote, bad indentation, a broken "
                f"f-string, or a stray character. Fix it now."
            ))]
            hb = _start_heartbeat(job_id, "code-writer")
            try:
                result = _invoke_agent_with_timeout(
                    agent, fix_msg, _agent_config(config, "code_writer"),
                    "code_writer", job_id,
                )
                _persist_agent_logs(state, result, "code-writer", config)
            finally:
                _stop_heartbeat(hb)
    logger.error(
        "_invoke_code_writer: syntax errors persist after %d attempts (job %s) — letting code_tester catch it",
        max_tries, job_id,
    )


def _contract_fix_message(
    slug: str, input_mode: str, violation: str, template_path: str
) -> str:
    """L1 fix instruction. Renders the env-gate snippet FROM THE SELECTED
    TEMPLATE (two canonical gate shapes are live — playwright's
    `global PRODUCT_LISTING_URL` vs the http_navigation family's
    `args.listing_url = _env_listing; args.fresh_discovery = True` — and a
    wrong-shape instruction produces a Frankenstein gate; critique v1 vector 2).
    """
    # [wave-25e E6c] Mode-agnostic phrasing: under a FULL embed everything
    # genuinely is in the prompt; under a BOUNDED embed the head carries the
    # imports/constants and the tail the argparse — and the redirection
    # stays truthful instead of claiming a full view that no longer exists.
    # Never name the templates directory: the writer container has no repo.
    gate_hint = (
        "re-add the env-var gate in the shape YOUR template's main() uses "
        "(the template's shape — imports, constants, argparse surface — is "
        "in your system prompt; if the exact region is elided, re-read that "
        "window with `read_file(line=)` on the workspace draft) — do NOT "
        "invent a different shape"
    )
    if template_path and os.path.isfile(template_path):
        try:
            with open(template_path, errors="ignore") as _tf:
                _tsrc = _tf.read()
            if "global PRODUCT_LISTING_URL" in _tsrc:
                gate_hint = (
                    "re-add the gate exactly as your template (playwright "
                    "family) does: `_env_listing = os.environ.get("
                    '"SCRAPER_LISTING_URL", "").strip()` then '
                    "`if _env_listing or args.fresh_discovery or "
                    "args.listing_url:` with the `global PRODUCT_LISTING_URL` "
                    "assignment inside"
                )
            elif "_env_listing" in _tsrc:
                gate_hint = (
                    "re-add the gate exactly as your template (http_navigation "
                    "family) does: `_env_listing = os.environ.get("
                    '"SCRAPER_LISTING_URL", "").strip()` then '
                    "`if _env_listing: args.listing_url = _env_listing; "
                    "args.fresh_discovery = True`"
                )
        except OSError:
            pass
    return (
        f"Your `workspace/{slug}/scraper_draft.py` VIOLATES the execution CLI "
        f"contract for this {input_mode} job.\n\n"
        f"{violation}\n\n"
        "How to fix — a SMALL targeted edit with `edit_file` (do NOT rewrite "
        "the scraper):\n"
        "1. In main()'s argparse, add the missing flag declarations VERBATIM "
        "from the argparse surface in your system prompt (e.g. "
        '`parser.add_argument("--listing-url", type=str, default=None, ...)` '
        'and `parser.add_argument("--fresh-discovery", action="store_true", '
        "...)`).\n"
        "2. Wire discovery: " + gate_hint + ".\n"
        "3. The flags must be CONSUMED (feed the discovery branch), not just "
        "declared.\n"
        "Change nothing else. Keep the file syntactically valid."
    )


def _enforce_cli_contract(
    agent, state: ScrapeState, config: RunnableConfig, job_id: int, slug: str,
    max_tries: int = 2,
) -> None:
    """L1: bounce CLI-contract violations back into this agent loop.

    Same bounded single-HumanMessage pattern as _fix_scraper_syntax (fresh
    invoke — no context accumulation; NOT the reverted rescrape-routing class).
    On persistent violation, fall through — L2 (code_tester force-FAIL) is the
    load-bearing gate and will catch it deterministically.
    """
    from langchain_core.messages import HumanMessage

    try:
        from .nodes.run_execution import cli_contract_violation
    except Exception as exc:
        logger.warning("_enforce_cli_contract: import failed: %s", exc)
        return

    input_mode = (state.get("input_mode") or "").strip()
    if input_mode not in ("navigation", "list_page", "search_term"):
        return  # url_list: no discovery contract
    strategy = ""
    _sa = state.get("scraper_analysis")
    if isinstance(_sa, dict):
        strategy = (_sa.get("strategy") or "").strip()

    scraper_path = os.path.join(
        _get_project_root(), "workspace", slug, "scraper_draft.py"
    )
    for attempt in range(max_tries):
        violation = cli_contract_violation(scraper_path, input_mode, strategy)
        if violation is None:
            if attempt > 0:
                logger.info(
                    "_invoke_code_writer: CLI contract fixed after %d attempt(s) (job %s)",
                    attempt, job_id,
                )
            return
        logger.warning(
            "_invoke_code_writer: CLI contract violation (attempt %d/%d, job %s): %s",
            attempt + 1, max_tries, job_id, violation[:300],
        )
        template_path = os.path.join(
            _get_project_root(), _select_template_file(state)
        )
        fix_msg = [HumanMessage(content=_contract_fix_message(
            slug, input_mode, violation, template_path
        ))]
        hb = _start_heartbeat(job_id, "code-writer")
        try:
            result = _invoke_agent_with_timeout(
                agent, fix_msg, _agent_config(config, "code_writer"),
                "code_writer", job_id,
            )
            _persist_agent_logs(state, result, "code-writer", config)
        finally:
            _stop_heartbeat(hb)
        # re-check at loop top; a syntax break from the edit is handled by the
        # NEXT cycle's _fix_scraper_syntax (checker returns None on unparseable).
    logger.error(
        "_invoke_code_writer: CLI contract still violated after %d attempts "
        "(job %s) — code_tester L2 gate will force-FAIL",
        max_tries, job_id,
    )




def _select_template_file(state: ScrapeState) -> str:
    """Thin alias → :mod:`agents.template_selector` (T3.2 single authority).

    The mapping MOVED OUT of graph.py so ``build_code_writer_message``'s
    template-hint can call the SAME function instead of its own
    mechanism-first re-derivation (the two authorities used to disagree for
    api/ssr_div_list/requests strategies).
    """
    from .template_selector import select_template_file

    return select_template_file(state)


def _noop_should_escalate(
    noop_cycles: int, test_retry_count: int, step_death: bool = False
) -> bool:
    """[A2/job-73 RC2] Should the no-op-fix gate escalate right now?

    A byte-identical draft escalates on the SECOND consecutive no-op. But
    with the main retry budget exhausted (``test_retry_count >=
    MAX_TEST_RETRIES``) there is no later round to absorb the waste — the
    first no-op escalates too, so the final round is never spent re-testing
    identical code (job 73: a read-only writer round burned the last test;
    the verdict could not have changed, the round was simply lost).
    """
    if noop_cycles <= 0:
        return False
    # [W26-5/prod-418] The writer died on langgraph's step budget AND the
    # draft is byte-identical to the tested version — the next tester cycle
    # re-tests identical code (A2's own "verdict stands" logic) against a
    # writer that will hit the same wall. Escalate on the FIRST such cycle.
    if step_death:
        return True
    if noop_cycles >= 2:
        return True
    return test_retry_count >= MAX_TEST_RETRIES


def _next_strategy_rung(cur: str, tried: set, input_mode: str = "") -> str:
    """[wave-57] The next UNTRIED strategy rung after ``cur`` (never
    internal_api; [wave-67 S3] never http_navigation for url_list), or ""
    when none exists. Read-only — used to NAME the axis in the writer
    directive; the rung itself is spent by scraper_analyzer's
    ``_escalate_strategy`` off ``strategies_tried``."""
    _skip_nav = input_mode.strip().lower() == "url_list"
    if cur not in _STRATEGY_ESCALATION:
        return ""
    for nxt in _STRATEGY_ESCALATION[
        _STRATEGY_ESCALATION.index(cur) + 1:
    ]:
        if nxt == "internal_api":
            continue
        if _skip_nav and nxt == "http_navigation":
            continue
        if nxt not in tried:
            return nxt
    return ""


def _writer_axis_directive(next_strategy: str = "", tier: str = "") -> str:
    """[wave-57 class 2] The strategy-axis directive the pivot rides on.

    Writer-visible through the declared ``feedback_for_writer`` channel
    (wave-56b): the axis changed for the next cycle and the writer must
    write the NEW strategy's template fresh — re-reading the old draft is
    the exact failure the pivot exists to escape (jomashop 597: 66 reads,
    0 edits, then death with zero axis attempts)."""
    if tier:
        _axis = f"the proxy TIER was raised to {tier}"
    elif next_strategy:
        _axis = f"the strategy changed to {next_strategy}"
    else:
        _axis = "the strategy axis changed"
    return (
        f"[STRATEGY AXIS PIVOT] {_axis} for the next cycle. Write the draft "
        "for the NEW strategy from its template file as a fresh "
        "implementation. Do NOT re-read the previous draft and do NOT "
        "reproduce it — a byte-identical regeneration after failed tests is "
        "the failure this pivot exists to escape."
    )


def _archive_dead_strategy_draft(state: ScrapeState, strategy: str) -> str:
    """[wave-57 r3] Rotate the dead strategy's draft out of the workspace.

    Guardian flag 1 (jobs 603/606): after an axis escape the writer kept
    producing BYTE-IDENTICAL drafts — the fresh template rode the system
    prompt, but the dead strategy's ``scraper_draft.py`` still sat in the
    workspace, and the edit-over-write lane, the draft-finisher lane and
    plain read_file habit all pulled the writer back into "finishing" it.
    An axis change therefore rotates the draft aside first: the pivoted
    cycle starts from a clean slate and "finish the existing scraper" is
    not an available move. Best-effort — any failure loses only the chore,
    never the escape. Returns the archive path ("" when nothing moved).
    """
    try:
        slug = str(state.get("site_slug") or "").strip()
        if not slug:
            return ""
        draft = os.path.join(
            _get_project_root(), "workspace", slug, "scraper_draft.py"
        )
        if not os.path.isfile(draft):
            return ""
        base = f"scraper_draft-{strategy}-dead"
        dest = os.path.join(os.path.dirname(draft), f"{base}.py")
        _n = 0
        while os.path.exists(dest):
            _n += 1
            dest = os.path.join(os.path.dirname(draft), f"{base}-{_n}.py")
        os.replace(draft, dest)
        return dest
    except Exception:
        return ""


def _strategy_axis_escape(state: ScrapeState, update: dict) -> dict | None:
    """[wave-57] The strike-agnostic axis-escape body shared by the strike-1
    bounce and the terminal-arm pivot: record the current strategy as tried
    and let scraper_analyzer spend the next rung; when the strategy ladder
    is exhausted (or the current rung is already burnt), spend the TIER axis
    once. Returns the bounce update dict, or None when no axis experiment
    remains. Deliberately does NOT touch ``writer_axis_pivot_count`` — that
    ledger belongs to the terminal-arm pivot only, so the strike-1 ladder
    keeps its full length."""
    try:
        _analysis = dict(state.get("scraper_analysis") or {})
        cur = str(_analysis.get("strategy") or "").strip()
        if cur not in _STRATEGY_ESCALATION:
            # Unknown/tier-suffixed tokens must not "escalate" — with idx=-1
            # the ladder would DOWN-grade to http_requests, manufacturing a
            # doomed rung.
            return None
        all_tried = {
            (t.get("strategy") if isinstance(t, dict) else t)
            for t in (state.get("strategies_tried") or [])
        }
        # [wave-56b F2b] Was THIS rung already given its chance before the
        # no-op strike (restored/pre-populated history — the live 580 shape:
        # history walked http_requests -> http_navigation, strike 1 no-op'd
        # on the current rung and fell through)? A fresh rung climbs the
        # strategy ladder; a burnt one must not re-test identical bytes.
        _rung_already_tried = cur in all_tried
        all_tried.add(cur)  # the no-op strike IS this strategy's failed cycle
        _esc, goto = _escalate_strategy(
            dict(_analysis), all_tried,
            input_mode=str(state.get("input_mode") or ""),
        )
        _next = _next_strategy_rung(
            cur, all_tried - {cur}, input_mode=str(state.get("input_mode") or "")
        )
        if goto or _rung_already_tried:
            # [wave-56b F2b] Strategy axis exhausted at strike 1 — the top
            # rung (playwright always gotos: internal_api is skipped) or the
            # current rung is already burnt. Before strike 2 owns the exit,
            # spend the TIER axis once: the same strategy at the next
            # configured proxy tier is a genuinely different experiment;
            # re-testing identical bytes is not.
            if cur != "internal_api":
                _tier_esc = _escalate_tier_axis(dict(_analysis))
                if _tier_esc is not None:
                    _prev_tier = str(_analysis.get("proxy_tier") or "none") or "none"
                    _new_tier = str(_tier_esc.get("proxy_tier") or "")
                    _out = {
                        "scraper_analysis": _tier_esc,
                        "strategies_tried": [{
                            "strategy": cur,
                            "reason": (
                                "no-op fix loop: strategy ladder exhausted "
                                f"for {cur} — climbing proxy tier "
                                f"{_prev_tier} -> {_new_tier} "
                                "instead of re-testing identical bytes"
                            ),
                        }],
                        "feedback_for_writer": _writer_axis_directive(
                            tier=_new_tier
                        ),
                    }
                    # [wave-57 r3] the dead draft leaves the workspace with
                    # the dead strategy — the pivoted cycle cannot "finish"
                    # it (guardian flag 1: 603/606 byte-identical across the
                    # strategy switch).
                    _rotated = _archive_dead_strategy_draft(state, cur)
                    if _rotated:
                        _log_event_row(
                            state.get("job_id"), "code_writer",
                            "[DEAD-DRAFT-ROTATED] axis change rotated the "
                            f"{cur} draft to {os.path.basename(_rotated)} — "
                            "the next cycle writes the new axis fresh",
                        )
                    return _out
            return None  # tier axis spent/exhausted too — strike 2 owns the exit
        _out = {
            "strategies_tried": [{
                "strategy": cur,
                "reason": (
                    "no-op fix loop: writer could not repair within this "
                    "strategy (draft unchanged after failed tests)"
                ),
            }],
            "feedback_for_writer": _writer_axis_directive(next_strategy=_next),
        }
        _rotated = _archive_dead_strategy_draft(state, cur)
        if _rotated:
            _log_event_row(
                state.get("job_id"), "code_writer",
                "[DEAD-DRAFT-ROTATED] axis change rotated the "
                f"{cur} draft to {os.path.basename(_rotated)} — "
                "the next cycle writes the new strategy fresh",
            )
        return _out
    except Exception:
        return None


def _noop_strike1_ladder_bounce(state: ScrapeState, update: dict) -> dict | None:
    """[wave-56 F2] Should no-op strike 1 spend a strategy-ladder rung?

    The A2 gate detects a byte-identical draft honestly — and then re-tested
    the identical bytes once (strike 1 fell through to code_tester) before
    escalating on strike 2. Five of the 2026-10-09 batch's seven writer
    deaths (570-576) ended exactly there, with the deterministic ladder one
    bounce away and unreachable. On strike 1 (budget remaining —
    _noop_should_escalate already claimed the exhausted-budget and step-death
    cases), record the current strategy as tried (the no-op IS this
    strategy's fix-loop death — it never entered ``strategies_tried`` because
    ``classify_test_failure`` ranks the tester's ``target=scraper`` diagnosis
    above the blocked arms) and let the caller bounce to scraper_analyzer:
    ``_escalate_strategy`` spends the next rung, or its exhausted arm routes
    out honestly. None = keep the legacy fall-through.

    [wave-57] The bounce now carries the writer-visible strategy-axis
    directive (``feedback_for_writer``), and the shared escape body it calls
    never touches ``writer_axis_pivot_count`` — the strike-1 ladder must
    keep its full length; only the terminal-arm pivot spends that ledger.
    """
    try:
        if int(update.get("noop_fix_cycles") or 0) != 1:
            return None
    except Exception:
        return None
    return _strategy_axis_escape(state, update)


def _writer_axis_pivot(state: ScrapeState, update: dict) -> dict | None:
    """[wave-57 class 2] The terminal arm's last-chance axis spend.

    jomashop 597 died "identical draft twice" with ZERO strategy-axis
    attempts: the read-spiral abort arm force-set ``noop_fix_cycles=2`` and
    the terminal return fired before the strike-1 bounce was reachable. The
    identical-draft death must spend ONE axis pivot first — a different
    strategy/template (or proxy tier) is a genuinely different experiment;
    dying without trying one is a wasted proven-passer. Bounded: at most one
    pivot per job (``writer_axis_pivot_count``); a pivot is refused when no
    axis experiment remains (ladder + tier exhausted, or an unknown strategy
    token no rung can be derived from)."""
    try:
        if int(state.get("writer_axis_pivot_count") or 0):
            return None
    except Exception:
        return None
    _out = _strategy_axis_escape(state, update)
    if _out is None:
        return None
    _out["writer_axis_pivot_count"] = 1
    return _out


def _derive_repair_policy(
    *,
    w24_fix: bool,
    eow_active: bool,
    remediation: object,
    triage_patch: bool = False,
    feedback_for_writer: str = "",
) -> str:
    """[wave-70 D1] Deterministic repair-policy gate, derived ONCE per writer
    invocation, BEFORE the message build (the tail builder consumes it via the
    state-merge — it runs before the ContextVar stamps exist).

    "patch" only on the full shape: fix cycle + edit-over-write base (same
    template, parseable draft on disk) + tester remediation targeting
    mapping/scraper. EVERYTHING else — first drafts, template changes,
    unparseable drafts, strategy targets, missing remediation — is "legacy",
    which means byte-identical wave-24 behavior (non-fix windows arm nothing;
    first-draft windows keep zero guard). Note the strategy branch is
    defensive only — strategy-target
    cycles pivot before the writer via refine-fix.

    [wave-81] ``triage_patch`` (lane-3 surgical patch): the restored
    production scraper IS the edit base even though ``eow_active`` is False
    on a rerun's first window (``last_writer_template`` is empty), so the
    triage stamp + a patch-shaped signal — a tester remediation targeting
    mapping/scraper, or tester feedback_for_writer alone (instruction-only
    reruns produce no remediation dict) — arms "patch" without the
    same-template fingerprint a rerun cannot have. ``triage_patch``
    defaults False: every non-lane-3 caller stays byte-identical.
    """
    target = ""
    if isinstance(remediation, dict):
        target = str(remediation.get("target") or "").strip().lower()
    if not (w24_fix and eow_active):
        if triage_patch and (
            target in ("mapping", "scraper") or feedback_for_writer.strip()
        ):
            return "patch"
        return "legacy"
    return "patch" if target in ("mapping", "scraper") else "legacy"


def _repair_usage_sums(messages) -> tuple[int, int]:
    """[wave-70 D5] (tokens_in, tokens_out) summed across the invocation's
    message transcript. [MODEL] rows are per-window summaries emitted by the
    LLM layer; per-window CALL/usage aggregation for the [REPAIR] row is new
    plumbing — usage_metadata lives on AIMessages (wave-69 P0b fixed the
    streaming capture that feeds it)."""
    tok_in = tok_out = 0
    for message in messages or []:
        usage = getattr(message, "usage_metadata", None)
        if not isinstance(usage, dict):
            continue
        tok_in += int(usage.get("input_tokens") or 0)
        tok_out += int(usage.get("output_tokens") or 0)
    return tok_in, tok_out


def _emit_repair_telemetry(
    state: ScrapeState,
    policy: str,
    pre_bytes: bytes | None,
    messages,
) -> None:
    """[wave-70 D5] One [REPAIR] SessionLog row per fix-cycle writer window:
    cycle, policy, LLM call count, token sums, draft diff size, prior verdict.
    The 1645 RCA was only possible because wave-69's [MODEL] rows landed in
    SessionLog; repair-window economics deserve the same first-class row.
    Telemetry must NEVER break the node — every failure is swallowed."""
    try:
        job_id = (state or {}).get("job_id")
        if not job_id:
            return
        slug = (state or {}).get("site_slug") or ""
        draft_path = os.path.join(
            _get_project_root(), "workspace", slug, "scraper_draft.py"
        )
        try:
            with open(draft_path, "rb") as fh:
                post_bytes = fh.read()
        except OSError:
            post_bytes = b""
        pre_text = (pre_bytes or b"").decode("utf-8", "replace")
        post_text = post_bytes.decode("utf-8", "replace")
        added = removed = 0
        if pre_text != post_text:
            diff = difflib.unified_diff(
                pre_text.splitlines(), post_text.splitlines(), lineterm=""
            )
            for line in diff:
                if line.startswith("+") and not line.startswith("+++"):
                    added += 1
                elif line.startswith("-") and not line.startswith("---"):
                    removed += 1
        tok_in, tok_out = _repair_usage_sums(messages)
        calls = sum(
            1 for m in messages or [] if getattr(m, "type", "") == "ai"
        )
        tr = state.get("test_report") or {}
        verdict_in = tr.get("confidence") if isinstance(tr, dict) else None
        _log_event_row(
            job_id,
            "code-writer",
            "[REPAIR] cycle={cycle} policy={policy} calls={calls} "
            "in={tok_in} out={tok_out} diff_lines=+{added}/-{removed} "
            "verdict_in={verdict_in}".format(
                cycle=state.get("test_retry_count", 0),
                policy=policy,
                calls=calls,
                tok_in=tok_in,
                tok_out=tok_out,
                added=added,
                removed=removed,
                verdict_in=verdict_in,
            ),
        )
    except Exception:
        pass


def _writer_hit_step_budget(result) -> bool:
    """[wave-25 W25-c] True when the writer invocation ended on langgraph's
    remaining_steps exhaustion — the prebuilt loop replies "Sorry, need more
    steps to process this request." as a NORMAL final message (no exception),
    which is why no error counter saw these deaths. Best-effort: any shape
    that is not a message list is simply not a death."""
    try:
        messages = (result or {}).get("messages") or []
        for message in reversed(messages):
            content = getattr(message, "content", None)
            if isinstance(content, str) and "need more steps" in content.lower():
                return True
    except Exception:
        return False
    return False


def _log_bloat_tripwire(job_id: int, state: ScrapeState, draft_path: str) -> bool:
    """[wave-32 D4] Negative-progress tripwire — LOG-ONLY.

    A fix cycle under a FAIL verdict that grew the draft >10% over the last
    TESTED size while no field passes verification is bloat, not progress
    (587: 107→124KB across remap cycles). Emits one SessionLog
    ``[DRAFT-BLOAT]`` row so growth-without-convergence becomes visible on
    real jobs; escalation is a follow-up once the row exists in the wild.
    Returns True when the row fired (unit-test seam)."""
    try:
        _tr = state.get("test_report")
        if not isinstance(_tr, dict) or not _tr.get("remediation"):
            return False
        if str(_tr.get("overall_assessment") or "").strip().upper() != "FAIL":
            return False
        _prev = int(state.get("last_tested_draft_bytes") or 0)
        if _prev <= 0 or not os.path.isfile(draft_path):
            return False
        _now = os.path.getsize(draft_path)
        if _now <= _prev * 1.1:
            return False
        _fv = _tr.get("field_verification") or {}
        _any_pass = any(
            str((v or {}).get("tested") or "").strip().lower()
            in ("pass", "passed", "ok", "success")
            for v in _fv.values()
            if isinstance(v, dict)
        )
        if _any_pass:
            return False
        _pct = (_now * 100 // _prev) - 100
        _log_event_row(
            job_id, "code_writer",
            f"[DRAFT-BLOAT] fix cycle grew the draft {_prev} → {_now} bytes "
            f"(+{_pct}%) under a FAIL verdict with no field passing "
            f"verification — negative progress, not convergence",
        )
        return True
    except Exception as _bloat_exc:
        logger.warning("_log_bloat_tripwire failed: %s", _bloat_exc)
        return False


_PRESEED_MARK = "[FAILURE-REGION]"
_PRESEED_DISCOVERY_NAMES = ("_extract_item_links", "_get_next_page_url")


def _failure_region_block(state: ScrapeState, draft_path: str) -> str:
    """[wave-25e E5] Deterministic failure-targeted draft region for the
    writer pre-seed — no LLM call, empty string when nothing qualifies.

    Triggers (the REAL remediation vocabulary; route_after_testing selects
    between ``mapping`` and ``strategy``, subagents reads ``scraper``):
    - ``target == "mapping"`` with ``fields`` → the function(s) whose body
      mentions a failed field name, plus the ALL-CAPS constants they
      reference (EXTRACT_*-class or whose value mentions the field);
    - ``target == "scraper"`` with crash text → [wave-56 F1] the function(s)
      named in the traceback's own frames (the decline was wrong for this
      class: a traceback crash NAMES its region — "the whole file" held only
      for transport walls, which carry no traceback);
    - ``target == "strategy"``, or a ``discovery_coverage`` dict in the test
      report (the key code_tester actually copies from scraper output) → the
      ``discover_*`` / ``_extract_item_links`` / ``_get_next_page_url``
      functions plus ``main()``'s CLI surface.

    Capped at ``CODE_WRITER_PRESEED_MAX_CHARS`` (0 disables). Unparseable or
    missing draft → "" (an unsupported state never raises here).
    """
    import ast as _ast

    try:
        from django.conf import settings as _settings

        cap = int(getattr(_settings, "CODE_WRITER_PRESEED_MAX_CHARS", 12_000) or 0)
    except Exception:
        cap = 12_000
    if cap <= 0:
        return ""
    tr = state.get("test_report")
    if not isinstance(tr, dict):
        return ""
    rem = tr.get("remediation")
    rem = rem if isinstance(rem, dict) else {}
    target = str(rem.get("target") or "").strip()
    fields = [str(f).strip() for f in (rem.get("fields") or []) if str(f).strip()]
    _crash_txt = str(tr.get("crash_error") or "")
    if not _crash_txt and isinstance(tr.get("script_checks"), dict):
        _crash_txt = str(
            tr["script_checks"].get("crash_error")
            or tr["script_checks"].get("error_message")
            or ""
        )
    if target == "mapping" and fields:
        arm = "mapping"
    elif target == "scraper" and _crash_txt:
        # [wave-56 F1] The most common crash class is no longer declined.
        # No crash text (a pure transport wall / harness kill) still is.
        arm = "crash"
    elif target == "strategy" or isinstance(tr.get("discovery_coverage"), dict):
        arm = "discovery"
    else:
        return ""
    try:
        with open(draft_path, encoding="utf-8", errors="replace") as _fh:
            code = _fh.read()
        tree = _ast.parse(code)
    except Exception:
        return ""

    def _seg(node) -> str:
        try:
            return _ast.get_source_segment(code, node) or ""
        except Exception:
            return ""

    selected: list[tuple[str, str]] = []  # (label, segment)
    if arm == "mapping":
        want = list(fields)
        consts: set[str] = set()
        for node in tree.body:
            if not isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                continue
            seg = _seg(node)
            if any(f in seg for f in want):
                selected.append((
                    f"{node.name} (lines {node.lineno}-{node.end_lineno}) — "
                    f"failed fields: {', '.join(want)}",
                    seg,
                ))
                for n in _ast.walk(node):
                    if isinstance(n, _ast.Name) and n.id.isupper():
                        consts.add(n.id)
        for node in tree.body:
            if not isinstance(node, (_ast.Assign, _ast.AnnAssign)):
                continue
            tgts = node.targets if isinstance(node, _ast.Assign) else [node.target]
            seg = _seg(node)
            for t in tgts:
                if not (isinstance(t, _ast.Name) and t.id in consts):
                    continue
                if t.id.startswith("EXTRACT_") or any(f in seg for f in want):
                    selected.append((f"{t.id} (lines {node.lineno}-{getattr(node, 'end_lineno', node.lineno)})", seg))
    elif arm == "crash":
        # [wave-56 F1] Functions named in the traceback's own frames. Frames
        # from other files (stdlib, harness) name functions the draft does
        # not define — they simply match nothing here.
        want_fns = {
            m
            for m in re.findall(r'File "[^"]+", line \d+, in (\w+)', _crash_txt)
            if m and m != "<module>"
        }
        for node in tree.body:
            if (
                isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef))
                and node.name in want_fns
            ):
                selected.append((
                    f"{node.name} (lines {node.lineno}-{node.end_lineno}) — "
                    "named in the crash traceback",
                    _seg(node),
                ))
    else:  # discovery
        for node in tree.body:
            if not isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("discover_") or node.name in _PRESEED_DISCOVERY_NAMES:
                selected.append((f"{node.name} (lines {node.lineno}-{node.end_lineno})", _seg(node)))
            elif node.name == "main":
                selected.append((
                    f"main() argparse/CLI surface (lines {node.lineno}-{node.end_lineno})",
                    _seg(node),
                ))
    if not selected:
        return ""
    slug = str(state.get("site_slug") or "<site_slug>")
    header = (
        f"{_PRESEED_MARK} The failing logic lives in these region(s) of "
        f"workspace/{slug}/scraper_draft.py — read_file(path, line=N) the "
        "window before editing:\n"
    )
    parts: list[str] = [header]
    used = len(header)
    for label, seg in selected:
        prefix = f"- {label}\n```python\n"
        suffix = "\n```\n"
        allowance = cap - used - len(prefix) - len(suffix) - 120
        if allowance <= 200:
            parts.append(
                f"- (further regions omitted — pre-seed cap {cap:,} chars)\n"
            )
            break
        if len(seg) <= allowance:
            parts.append(prefix + seg + suffix)
            used += len(prefix) + len(seg) + len(suffix)
        else:
            parts.append(
                prefix + seg[:allowance]
                + "\n… (region truncated to fit the pre-seed cap)\n" + suffix
            )
            used += cap  # conservative — loop ends next iteration anyway
    return "".join(parts)


def _preseed_failure_region(
    state: ScrapeState, messages: list, draft_path: str
) -> list:
    """[wave-25e E5] Splice the failure-targeted region INTO the seed
    (``messages[0]``) — the truncation-exempt per-cycle task spec.

    An appended trailing message would read as a stray instruction after the
    final tool result and would be re-added on every retry construction of
    the same state; a marker-guarded splice into the seed is idempotent.
    Constructs a NEW message object (state's messages are shared across
    retry constructions — never mutated in place). Never raises.
    """
    try:
        if not messages:
            return messages
        first = messages[0]
        content = getattr(first, "content", "")
        if not isinstance(content, str) or _PRESEED_MARK in content:
            return messages
        block = _failure_region_block(state, draft_path)
        if not block:
            return messages
        spliced = content.rstrip() + "\n\n" + block
        return [type(first)(content=spliced)] + list(messages[1:])
    except Exception:
        return messages


def _run_draft_finisher(
    state: ScrapeState,
    config: RunnableConfig,
    slug: str,
    job_id: Any,
    *,
    require_parses: bool = True,
    error_note: str = "",
) -> dict[str, Any] | None:
    """[wave-30 W30-2] One bounded FINISH invocation before an honest fail.

    Prod proof (job 569): the second 1800s wall-clock death landed 34s after
    the writer's LAST accepted edit — 9/9 remediation edits were on disk,
    ~300-600s short of self-validation — and the consecutive-death arm failed
    the job with that salvageable draft still untested.

    Caller guarantees the draft parses when ``require_parses`` (the arm sits
    behind the deterministic parse gate); re-verified defensively.
    [wave-59 C4] ``require_parses=False`` is the no-draft strike-2 REPAIR
    window: the on-disk draft is unparsable BY CONSTRUCTION — that is why
    the arm fired (623: ~1,045 lines of correct-shape scraper with one bad
    regex line) — so only a ≥200-line substance floor gates entry, the
    death's SyntaxError rides the seed via ``error_note``, and the
    post-invocation parse gate below still owns salvage. The seed carries
    the CURRENT on-disk draft as template_code plus the refreshed strategy
    and strategies_tried — 569's inv-2 edited an old-strategy draft because
    strategy switches never rotate the draft file. Outcome contract (all
    failure modes → None, the caller's honest cleanup; never raises):
    - healthy return + draft still parses → the result dict (salvage);
    - wall-clock death / BudgetRefused / empty return → None;
    - unparseable draft after the finisher → None.
    """
    try:
        from .draft_safety import draft_parses

        draft_path = os.path.join(
            _get_project_root(), "workspace", slug, "scraper_draft.py"
        )
        if require_parses:
            if not draft_parses(draft_path):
                return None
        else:
            # [wave-59 C4] Substance floor: an unparsable stub (a few dozen
            # lines) cannot plausibly be one edit from working — refuse it
            # the window. An absent file reads as 0 lines and refuses too.
            try:
                with open(draft_path, encoding="utf-8", errors="replace") as _sz:
                    if _sz.read().count("\n") < 200:
                        return None
            except Exception:
                return None
        with open(draft_path, encoding="utf-8", errors="replace") as _ff:
            _draft_text = _ff.read()

        # Refreshed strategy context: the deterministic analyzer may have
        # switched strategy AFTER this draft was written (569's exact shape).
        _sa = state.get("scraper_analysis") or {}
        _strategy = str(
            _sa.get("scraping_method") or _sa.get("strategy") or "unknown"
        )
        _tried = [
            str(_t) for _t in (_sa.get("strategies_tried") or []) if str(_t).strip()
        ]
        _tried_note = ", ".join(_tried) if _tried else "(none recorded)"
        _fb = str((state.get("test_report") or {}).get("feedback_for_writer") or "").strip()

        # [wave-32 D5] The finisher conditions on SIZE alone — it is
        # definitionally a post-death window with no EOW state to consult.
        # [wave-25e E1] classify_embed(eow_active=None) IS that golden.
        # Classify FIRST so the seed can be honest about what the embed
        # actually carries [wave-25e E4].
        from .draft_context import classify_embed

        _embed_mode = classify_embed(
            _draft_text, eow_active=None,
            full_max_chars=_embed_full_max_chars(),
        )
        if _embed_mode == "bounded":
            _base_clause = (
                f"- The draft is `workspace/{slug}/scraper_draft.py` (in "
                "your context as head+tail+map only — the middle is NOT "
                "included; re-read any region with read_file(line=) before "
                "editing it — edit it, do NOT rewrite from scratch).\n"
            )
        else:
            _base_clause = (
                f"- The draft is `workspace/{slug}/scraper_draft.py` (already "
                "in your context as the base — edit it, do NOT rewrite from "
                "scratch).\n"
            )
        # [wave-59 C4] Repair-window seed: the death's exact SyntaxError must
        # ride the seed or the finisher re-diagnoses from scratch.
        _err_clause = (
            f"- The previous invocation died leaving the draft with this "
            f"SYNTAX ERROR: {error_note}\n"
            "  Fix THAT error first (read the exact line, correct it), then "
            "confirm the file parses.\n"
            if error_note
            else ""
        )
        seed = (
            "[DRAFT-FINISHER] You are FINISHING an existing scraper, not "
            "restarting. The previous invocation was cut off by its "
            "wall-clock budget while working on this draft.\n\n"
            + _base_clause
            + f"- CURRENT strategy per the deterministic analyzer: {_strategy}\n"
            f"- Strategies already tried and failed: {_tried_note}\n"
            "- The analyzer may have switched strategy after this draft was "
            "written — adapt the draft to the CURRENT strategy, or add a "
            "comment justifying why the draft's strategy is still the right "
            "one.\n"
            f"- Last tester feedback: {_fb or '(none)'}\n"
            + _err_clause
            + "\n"
            "Land the remaining edits, then run check_syntax and ONE sample "
            "run to confirm. Work efficiently — this is the final window."
        )
        agent = create_code_writer(
            site_slug=slug, template_code=_draft_text,
            embed_mode=_embed_mode,
            embed_kind="draft",
        )
        hb = _start_heartbeat(job_id, "code-writer-finisher")
        try:
            # Fixed window, NO activity extension: the job is already deep in
            # budget; a fresh stamp must not buy more time (plan W30-2).
            # [wave-66 F2a] reserve the tester floor out of the clamp — prod
            # 1419's finisher clamped to 447s and died mid-fix.
            result = _invoke_agent_with_timeout(
                agent,
                [{"role": "user", "content": seed}],
                _agent_config(config, "code_writer"),
                "code_writer",
                job_id,
                timeout=_env_int("WRITER_FINISH_TIMEOUT", 1800),
                allow_activity_extension=False,
                reserve_s=TESTER_WINDOW_FLOOR_S,
            )
        finally:
            _stop_heartbeat(hb)
        _persist_agent_logs(state, result, "code-writer", config)
        _log_writer_embed_row(agent, job_id)

        _res = result if isinstance(result, dict) else {}
        if _res.get("_error") or not _res.get("messages"):
            _log_event_row(
                job_id, "code_writer",
                f"[DRAFT-FINISHER] invocation did not complete "
                f"({str(_res.get('_error') or 'no messages')[:160]}) — "
                "proceeding to honest cleanup",
            )
            return None
        if not draft_parses(draft_path):
            _log_event_row(
                job_id, "code_writer",
                "[DRAFT-FINISHER] left an uncompilable draft — proceeding to "
                "honest cleanup",
            )
            return None

        _log_event_row(
            job_id, "code_writer",
            "[DRAFT-FINISHER] salvaged the mid-fix draft — handing it to the "
            "normal test ladder",
        )
        # Snapshot like the main path: promotion happens at cleanup, which a
        # wedged run never reaches; setup_workspace resumes from this key.
        try:
            import src.artifacts as _art

            _art.write(
                _art.scrapers_key(slug, "jobs", f"scraper-draft-{job_id}.py"),
                open(draft_path, "rb").read(),
            )
            # [wave-32 D3] The finisher already re-verified the draft parses
            # above — record the freeze twin alongside the main snapshot.
            from .draft_safety import freeze_good_draft

            freeze_good_draft(_get_project_root(), slug, job_id)
        except Exception as _snap_exc:
            logger.warning(
                "_run_draft_finisher: draft FM snapshot failed (job %s): %s",
                job_id, _snap_exc,
            )
        return result
    except Exception as _exc:
        logger.warning(
            "_run_draft_finisher: finisher aborted (job %s): %s", job_id, _exc
        )
        return None


def _run_writer_progress_escalation(
    state: ScrapeState, config: RunnableConfig, slug: str, job_id: Any, window: int
) -> dict[str, Any] | None:
    """[wave-40 T12] Spend the ONE escalation window (same shape as the W30-2
    finisher: one bounded invocation, no activity extension, all failure modes
    → None so the caller's abort path still runs).

    Caller has already gated on verifiable progress and clamped ``window``
    through ``_effective_timeout``; the draft is parseable by construction
    (the arm sits behind the deterministic parse gate), re-verified
    defensively. The seed hands the writer its OWN converging draft back with
    an explicit "no second window" framing — the point is to let a converging
    run LAND (765), not to open a new strategy.
    """
    try:
        from .draft_safety import draft_parses

        draft_path = os.path.join(
            _get_project_root(), "workspace", slug, "scraper_draft.py"
        )
        if not draft_parses(draft_path):
            return None
        with open(draft_path, encoding="utf-8", errors="replace") as _wpe_fh:
            _draft_text = _wpe_fh.read()

        # [wave-32 D5 / wave-25e E1] Same embed discipline as the finisher: a
        # post-death window has no EOW state to consult, so classify on size.
        from .draft_context import classify_embed

        _embed_mode = classify_embed(
            _draft_text, eow_active=None,
            full_max_chars=_embed_full_max_chars(),
        )
        if _embed_mode == "bounded":
            _base_clause = (
                f"- The draft is `workspace/{slug}/scraper_draft.py` (in "
                "your context as head+tail+map only — the middle is NOT "
                "included; re-read any region with read_file(line=) before "
                "editing it — edit it, do NOT rewrite from scratch).\n"
            )
        else:
            _base_clause = (
                f"- The draft is `workspace/{slug}/scraper_draft.py` (already "
                "in your context as the base — edit it, do NOT rewrite from "
                "scratch).\n"
            )
        seed = (
            "[WRITER-PROGRESS-ESCALATION] The previous invocation was cut off "
            "by its wall-clock budget while the run was still CONVERGING (the "
            "tester had verified this draft's extraction). You have ONE "
            "additional window — it is clamped to the job's remaining budget "
            "and there will NOT be another.\n\n"
            + _base_clause
            + "- Keep the current approach: land the remaining edits, run "
            "check_syntax, then ONE sample run to confirm.\n"
            "- Do not restart from scratch and do not switch strategy — the "
            "draft was converging.\n"
        )
        agent = create_code_writer(
            site_slug=slug, template_code=_draft_text,
            embed_mode=_embed_mode,
            embed_kind="draft",
        )
        hb = _start_heartbeat(job_id, "code-writer-escalation")
        try:
            # Hard-bounded: the window was already clamped to the remaining
            # budget, so no activity extension may quietly buy past it.
            # [wave-66 F2a] the clamp reserves the tester's floor.
            result = _invoke_agent_with_timeout(
                agent,
                [{"role": "user", "content": seed}],
                _agent_config(config, "code_writer"),
                "code_writer",
                job_id,
                timeout=int(window),
                allow_activity_extension=False,
                reserve_s=TESTER_WINDOW_FLOOR_S,
            )
        finally:
            _stop_heartbeat(hb)
        # [wave-66 F2b] Parse-only salvage, decided AHEAD of any logging: a
        # draft that PARSES after the window is salvaged (FM snapshot +
        # freeze) even when the invocation died mid-flight or a persist/log
        # call raises — the abort arms must never treat a good draft as a
        # failed window. The ENTRY gate above (refuse to spend the window on
        # an already-broken draft) is unchanged.
        _res = result if isinstance(result, dict) else {}
        _post_parse = draft_parses(draft_path)

        def _safe_log(msg: str) -> None:
            # Telemetry must never route the job: a raising row write is a
            # warning, not a salvage-killer.
            try:
                _log_event_row(job_id, "code_writer", msg)
            except Exception as _row_exc:
                logger.warning(
                    "_run_writer_progress_escalation: event row failed "
                    "(job %s): %s", job_id, _row_exc,
                )

        try:
            _persist_agent_logs(state, result, "code-writer", config)
            _log_writer_embed_row(agent, job_id)
        except Exception as _log_exc:
            logger.warning(
                "_run_writer_progress_escalation: post-window logging failed "
                "(job %s): %s", job_id, _log_exc,
            )
        if not _post_parse:
            if _res.get("_error") or not _res.get("messages"):
                _safe_log(
                    f"[WRITER-PROGRESS-ESCALATION] the extra window did not "
                    f"complete ({str(_res.get('_error') or 'no messages')[:160]}) "
                    "— the abort path proceeds"
                )
            else:
                _safe_log(
                    "[WRITER-PROGRESS-ESCALATION] left an uncompilable draft — "
                    "the abort path proceeds"
                )
            return None
        if _res.get("_error") or not _res.get("messages"):
            _safe_log(
                "[WRITER-PROGRESS-ESCALATION] the window did not complete but "
                "the on-disk draft parses — salvaging it to the test ladder"
            )
        else:
            _safe_log(
                "[WRITER-PROGRESS-ESCALATION] the extra window produced a "
                "parseable draft — resuming the normal test ladder"
            )
        # Snapshot like the main path and the finisher: promotion happens at
        # cleanup, which a wedged run never reaches.
        try:
            import src.artifacts as _art

            _art.write(
                _art.scrapers_key(slug, "jobs", f"scraper-draft-{job_id}.py"),
                open(draft_path, "rb").read(),
            )
            from .draft_safety import freeze_good_draft

            freeze_good_draft(_get_project_root(), slug, job_id)
        except Exception as _snap_exc:
            logger.warning(
                "_run_writer_progress_escalation: draft FM snapshot failed "
                "(job %s): %s", job_id, _snap_exc,
            )
        return result
    except Exception as _exc:
        logger.warning(
            "_run_writer_progress_escalation: escalation aborted (job %s): %s",
            job_id, _exc,
        )
        # [wave-66 F2b] Even a raised helper must not discard a parseable
        # draft — re-verify and salvage through the snapshot before the
        # caller's abort path sees None.
        try:
            if draft_parses(draft_path):
                import src.artifacts as _art

                _art.write(
                    _art.scrapers_key(slug, "jobs", f"scraper-draft-{job_id}.py"),
                    open(draft_path, "rb").read(),
                )
                from .draft_safety import freeze_good_draft

                freeze_good_draft(_get_project_root(), slug, job_id)
                try:
                    _log_event_row(
                        job_id, "code_writer",
                        "[WRITER-PROGRESS-ESCALATION] aborted after the window "
                        "but the on-disk draft parses — salvaged to the test "
                        "ladder",
                    )
                except Exception:
                    pass  # telemetry never un-salvages
                return {"messages": []}
        except Exception as _salv_exc:
            logger.warning(
                "_run_writer_progress_escalation: salvage-after-abort failed "
                "(job %s): %s", job_id, _salv_exc,
            )
        return None


def _writer_window_ended_without_final_answer(messages) -> bool:
    """True when the writer window ended with no closing assistant message.

    [wave-68 690 RCA] 690's window ended after 17 LLM calls with a tool
    result as the LAST transcript entry — the final LLM turn spent its whole
    output budget on reasoning and returned an empty message, and langgraph's
    react loop reads "no tool calls" as done. The invocation returns healthy
    (ok=1, no ``_error``, breakers correctly silent at 24 calls) and the
    half-edited draft went to the tester with nothing naming the shape.
    Healthy windows end with an assistant message (a text answer, or tool
    calls that still resolve).
    """
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if type(last).__name__ == "ToolMessage" or (
        isinstance(last, dict) and last.get("role") == "tool"
    ):
        return True  # the model never spoke after the last tool result
    tool_calls = getattr(last, "tool_calls", None)
    if tool_calls is None and isinstance(last, dict):
        tool_calls = last.get("tool_calls")
    if tool_calls:
        return False
    content = getattr(last, "content", None)
    if content is None and isinstance(last, dict):
        content = last.get("content")
    if isinstance(content, list):
        content = "".join(
            (part.get("text") or "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return not str(content or "").strip()


def _invoke_code_writer(state: ScrapeState, config: RunnableConfig) -> dict[str, Any]:
    job_id = state.get("job_id", 0)
    _notify_phase(job_id, "code_writer", "running")
    set_tool_context(dict(state), agent_name="code_writer")
    try:
        logger.info("_invoke_code_writer: starting (job %s)", job_id)
        update = {}
        # [job-83 woolworths] Belt for the parse_command null: a truthy
        # state test_report whose file is GONE is a stale report from a
        # previous run riding the graph checkpoint (resume paths can outrank
        # the update). Counting it burned a whole test cycle before the first
        # test ran.
        if state.get("test_report") and not os.path.isfile(
            os.path.join(
                _get_project_root(), "workspace",
                state.get("site_slug") or "", "test_report.json",
            )
        ):
            logger.warning(
                "_invoke_code_writer: test_report in state but no file on disk — "
                "stale report from a previous run, ignoring it (job %s)", job_id,
            )
            state = {**state, "test_report": None}
        # Count a test-retry whenever re-entering from route_after_testing with a
        # prior test_report (a real test failure). The test_retry_count budget
        # caps the regenerate-test loop (MAX_TEST_RETRIES).
        if state.get("test_report"):
            current_count = state.get("test_retry_count", 0)
            if current_count != FINAL_RETRY_SENTINEL:
                update["test_retry_count"] = current_count + 1
                logger.info(
                    "_invoke_code_writer: retry cycle %d (job %s)",
                    update["test_retry_count"],
                    job_id,
                )
                assert update["test_retry_count"] <= FINAL_RETRY_SENTINEL - 1, (
                    f"test_retry_count {update['test_retry_count']} exceeds "
                    f"MAX_TEST_RETRIES ({FINAL_RETRY_SENTINEL - 1})"
                )
            else:
                logger.info(
                    "_invoke_code_writer: FINAL retry cycle (job %s)",
                    job_id,
                )
        # [wave-22 B3] Remediation bookkeeping (the router may only route).
        # EVERY entry with a structural remediation records its fingerprint as
        # attempted — the router's grace arm fires only on fingerprints absent
        # from this list, so a repeat diagnosis (same structure, new prose)
        # never re-earns a cycle. And an entry with the GRACE signature
        # (exhausted budget + unseen fingerprint + allowance unspent) consumes
        # the job's ONE grace allowance — win or lose — so the cap holds even
        # if this invocation never lands a draft.
        try:
            from .nodes.route_after_testing import (
                _remediation_fingerprint as _rem_fp,
            )

            _b3_fp = _rem_fp(state.get("test_report"))
            if _b3_fp:
                _b3_seen = list(state.get("remediation_fps_seen") or [])
                if _b3_fp not in _b3_seen:
                    _b3_seen.append(_b3_fp)
                update["remediation_fps_seen"] = _b3_seen
                # [wave-72 Path B, P1-3] fingerprints cannot map back to
                # field names — ALSO ledger the remediation's target FIELDS
                # (the tester's declaration trigger reads this as the
                # one-honest-remap-shot evidence).
                _b3_rem = (state.get("test_report") or {}).get("remediation")
                if isinstance(_b3_rem, dict):
                    _b3_fields = []
                    if str(_b3_rem.get("field") or "").strip():
                        _b3_fields.append(str(_b3_rem["field"]).strip())
                    for _f in (_b3_rem.get("fields") or []):
                        if str(_f).strip() and str(_f).strip() not in _b3_fields:
                            _b3_fields.append(str(_f).strip())
                    if _b3_fields:
                        _b3_fseen = list(state.get("remediation_fields_seen") or [])
                        for _f in _b3_fields:
                            if _f not in _b3_fseen:
                                _b3_fseen.append(_f)
                        update["remediation_fields_seen"] = _b3_fseen
                _b3_count = state.get("test_retry_count", 0)
                _b3_exhausted = (
                    _b3_count != FINAL_RETRY_SENTINEL
                    and _b3_count >= MAX_TEST_RETRIES
                )
                if (
                    _b3_exhausted
                    and int(state.get("remediation_grace_used") or 0) < 1
                    and _b3_fp not in (state.get("remediation_fps_seen") or [])
                ):
                    update["remediation_grace_used"] = (
                        int(state.get("remediation_grace_used") or 0) + 1
                    )
                    logger.warning(
                        "_invoke_code_writer: remediation grace cycle "
                        "consumed (budget exhausted, never-attempted fix) — "
                        "allowance spent (job %s)", job_id,
                    )
        except Exception as _b3_exc:
            logger.debug("_invoke_code_writer: B3 bookkeeping failed: %s", _b3_exc)
        slug = state.get("site_slug", "")
        # Write sample URLs from nav_analysis to input_urls.json so the
        # scraper can use them in --sample mode (skip slow discovery).
        # Reads from STATE (navigation_synthesize merges URLs into state
        # via the result update — see _invoke_navigation_synthesize).
        try:
            import json as _json
            na = state.get("navigation_analysis") or {}
            na = na if isinstance(na, dict) else {}
            sample_urls: list = []
            if na.get("data_source") == "embedded_json":
                # Embedded-JSON model: the LISTING/category pages carry the data
                # (not detail pages). Seed listing + category URLs so --input/--sample
                # tests fetch listing pages and extract the embedded JSON — the correct
                # test for this model. [plan: embedded-json model]
                search = na.get("search") or {}
                search = search if isinstance(search, dict) else {}
                for k in ("working_url", "listing_url_used", "url_pattern", "search_url_pattern"):
                    v = search.get(k)
                    if isinstance(v, str) and v and not v.startswith(("javascript", "#")):
                        sample_urls.append(v)
                cats = na.get("categories") or {}
                for c in (cats.get("category_links") or []) if isinstance(cats, dict) else []:
                    if isinstance(c, str) and c:
                        sample_urls.append(c)
                sample_urls = list(dict.fromkeys(sample_urls))
                logger.info(
                    "_invoke_code_writer: embedded_json model — seeding %d listing/category URLs",
                    len(sample_urls),
                )
            elif na.get("data_source") == "ssr_div_list":
                # Seed the LISTING URL (not per-item URLs) — the ssr_div_list
                # scraper fetches the listing page + extracts records from the
                # DOM directly (no per-item detail pages).
                search = na.get("search") or {}
                sample_urls = [v for v in (search.get("working_url"), search.get("listing_url_used")) if v]
            else:
                il = na.get("item_links") or {}
                sample_urls = il.get("urls") or il.get("url_examples") or []
            if sample_urls:
                # [wave-14 job-133] The writer's seed comes from navigation
                # output — historically it has grabbed nav links from OTHER
                # hosts (the lw.com class). Same full-host filter as intake,
                # so the writer can never seed a poison URL that run_scraper's
                # hygiene belt would just have to strip back out.
                try:
                    from src.seed_urls import dropped_summary, seed_report

                    sample_urls, _sdrops = seed_report(
                        sample_urls, state.get("url") or ""
                    )
                    if _sdrops:
                        logger.warning(
                            "_invoke_code_writer: filtered writer seed — dropped %s",
                            dropped_summary(_sdrops),
                        )
                except Exception:
                    pass
            if sample_urls:
                iu_path = os.path.join(_get_project_root(), "workspace", slug, "input_urls.json")
                # [W26-2/prod-419] Once input_urls.json exists it is part of
                # the TESTED contract: the writer's own ground-truth seed
                # (job 419's 1-URL PDP file, proven by a PASS verdict) must
                # never be replaced by the navigator's raw link dump on a
                # fix-cycle re-entry. The old count-only guard
                # (len(existing) > len(seeds)) let 20 nav URLs overwrite that
                # 1 good URL and poisoned every later test. Write only when
                # absent — later cycles refine the DRAFT, not the seed.
                if os.path.isfile(iu_path):
                    logger.info(
                        "_invoke_code_writer: input_urls.json already exists — "
                        "preserving it (the seed is part of the tested contract)"
                    )
                else:
                    with open(iu_path, "w") as _f:
                        _json.dump({"urls": sample_urls}, _f, indent=2)
                    logger.info("_invoke_code_writer: wrote %d sample URLs to input_urls.json", len(sample_urls))
        except Exception as _exc:
            logger.warning("_invoke_code_writer: failed to write input_urls.json: %s", _exc)

        # Write discovery_config.json (from scraper_analysis) so the template's
        # discover_product_urls can select the RIGHT config_for_* preset
        # deterministically (load_more vs page_param vs next_button) — driven by
        # the navigator's observation, not code_writer's guess.
        try:
            _sa = state.get("scraper_analysis") or {}
            _dc = _sa.get("discovery_config") if isinstance(_sa, dict) else None
            if _dc and isinstance(_dc, dict) and _dc.get("type"):
                _dc_path = os.path.join(_get_project_root(), "workspace", slug, "discovery_config.json")
                with open(_dc_path, "w") as _df:
                    _json.dump(_dc, _df, indent=2)
                logger.info("_invoke_code_writer: wrote discovery_config.json (type=%s)", _dc.get("type"))
        except Exception as _exc:
            logger.warning("_invoke_code_writer: failed to write discovery_config.json: %s", _exc)

        # [wave-67 W3] Scaffold assembly-at-node (write mode only): the draft
        # starts life as the SELECTED TEMPLATE — transport/ladder/CLI/env-gate
        # contract verbatim, site constants filled deterministically. The
        # writer authors only extraction (1370: the template was IN context
        # and still got re-typed by hand, then an 18.9min contract remand to
        # rewire what the template already had). EOW fix cycles keep the
        # writer's draft; a strategy switch rotates the dead draft aside and
        # clears last_writer_template, so the next write mode re-scaffolds.
        _scaffold_active = False
        try:
            from .scaffold import build_scaffold

            _sc_tpl = _select_template_file(state)
            _sc_draft = os.path.join(
                _get_project_root(), "workspace", slug, "scraper_draft.py"
            )
            if _should_scaffold(state, _sc_tpl, _sc_draft):
                with open(
                    os.path.join(_get_project_root(), "templates", _sc_tpl),
                    encoding="utf-8",
                ) as _sf:
                    _sc_code = build_scaffold(_sf.read(), _sc_tpl, state)
                os.makedirs(os.path.dirname(_sc_draft), exist_ok=True)
                with open(_sc_draft, "w", encoding="utf-8") as _df:
                    _df.write(_sc_code)
                _scaffold_active = True
                logger.info(
                    "[SCAFFOLD] pre-assembled draft from %s (%d chars) — "
                    "writer authors extraction only", _sc_tpl, len(_sc_code),
                )
        except Exception as _sc_exc:
            logger.warning(
                "[SCAFFOLD] assembly skipped (%s) — writer starts from scratch",
                _sc_exc,
            )
            _scaffold_active = False

        # Read the selected template file + inject into the system prompt (so the
        # template code is NEVER summarized by SummarizationMiddleware — the system
        # prompt is always present in full, only the conversation history is
        # summarized). This also saves a read_file round-trip (the LLM already has
        # the template; no need to read_file it). [wave-70] Moved ABOVE the
        # message build: the repair-policy derivation needs it.
        _template_file = _select_template_file(state)
        _template_code = ""
        try:
            _tp = os.path.join(_get_project_root(), "templates", _template_file)
            with open(_tp) as _tf:
                _template_code = _tf.read()
            logger.info("_invoke_code_writer: template %s (%d lines) injected into system prompt",
                        _template_file, _template_code.count("\n"))
        except Exception as _exc:
            logger.warning("_invoke_code_writer: could not read template %s: %s", _template_file, _exc)

        # [T2.5/wave-13] Edit-over-write: when the draft on disk is the work
        # we want to continue, hand the writer the DRAFT in place of the
        # pristine template. The writer then refines a known-good base
        # instead of regenerating from scratch (job 46 class: ~25 min of
        # from-scratch loops when the draft was one targeted edit from
        # passing).
        # [wave-81 lane 3] A triage patch run arms EOW too: setup_workspace
        # restored the PRODUCTION scraper as scraper_draft.py and
        # ``last_writer_template`` is empty on a rerun's first window (it is
        # only set within a run), so the lane-3 stamp + a parseable draft is
        # what arms the arm — the restored scraper is the edit base.
        # [wave-93.2 D2] The arm set lives in _writer_edit_base and now ALSO
        # covers the flipped continuation: the analyzer re-picked a different
        # template between cycles while a parseable, substantial edited draft
        # is on disk (scaffold refused by the matching _should_scaffold arm).
        # The edited draft is the fix input, byte-stable — never the raw
        # scaffold (the prod yeti shape).
        _eow_active = False
        _eow_flipped = False
        try:
            _eow_base_code, _eow_flipped = _writer_edit_base(state, slug, _template_file)
            if _template_code and _eow_base_code:
                _template_code = _eow_base_code
                _eow_active = True
                logger.info(
                    "_invoke_code_writer: edit-over-write — %s; the existing "
                    "DRAFT is the base (no regen)",
                    (
                        "flipped continuation (template pick rotated between "
                        "cycles, edited draft preserved)"
                    )
                    if _eow_flipped
                    else f"template {_template_file}",
                )
        except Exception as _eow_exc:
            logger.warning("_invoke_code_writer: edit-over-write check failed: %s", _eow_exc)

        # [wave-24 W24-5] A writer invocation whose test_report carries a
        # remediation is a CODE-FIX cycle: the draft exists and the ask is an
        # edit. Computed early so the wave-70 policy gate (below) derives from
        # the SAME signal the stamps use — no duplicate logic to drift.
        _w24_tr = state.get("test_report")
        _w24_fix = isinstance(_w24_tr, dict) and bool(
            str(_w24_tr.get("feedback_for_writer") or "").strip()
            or (
                isinstance(_w24_tr.get("remediation"), dict)
                and _w24_tr.get("remediation")
            )
        )
        # [wave-70 D1] Repair-policy gate, derived BEFORE build_code_writer_message:
        # the tail builder consumes it via the state-merge (it runs before the
        # ContextVar stamps exist). "patch" only on EOW fix cycles whose tester
        # remediation targets mapping/scraper; everything else stays legacy =
        # byte-identical wave-24 behavior.
        # [wave-81] lane-3 patch runs pass triage_patch + the tester feedback —
        # the patch signal on an instruction-only rerun is feedback-only.
        _w24_repair_policy = _derive_repair_policy(
            w24_fix=_w24_fix,
            eow_active=_eow_active,
            remediation=(
                _w24_tr.get("remediation") if isinstance(_w24_tr, dict) else None
            ),
            triage_patch=state.get("triage_lane") == "3_patch",
            feedback_for_writer=str(
                (_w24_tr.get("feedback_for_writer") or "")
                if isinstance(_w24_tr, dict)
                else ""
            ),
        )

        messages = build_code_writer_message(
            {
                **state,
                "scaffold_active": _scaffold_active,
                "writer_repair_policy": _w24_repair_policy,
                # [wave-93.2 D2] the EDIT-MODE hint must match the embed:
                # when the base is a flipped continuation the writer must
                # hear "continue the edited draft", not "read the template".
                "eow_flipped_continuation": _eow_flipped,
            }
        )
        _log_agent_context(state, "code-writer", messages)

        # [wave-24 W24-5] Stamp the fix-cycle signal BEFORE agent construction
        # so the draft-first nudge stands down (it is a first-draft forcing
        # function; 394 cycle-2 saw 32 bogus fires), and lift it when the
        # invocation windows complete. (_w24_tr/_w24_fix computed above the
        # message build — wave-70 moved them so the policy gate shares them.)
        from .subagents import (
            _writer_codefix_cycle,
            _writer_fix_cycle,
            _writer_repair_policy,
        )

        # [wave-24 W24-4] Narrower than _w24_fix: only a fix cycle whose base
        # is the EXISTING draft (same template + parseable draft on disk) may
        # intercept bare full rewrites — on a template change regeneration is
        # the correct move and must never be bounced.
        _w24_codefix = _w24_fix and _eow_active
        _w24_nudge_token = _writer_fix_cycle.set(_w24_fix)
        _w24_codefix_token = _writer_codefix_cycle.set(_w24_codefix)
        _w24_policy_token = _writer_repair_policy.set(_w24_repair_policy)
        # [wave-70 D5] Pre-window draft bytes for the [REPAIR] diff.
        _repair_pre_bytes = None
        try:
            with open(
                os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py"),
                "rb",
            ) as _rpb:
                _repair_pre_bytes = _rpb.read()
        except OSError:
            _repair_pre_bytes = None
        # [wave-25e E5] On an EOW fix cycle the failure-targeted draft region
        # rides the SEED (truncation-exempt task spec) — the writer opens on
        # the exact failing functions instead of re-reading blind.
        if _eow_active and _w24_fix:
            _pre_draft = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
            messages = _preseed_failure_region(state, messages, _pre_draft)
        try:
            # [wave-32 D5] Embed diet: bounded iff the base exceeds the
            # full-embed budget. [wave-25e E1] classify_embed IS this golden
            # condition. [wave-59 C2] Fresh writes now classify on SIZE ALONE
            # (``eow_active=None`` — the finisher's existing golden): a
            # ≥40k template embed (http_navigation 92,550 / navigation ~57k)
            # was eating 52-71% of the writer's 180k input budget every fresh
            # turn, collapsing post-trim history to ~62k and driving the
            # 114-reads/0-edits spiral (R2 623-inv2). EOW fix cycles keep the
            # True golden byte-identically. The resolver honors the settings
            # default ("bounded" since wave-25e); CODE_WRITER_EMBED_MODE=full
            # env-restores the legacy embed.
            from .draft_context import classify_embed

            _embed_mode = (
                classify_embed(
                    _template_code, eow_active=(_eow_active or None),
                    full_max_chars=_embed_full_max_chars(),
                )
            )
            agent = create_code_writer(
                site_slug=slug, template_code=_template_code,
                embed_mode=_embed_mode,
                embed_kind="draft" if _eow_active else "file",
                template_file="" if _eow_active else _template_file,
            )
        except BaseException:
            _writer_fix_cycle.reset(_w24_nudge_token)
            _writer_codefix_cycle.reset(_w24_codefix_token)
            _writer_repair_policy.reset(_w24_policy_token)
            raise

        # [wave-52 candidate 8] Invocation-time window gate: canary the
        # provider with a writer-shaped prefill and wait out a live window
        # before burning this invocation (521/524/525/526 all died to
        # mid-job window opens the fire-time gate couldn't see). Sits BEFORE
        # the heartbeat starts — a deliberate 5-min wait must not heartbeat
        # as liveness, and the F5 20-line start/finally contract stays intact.
        try:
            _writer_window_gate(job_id, agent=agent)
        except Exception as _gate_exc:
            logger.warning(
                "_invoke_code_writer: window gate itself failed (%s) — "
                "proceeding (job %s)", _gate_exc, job_id,
            )
        hb = _start_heartbeat(job_id, "code-writer")
        # F5: try/finally — an exception here previously leaked the timer chain.
        _cw_cfg = _agent_config(config, "code_writer")
        try:
            # [wave-30 W30-1] Writer-scoped window (env WRITER_INVOKE_TIMEOUT,
            # floored at the module default) — the bare-default call is exactly
            # what sized job 569's writer to one draft cycle with zero slack.
            # [wave-56 F6] After a wall-clock death the window is capped so
            # the tester keeps a viable floor (job 575's 887s clamp).
            # [wave-56b F7] The extension ceiling retires after a death and
            # [F6b] the join reserves the tester floor — both read state.
            result = _invoke_agent_with_timeout(
                agent, messages, _cw_cfg, "code_writer", job_id,
                timeout=_writer_post_death_timeout(state, _cw_cfg),
                state=state,
            )
        finally:
            _stop_heartbeat(hb)
            _writer_fix_cycle.reset(_w24_nudge_token)
            _writer_codefix_cycle.reset(_w24_codefix_token)
            _writer_repair_policy.reset(_w24_policy_token)
        _persist_agent_logs(state, result, "code-writer", config)
        _log_writer_embed_row(agent, job_id)
        # [wave-70 D5] One [REPAIR] SessionLog row per fix-cycle window —
        # repair-window economics (calls × diff size) as first-class telemetry.
        if _w24_fix:
            _emit_repair_telemetry(
                state, _w24_repair_policy, _repair_pre_bytes,
                (result or {}).get("messages") or [],
            )

        # [wave-25 W25-c] Step-budget death accounting. langgraph's prebuilt
        # loop ends the agent NORMALLY when remaining_steps hits 0, replying
        # "Sorry, need more steps to process this request." — no exception, so
        # no counter saw it (prod: 10 deaths across 5 recent jobs; job 404 had
        # 3). Detect the apology and count it on a DEDICATED counter so the
        # telemetry distinguishes "writer died of budget" from "writer no-op".
        # Accounting only — a death with a usable draft still proceeds to
        # testing (404 completed 10/10 despite 3 deaths).
        if _writer_hit_step_budget(result):
            update["writer_step_budget_deaths"] = (
                int(state.get("writer_step_budget_deaths") or 0) + 1
            )
            logger.error(
                "[WRITER-STEP-BUDGET] invocation ended on langgraph "
                "remaining_steps exhaustion (death #%d, job %s) — the writer "
                "ran out of steps, likely to repeated large reads; downstream "
                "fix cycles should assume the draft may be STALE",
                update["writer_step_budget_deaths"], job_id,
            )

        # [B1.3/wave-13] Fence recovery: a writer that put the COMPLETE scraper
        # inside a ```python fence in its reply but never called write_file
        # still did the work — the draft is in the transcript. Recover it here,
        # before the failure counters and the FM snapshot run: write the
        # largest parseable fenced block to the draft path and let the normal
        # post-invocation checks see a healthy draft. No code_writer_error_count
        # bump — this is delivery-format recovery, not a failure.
        # [wave-40 T7] FENCE: this bypass writes straight to disk, so it skips
        # the write-path gates the writer's own write_file would have run. A
        # fenced block that violates a helper signature (the 760/791/762 crash
        # class) is therefore left unsalvaged — the job keeps its honest
        # no-draft path instead of smuggling a draft into testing that can only
        # crash at execution.
        try:
            from .draft_safety import (
                draft_call_violation,
                draft_parses,
                extract_fenced_python,
            )

            _cw_pre = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
            if not draft_parses(_cw_pre):
                _cw_msgs = (result.get("messages") or []) if isinstance(result, dict) else []
                _cw_text = ""
                for _m in reversed(_cw_msgs):
                    _c = getattr(_m, "content", None)
                    if isinstance(_c, str) and _c.strip():
                        _cw_text = _c
                        break
                if _cw_text:
                    _fenced = extract_fenced_python(_cw_text)
                    if _fenced and draft_call_violation(_fenced):
                        logger.warning(
                            "_invoke_code_writer: fence recovery SKIPPED — the fenced "
                            "scraper violates a helper signature the write-path gate "
                            "would have rejected (job %s)",
                            job_id,
                        )
                    elif _fenced:
                        os.makedirs(os.path.dirname(_cw_pre), exist_ok=True)
                        with open(_cw_pre, "w", encoding="utf-8") as _ff:
                            _ff.write(_fenced)
                        logger.warning(
                            "_invoke_code_writer: no draft on disk — recovered %d-char "
                            "scraper from the response's python fence (job %s)",
                            len(_fenced), job_id,
                        )
        except Exception as _fence_exc:
            logger.warning(
                "_invoke_code_writer: fence recovery failed (job %s): %s", job_id, _fence_exc
            )

        # [jobs-79/80] Snapshot EVERY completed draft to THIS job's FM key
        # immediately — promotion to production only happens at cleanup, which
        # a wedged/killed run never reaches. setup_workspace restores from this
        # key when the local draft is missing (watchdog re-drive, or the
        # end-of-run workspace cleanup racing a retry — workspace/ is a
        # PERSISTENT Railway volume, so a redeploy does NOT reset it), so the
        # job resumes with the draft its writer actually produced instead of
        # regenerating from nothing.
        try:
            _cw_draft = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
            if os.path.isfile(_cw_draft):
                import src.artifacts as _art

                _art.write(
                    _art.scrapers_key(slug, "jobs", f"scraper-draft-{job_id}.py"),
                    open(_cw_draft, "rb").read(),
                )
                # [wave-32 D3] Freeze the KNOWN-GOOD twin: only a parseable
                # draft is recorded, so a later broken snapshot (587) can
                # never destroy the last restorable copy.
                from .draft_safety import freeze_good_draft

                freeze_good_draft(_get_project_root(), slug, job_id)
        except Exception as _snap_exc:
            logger.warning(
                "_invoke_code_writer: draft FM snapshot failed (job %s): %s", job_id, _snap_exc
            )

        # T0.3/T0.4: a dead invocation (wall-clock timeout, provider exception)
        # used to be indistinguishable from a healthy return — the flow then
        # paid code_tester's full (un-walled) invoke against a draft that was
        # never written and the retry got relabelled "budget". Detect it, count
        # it on a DEDICATED counter (test_retry_count carries
        # FINAL_RETRY_SENTINEL semantics and must not be corrupted), and route
        # past code_tester: one bounce to scraper_analyzer (re-derive strategy
        # + regenerate), then honest escalation to a human.
        _cw_result = result if isinstance(result, dict) else {}
        _cw_err = str(_cw_result.get("_error") or "")
        _cw_class = str(_cw_result.get("_error_class") or "")
        _cw_dead = bool(_cw_err) or not _cw_result.get("messages")
        # [w6h W3] a breaker-killed window is a NAMED class, not a bare
        # ok=0: the [MODEL] row now carries err=<class> and this row names
        # the breaker + the salvage contract. Telemetry only — the existing
        # draft-exists arm below already routes breaker deaths to the tester
        # (the classes are deliberately NOT window-death strikes).
        if _cw_class in WRITER_LOOP_BREAKER_CLASSES:
            _log_event_row(
                job_id, "code_writer",
                "[LOOP-BREAKER] " + _loop_breaker_row(_cw_class, _cw_err),
            )
        _draft_path = os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
        # [jobs 83/88 RCA] A killed invocation that ALREADY wrote its draft used
        # to sail through this detector — including a HALF-WRITTEN draft that
        # only fails at test time (both prod jobs' cycle 1 burned on it).
        # Deterministic floor: a dead invocation's draft must at least parse,
        # else it counts as absent (the LLM self-check loops it skipped are
        # gone with the invocation).
        _draft_ok = os.path.isfile(_draft_path)
        _draft_note = ""
        if _draft_ok and _cw_dead:
            try:
                import ast as _ast

                with open(_draft_path, encoding="utf-8", errors="replace") as _df:
                    _ast.parse(_df.read(), filename=_draft_path)
            except Exception as _c_exc:
                _draft_ok = False
                _draft_note = f"dead invocation left an uncompilable draft: {_c_exc}"
                logger.error("_invoke_code_writer: %s (job %s)", _draft_note, job_id)
        # [jobs-79/80] An ALIVE invocation that produced no draft is the same
        # failure as a dead one: the writer replied text-only (no tool calls)
        # — the agent loop ended "successfully" with nothing on disk, the
        # tester then burned its whole cascade CRASHing on the missing file
        # (3 cycles, both prod jobs). The writer's one job is the draft; treat
        # no-draft as failure regardless of how chatty the invocation was.
        if not _draft_ok:
            _err_note = _cw_err or _draft_note or (
                "invocation returned no draft"
                if _cw_result.get("messages")
                else "invocation returned no messages and wrote no draft"
            )
            _err_count = int(state.get("code_writer_error_count") or 0)
            logger.error(
                "_invoke_code_writer: %s invocation — %s (error_count=%d, job %s)",
                "dead" if _cw_dead else "no-op", _err_note, _err_count + 1, job_id,
            )
            _notify_phase(job_id, "code_writer", "failed")
            update["code_writer_error"] = _err_note
            update["code_writer_error_count"] = _err_count + 1
            # [wave-22 A6] count the wall-clock death here TOO — the S-4
            # counter only lived in the draft-exists arm, so a timeout that
            # produced no draft was invisible to the budget telemetry (the
            # most expensive failure class reported 0 timeouts).
            # [wave-58 2c] via the shared predicate: a recursion death (614/
            # 616 inv2 — full window, zero draft bytes) is a window death too.
            # Ledgers stay SEPARATE: recursion strikes feed the F7 ceiling,
            # wall-clock strikes feed the T12 grant (S3).
            if _writer_window_death(_cw_err, _cw_class):
                if _writer_recursion_death(_cw_err, _cw_class):
                    update["writer_recursion_deaths"] = int(
                        state.get("writer_recursion_deaths") or 0
                    ) + 1
                else:
                    update["writer_wall_clock_timeouts"] = int(
                        state.get("writer_wall_clock_timeouts") or 0
                    ) + 1
            update["messages"] = []
            # [wave-59 C4] set by the strike-2 repair arm below: a salvaged
            # draft skips the no-draft returns and falls through to the
            # usable-draft tail (test ladder), mirroring the draft-exists
            # finisher salvage.
            _salvaged = False
            if _err_count + 1 >= 2:
                # Second consecutive no-draft — stop burning wall-clock.
                # [jobs-79/80] skip_approvals jobs must CLEANUP here, not
                # interrupt: human_approval auto-approves ("Retry code
                # generation") and the writer no-ops again — an unbounded
                # auto-approve loop. Mirror the S-4 wall-clock arm.
                if state.get("skip_approvals", False):
                    # [wave-53 candidate 10] A provider-class double death is a
                    # gateway time-slice, not a site verdict — PARK the row for
                    # a delayed re-drive (probe/traverse/strategy artifacts are
                    # preserved; check_tracker resumes from them) instead of
                    # finalizing FAILED. Everything else keeps the honest
                    # cleanup failure. [2026-11-05 F3] The note string alone
                    # missed mid-stream transport deaths (their bare str(exc)
                    # carried none of the old signatures) — the `_error_class`
                    # name is the robust half, gated by the never-park set so
                    # the wall-clock/budget/lease ladders keep their verdicts.
                    if (
                        _cw_class not in _PROVIDER_NEVER_PARK_CLASSES
                        and (
                            _is_provider_dead_note(_err_note)
                            or _cw_class in _PROVIDER_DEAD_CLASSES
                        )
                    ):
                        logger.error(
                            "_invoke_code_writer: repeated no-draft writer failures "
                            "on a provider-class error → park_provider_dead "
                            "(delayed re-drive, job %s): %s", job_id, _err_note[:200],
                        )
                        return Command(
                            goto="park_provider_dead",
                            update={
                                **update,
                                "messages": [],
                                "provider_dead_detail": (
                                    f"code_writer failed twice without producing "
                                    f"a draft ({_err_note})"
                                ),
                            },
                        )
                    # [wave-59 C4] REPAIR arm: a window death that left a
                    # SUBSTANTIAL but unparsable draft (623: ~1,045 lines of
                    # correct-shape scraper with one bad regex line) is ONE
                    # syntax fix from salvageable — spend ONE bounded
                    # finisher window with the death's SyntaxError in the
                    # seed before the honest cleanup. Inside the
                    # non-provider-dead branch deliberately: the finisher
                    # runs no provider-window gate, so a provider-dead double
                    # death must park unconditionally above. Latched
                    # once-per-job via writer_finisher_attempted, shared with
                    # the draft-exists arm — no double window. Keyed on the
                    # death ledgers too: two consecutive ALIVE no-ops (no
                    # window death) left nothing worth repairing.
                    _window_death = bool(
                        update.get("writer_wall_clock_timeouts")
                        or update.get("writer_recursion_deaths")
                        or int(state.get("writer_wall_clock_timeouts") or 0)
                        or int(state.get("writer_recursion_deaths") or 0)
                        or int(state.get("writer_step_budget_deaths") or 0)
                    )
                    if _window_death and not state.get("writer_finisher_attempted"):
                        _repair_draft = os.path.join(
                            _get_project_root(), "workspace", slug, "scraper_draft.py"
                        )
                        _repair_lines = 0
                        try:
                            with open(
                                _repair_draft, encoding="utf-8", errors="replace"
                            ) as _rf:
                                _repair_lines = _rf.read().count("\n")
                        except Exception:
                            _repair_lines = 0
                        if _repair_lines >= 200:
                            update["writer_finisher_attempted"] = True
                            logger.warning(
                                "_invoke_code_writer: strike-2 death left a "
                                "substantial unparsable draft (%d lines) — ONE "
                                "repair-finisher window before cleanup (job %s)",
                                _repair_lines, job_id,
                            )
                            _fin = _run_draft_finisher(
                                state, config, slug, job_id,
                                require_parses=False, error_note=_err_note,
                            )
                            if _fin is not None:
                                # Salvage: healthy-writer-cycle contract, same
                                # as the draft-exists finisher salvage — clean
                                # death ledgers and error counters, then fall
                                # through to the usable-draft tail (test
                                # ladder). NO second ledger increment: the
                                # stamps above stand for telemetry; only the
                                # salvage clears them.
                                _salvaged = True
                                result = _fin
                                _cw_dead = False
                                _cw_err = ""
                                update["writer_wall_clock_timeouts"] = 0
                                update["writer_recursion_deaths"] = 0
                                update["code_writer_error"] = ""
                                update["code_writer_error_count"] = 0
                                logger.warning(
                                    "_invoke_code_writer: repair-finisher "
                                    "SALVAGED the unparsable draft — proceeding "
                                    "to test (job %s)", job_id,
                                )
                            else:
                                logger.error(
                                    "_invoke_code_writer: repair-finisher "
                                    "refused or died → cleanup (honest failure, "
                                    "job %s)", job_id,
                                )
                    if not _salvaged:
                        logger.error(
                            "_invoke_code_writer: repeated no-draft writer failures + "
                            "skip_approvals → cleanup (honest failure, job %s)", job_id,
                        )
                        return Command(
                            goto="cleanup",
                            update={
                                **update,
                                "messages": [],
                                "error_message": (
                                    f"code_writer failed twice without producing a draft "
                                    f"({_err_note})"
                                ),
                            },
                        )
                if not _salvaged:
                    return Command(
                        goto="human_approval",
                        update={
                            **update,
                            "interrupt_reason": "code_writer_failed",
                            "interrupt_message": (
                                f"code_writer invocation failed twice without producing a draft "
                                f"({_err_note}). Inspect the model/provider logs, then retry or cancel."
                            ),
                            "interrupt_options": ["Retry code generation", "Cancel"],
                            "interrupt_decisions": [
                                {"type": "approve", "label": "Retry code generation",
                                 "allow_feedback": True},
                                {"type": "reject", "label": "Cancel", "allow_feedback": False},
                            ],
                        },
                    )
            if not _salvaged:
                return Command(goto="scraper_analyzer", update=update)
        if _cw_dead:
            # Dead invocation but a draft WAS written (timeout hit after the
            # write) — the draft is usable; log loudly and keep testing.
            logger.warning(
                "_invoke_code_writer: invocation died (%s) but draft exists — proceeding to test (job %s)",
                _cw_err or "no messages", job_id,
            )
            # [S-4 cheap half] count consecutive wall-clock deaths on a usable
            # draft. One death → still worth testing the draft that DID get
            # written. Two in a row → the loop would keep re-running the full
            # writer window against a draft it cannot improve (the most
            # expensive pathological cycle there is) — escalate instead.
            # [wave-58 2c] shared predicate: recursion deaths count too.
            if _writer_window_death(_cw_err, _cw_class):
                if _writer_recursion_death(_cw_err, _cw_class):
                    # [S3] recursion deaths NEVER buy the T12 grant — only
                    # wall-clock strikes do. They still feed the F7 ceiling
                    # through their own ledger.
                    _rc = int(state.get("writer_recursion_deaths") or 0) + 1
                    update["writer_recursion_deaths"] = _rc
                    logger.warning(
                        "_invoke_code_writer: recursion death #%d with a "
                        "usable draft on disk — ceiling strike counted, T12 "
                        "grant not eligible (job %s)", _rc, job_id,
                    )
                    _wc = int(state.get("writer_wall_clock_timeouts") or 0)
                    update["writer_wall_clock_timeouts"] = _wc
                else:
                    _wc = int(state.get("writer_wall_clock_timeouts") or 0) + 1
                    update["writer_wall_clock_timeouts"] = _wc
                logger.warning(
                    "_invoke_code_writer: writer window death with a usable "
                    "draft on disk — wall-clock strikes %d, recursion strikes "
                    "%d (job %s)",
                    _wc,
                    int(update.get("writer_recursion_deaths") or 0),
                    job_id,
                )
                # [wave-58 guardian change 2] the strike total is the SUMMED
                # ledger — a recursion death reaches strike 2 exactly like a
                # wall-clock death (same arithmetic as _writer_extension_
                # ceiling). T12 stays WALL-ONLY below: any recursion strike on
                # the ledger holds the grant (_esc_window → None, S3).
                _rec_deaths = int(
                    update.get("writer_recursion_deaths")
                    if update.get("writer_recursion_deaths") is not None
                    else state.get("writer_recursion_deaths") or 0
                )
                # [wave-67 W1] Converge-on-complete + finisher handoff: a
                # FIRST wall-clock death that left a PARSEABLE draft is a
                # converge candidate — hand the bounded DRAFT-FINISHER the
                # verification pass before the test ladder (1372: draft FINAL
                # at 12:38, window still ran to 2700s expiry; 1368: a full
                # 45min re-window duplicated what the finisher verified in
                # 1min with zero edits). Guards (plan W1, all four): the
                # tester stays SOLE verdict authority (a salvage rides the
                # normal usable-draft path); converge artifacts stay
                # job-generation-scoped (the finisher snapshots
                # scraper-draft-{job_id}.py) and the arm is refused while
                # draft_mutated_during_test is live; no converge while a
                # repair loop is mid-flight; ships after L1's lease
                # semantics. Recursion deaths keep their own routing; the
                # arm fires once per job.
                if (
                    not _writer_recursion_death(_cw_err, _cw_class)
                    and _wc + _rec_deaths == 1
                    and int(state.get("test_retry_count") or 0) == 0
                    and not state.get("draft_mutated_during_test")
                    and not state.get("writer_converge_attempted")
                    # "valid on-disk draft" is the trigger verbatim — an
                    # unparsable draft is a rewrite case, not a verification
                    # case (the finisher's own gate would refuse it).
                    and draft_parses(os.path.join(
                        _get_project_root(), "workspace", slug,
                        "scraper_draft.py"))
                ):
                    update["writer_converge_attempted"] = True
                    _log_event_row(
                        job_id, "code_writer",
                        "[WRITER-CONVERGE] first window death with a parseable "
                        "draft — arming the bounded DRAFT-FINISHER verification "
                        "pass before the test ladder",
                    )
                    _conv = _run_draft_finisher(state, config, slug, job_id)
                    if _conv is not None:
                        # Salvage: the converge pass verified/landed the draft
                        # — treat as a healthy writer cycle (same contract as
                        # the escalation salvage): clean ledgers, fall through
                        # to the usable-draft path (the tester decides).
                        result = _conv
                        _cw_dead = False
                        _cw_err = ""
                        _wc = 0
                        _rec_deaths = 0
                        update["writer_wall_clock_timeouts"] = 0
                        update["writer_recursion_deaths"] = 0
                        # [w6h W3 S2 R5] Evidence stamp: the converge
                        # finisher just ran the draft's verification sample —
                        # read its output so a gated-empty in the tester can
                        # be recognized as contradicted (one-shot guard).
                        _vs_n, _vs_url = _validated_sample_evidence(
                            _get_project_root(), slug,
                            str(state.get("url") or ""),
                        )
                        update["draft_sample_validated_count"] = _vs_n
                        update["draft_sample_fallback_url"] = _vs_url
                        logger.warning(
                            "_invoke_code_writer: WRITER-CONVERGE pass salvaged "
                            "the draft — handing it to the test ladder (job %s)",
                            job_id,
                        )
                    elif not state.get("writer_converge_fallback_used"):
                        # Fallback: a TRUE full window that does NOT consume a
                        # retry count — fresh graph re-entry through the
                        # cascade (scraper_analyzer rebuilds strategy context
                        # and routes back here); the strike stays ledged so a
                        # second death is strike-2. Once per job.
                        update["writer_converge_fallback_used"] = True
                        _log_event_row(
                            job_id, "code_writer",
                            "[WRITER-CONVERGE] finisher pass did not salvage — "
                            "fallback to a TRUE full window via the cascade "
                            "(retry count untouched)",
                        )
                        update["messages"] = []
                        return Command(goto="scraper_analyzer", update=update)
                    # else: the fallback window was already spent — today's
                    # behavior stands (test the draft as-is).
                if _wc + _rec_deaths >= 2:
                    # [wave-58 S3] recursion strikes NEVER buy the T12 grant —
                    # only wall-clock strikes do. The honest abort arms below
                    # still run for BOTH ledgers (a recursion loop at strike 2
                    # is as dead as a hang at strike 2 — F7's fail-fast).
                    # [wave-40 T12] Opt-in escape hatch BEFORE the honest
                    # abort: if the run shows verifiable convergence (the
                    # tester stamped this draft's fingerprint, it did not
                    # mutate under test, no no-op cycles) and
                    # WRITER_PROGRESS_ESCALATION=1, hold the abort and spend
                    # ONE extra window — doubled writer wall clock, clamped
                    # through _effective_timeout so it cannot run past the
                    # job's remaining budget. Prod 765: cycle-3 tested PASS
                    # 36/36 and the 2-strike abort destroyed it. The latch
                    # (writer_escalation_used) is stamped whether or not the
                    # extra window pays off, so a second strike never
                    # escalates into a second grant. Flag off → the helper is
                    # a constant None → byte-identical to the pre-T12 arm.
                    # [wave-66 F2c] The caller guard below keys on this — the
                    # abort arms only run when the escalation did NOT salvage
                    # (no grant, or a spent grant that did not pay off).
                    _esc = None
                    _esc_window = _writer_escalation_window(
                        # [wave-58 guardian change 2] the ledger view carries
                        # THIS invocation's stamps — the strike that just
                        # landed must be visible to the wall-only gate inside
                        # the helper (recursion strikes refuse the grant there,
                        # so the old caller-side `_rec_deaths` hold moved into
                        # the helper as the single authority).
                        {
                            **state,
                            "writer_wall_clock_timeouts": _wc,
                            "writer_recursion_deaths": _rec_deaths,
                        },
                        ((_cw_cfg or {}).get("configurable") or {}).get(
                            "task_deadline"
                        ),
                    )
                    if _esc_window:
                        update["writer_escalation_used"] = True
                        _log_event_row(
                            job_id, "code_writer",
                            f"[WRITER-PROGRESS-ESCALATION] 2-strike abort held "
                            f"back — verifiable progress (tested draft "
                            f"fingerprint, no mutation under test, no no-op "
                            f"cycles); granting ONE extra "
                            f"{int(_esc_window)}s writer window "
                            f"(WRITER_PROGRESS_ESCALATION=1)",
                        )
                        _esc = _run_writer_progress_escalation(
                            state, config, slug, job_id, _esc_window
                        )
                        if _esc is not None:
                            # Salvage: treat as a healthy writer cycle — the
                            # normal usable-draft path below re-tests the
                            # draft with a clean death counter (same contract
                            # as the finisher salvage).
                            result = _esc
                            _cw_dead = False
                            _cw_err = ""
                            update["writer_wall_clock_timeouts"] = 0
                            update["writer_recursion_deaths"] = 0
                            # [w6h W3 S2 R5] Evidence stamp (escalation
                            # salvage — same contract as converge).
                            _vs_n, _vs_url = _validated_sample_evidence(
                                _get_project_root(), slug,
                                str(state.get("url") or ""),
                            )
                            update["draft_sample_validated_count"] = _vs_n
                            update["draft_sample_fallback_url"] = _vs_url
                            logger.warning(
                                "_invoke_code_writer: WRITER-PROGRESS-"
                                "ESCALATION window salvaged the converging "
                                "draft (job %s)", job_id,
                            )
                            # fall through to the usable-draft path — no return
                        # else: the grant was spent and did not pay off —
                        # fall through to the UNCHANGED abort arms below.

                    if _esc is None:
                        # [wave-66 F2c] THE 1419 FIX (caller-side guard):
                        # these abort arms run ONLY when the escalation did
                        # not salvage. Prod 1419: the escalation window
                        # SUCCEEDED (parseable draft on disk, ledgers reset
                        # above) and the arms STILL ran — the phase was
                        # notified "failed", skip_approvals burned a second
                        # finisher window on a 447s clamp, and the job died
                        # in cleanup with a converging draft untested.
                        _wc_note = (
                            "code_writer burned its writer window twice in a row "
                            "(wall-clock timeouts or recursion deaths) "
                            f"({_cw_err or 'no detail'}) while a draft already "
                            "existed — the generation loop is not making progress."
                        )
                        _notify_phase(job_id, "code_writer", "failed")
                        if state.get("skip_approvals", False):
                            # [wave-30 W30-2] One bounded FINISH attempt on the
                            # parseable draft before the honest fail — job 569's
                            # second death landed 34s after its last accepted
                            # edit, with the draft one validation run from done.
                            if state.get("writer_finisher_attempted"):
                                logger.error(
                                    "_invoke_code_writer: draft-finisher already "
                                    "attempted this job → cleanup (honest failure, "
                                    "job %s)", job_id,
                                )
                                return Command(
                                    goto="cleanup",
                                    update={
                                        **update,
                                        "messages": [],
                                        "error_message": _wc_note,
                                    },
                                )
                            update["writer_finisher_attempted"] = True
                            _fin = _run_draft_finisher(state, config, slug, job_id)
                            if _fin is not None:
                                # Salvage: treat as a healthy writer cycle — the
                                # normal usable-draft path below re-tests the
                                # draft with a clean death counter.
                                result = _fin
                                _cw_dead = False
                                _cw_err = ""
                                update["writer_wall_clock_timeouts"] = 0
                                # [wave-58 guardian change 2] the strike total is
                                # summed — the salvage clears BOTH ledgers or a
                                # stale recursion strike aborts the next death.
                                update["writer_recursion_deaths"] = 0
                                # [w6h W3 S2 R5] Evidence stamp — 695's own
                                # salvage was THIS arm (strike-2 draft-
                                # finisher); without it the guard can never
                                # fire on the exact shape that burned two
                                # windows.
                                _vs_n, _vs_url = _validated_sample_evidence(
                                    _get_project_root(), slug,
                                    str(state.get("url") or ""),
                                )
                                update["draft_sample_validated_count"] = _vs_n
                                update["draft_sample_fallback_url"] = _vs_url
                                logger.warning(
                                    "_invoke_code_writer: DRAFT-FINISHER salvaged "
                                    "the mid-fix draft (job %s)", job_id,
                                )
                                # fall through to the usable-draft path — no return
                            else:
                                logger.error(
                                    "_invoke_code_writer: draft-finisher refused "
                                    "or died → cleanup (honest failure, job %s)",
                                    job_id,
                                )
                                return Command(
                                    goto="cleanup",
                                    update={
                                        **update,
                                        "messages": [],
                                        "error_message": _wc_note,
                                    },
                                )
                        else:
                            logger.error(
                                "_invoke_code_writer: repeated writer wall-clock "
                                "deaths → human_approval (job %s)", job_id,
                            )
                            return Command(
                                goto="human_approval",
                                update={
                                    **update,
                                    "messages": [],
                                    "interrupt_reason": "code_writer_wall_clock",
                                    "interrupt_message": _wc_note + (
                                        " The existing draft can still be tested or the "
                                        "strategy adjusted — retry or cancel."
                                    ),
                                    "interrupt_options": ["Retry code generation", "Cancel"],
                                    "interrupt_decisions": [
                                        {"type": "approve", "label": "Retry code generation",
                                         "allow_feedback": True},
                                        {"type": "reject", "label": "Cancel", "allow_feedback": False},
                                    ],
                                },
                            )

        if not _cw_dead:
            # [wave-68 690 RCA] ok=1 does not prove the window FINISHED: when
            # the loop ends without a closing assistant message (last entry a
            # tool result, or an empty final answer), the window ended
            # mid-plan and the draft may be half-edited — 690's shape, which
            # was invisible because every signal said healthy.
            if _writer_window_ended_without_final_answer(_cw_result.get("messages")):
                _log_event_row(
                    job_id, "code_writer",
                    "[WINDOW-END] invocation returned WITHOUT a closing "
                    "assistant message — window ended mid-plan (690 shape); "
                    f"draft={'present' if _draft_ok else 'absent'}; ok=1 here "
                    "means unfinished, not healthy",
                )
                logger.warning(
                    "_invoke_code_writer: no closing assistant message — "
                    "window ended mid-plan (job %s)", job_id,
                )
            # Healthy run — reset the consecutive-death counter. [wave-58
            # guardian change 2] BOTH ledgers: the strike total is summed, so
            # resetting only the wall ledger would let a stale recursion
            # strike abort on the very next single death.
            update["writer_wall_clock_timeouts"] = 0
            update["writer_recursion_deaths"] = 0
        # [T2.5] Record the template this successful draft was built on, so the
        # NEXT cycle can hand the writer its own draft back (edit-over-write)
        # whenever the base template is unchanged. Set only on the usable-draft
        # path — a failed cycle must not arm the next one.
        update["last_writer_template"] = _template_file
        _notify_phase(job_id, "code_writer", "done")
        if _PATCHES_ENABLED:
            # Strategy-drift patches REMOVED (verify-then-delete via run_node --no-patches):
            # _patch_scraper_waits, _patch_scraper_to_playwright — code_writer now emits
            # sleep(8)+domcontentloaded and pure Playwright unaided (Phase 2 prompts).
            # _patch_scraper_xvfb / _discovery / _multisource / _write_discovered_urls_to_input
            # — see deletion notes in the commit/plan.
            _ct = (state.get("content_type_config") or {}).get("content_type") or ""
            if not _ct:
                try:
                    from src.content_types import get_content_type
                    _cfg = get_content_type(state.get("page_type", "product"))
                    _ct = _cfg.name if _cfg else ""
                except Exception:
                    _ct = ""
            # [wave-36 B1] TWO-VOCABULARY union (resolved ∪ raw ∪ custom): the
            # injected predicate runs in-scraper BEFORE the record-key rename.
            _patch_scraper_output_filter(slug, _ct, union_output_fields(state))
            _enforce_discovery_import(slug)
            _enforce_env_discovery_gate(slug)

        # Deterministic backstop: if scraper_analysis documented a non-existent
        # selector in critical_fix, warn loudly if the regenerated scraper still
        # uses it (catches the regression the prompt-level fix in subagents.py
        # is designed to prevent).
        _warn_unaddressed_critical_fix(slug, state.get("scraper_analysis") or {})

        # [wave-32 D4] Negative-progress tripwire (log-only): flag bloat
        # under a FAIL verdict BEFORE the syntax fixer may rewrite the file.
        _log_bloat_tripwire(job_id, state, _draft_path)

        # [wave-32 D3] A writer that left an unparseable draft must not send
        # the syntax fixer after a destroyed base — restore the job's FM
        # archive first; it prefers the known-good freeze when the latest
        # snapshot is itself broken.
        try:
            from .draft_safety import draft_parses as _d3_dp
            from .draft_safety import restore_job_draft as _d3_rjd

            if not _d3_dp(_draft_path):
                if _d3_rjd(_get_project_root(), slug, job_id) and _d3_dp(_draft_path):
                    logger.warning(
                        "_invoke_code_writer: unparseable draft at the syntax "
                        "guard — restored the FM archive copy before fixing "
                        "(job %s)", job_id,
                    )
                    # [wave-36 M1] The restored FM copy may carry a stale- or
                    # legacy-stamped output filter — re-run the patch AFTER
                    # the restore (cut-then-insert on stamp mismatch).
                    if _PATCHES_ENABLED:
                        _patch_scraper_output_filter(
                            slug, _ct, union_output_fields(state)
                        )
        except Exception as _d3_exc:
            logger.warning("_invoke_code_writer: archive restore check failed: %s", _d3_exc)

        # Syntax guard: code_writer has no shell tool to self-validate, so the
        # node parses the scraper and feeds any SyntaxError back for an
        # immediate fix (keeps syntax errors out of code_tester's path).
        _fix_scraper_syntax(agent, state, config, job_id, slug)

        # CLI-contract guard L1 (docs/cli-contract-plan.md): a draft with no
        # wired discovery trigger would pass --sample testing (seed mode) and
        # ship 1 seed item at execution. Bounce back into THIS agent loop with
        # a targeted fix instruction before code_tester burns its budget.
        _enforce_cli_contract(agent, state, config, job_id, slug)

        # [A2] No-op-fix gate: a draft byte-identical to the one the tester
        # ALREADY tested means this cycle changed nothing — the previous
        # cycle's FAIL verdict still stands, and routing back through
        # scraper_analyzer would re-pick the same strategy and regenerate the
        # same code (job 46: ~25 min of regenerate loops on a draft one edit
        # away from passing). Count consecutive no-op cycles on a dedicated
        # counter; the second one escalates instead of re-testing identical
        # code a third time.
        try:
            import hashlib as _hashlib

            _new_fp = ""
            if os.path.isfile(_draft_path):
                with open(_draft_path, "rb") as _fp_fh:
                    _new_fp = _hashlib.sha1(_fp_fh.read()).hexdigest()
            _tested_fp = str(state.get("last_tested_draft_fp") or "")
            if _new_fp and _tested_fp and _new_fp == _tested_fp:
                _noop = int(state.get("noop_fix_cycles") or 0) + 1
                update["noop_fix_cycles"] = _noop
                logger.warning(
                    "_invoke_code_writer: draft is UNCHANGED from the last "
                    "tested version (no-op fix cycle %d, job %s)", _noop, job_id,
                )
                # [wave-23 W23-5.2] Job-visible record of the hash comparison —
                # logger.warning alone goes to container stdout, which is NOT
                # the job log (prod 374 RCA: the plateau was invisible in
                # /jobs/<id>/logs/ and had to be inferred from absent writes).
                _log_event_row(
                    job_id, "code_writer",
                    f"[NO-OP FIX CYCLE {_noop}] draft fingerprint "
                    f"{_new_fp[:12]} is UNCHANGED from the last tested version "
                    f"({_tested_fp[:12]}) — the fix loop produced no bytes",
                )
                # [wave-56b EDIT-OR-DIE] Classify the read-only spiral behind
                # the unchanged draft: an unchanged draft with a read-only
                # tool trail means the writer spent its window READING, not
                # editing — a second identical cycle is the certain cost of
                # ignoring it.
                try:
                    _spiral_calls = list(
                        getattr(_find_activity_logger(_cw_cfg), "calls", None)
                        or []
                    )
                except Exception:
                    _spiral_calls = []
                _spiral = _writer_read_only_spiral(_spiral_calls)
                # [wave-56b critique fix] Thresholds are CROSS-WINDOW: the
                # ToolCallLogger is fresh per invocation, and the evidence
                # this arm was built on (581: 125 reads over 3 invocations
                # ≈ 42/window) warn'd per-window but never crossed the abort
                # line. Accumulate the read-only count in state; a window
                # with a real edit resets it (a writer that edits is not
                # spinning, whatever it read).
                _prior_spiral_reads = int(
                    state.get("writer_dup_read_count") or 0
                )
                if _spiral == "ok":
                    if _prior_spiral_reads:
                        update["writer_dup_read_count"] = 0
                else:
                    _spiral_reads = sum(
                        1
                        for _sc in _spiral_calls
                        if str(_sc.get("name") or "") in _WRITER_READ_ONLY_TOOLS
                    )
                    _cross_reads = _prior_spiral_reads + _spiral_reads
                    update["writer_dup_read_count"] = _cross_reads
                    _spiral_msg = _writer_spiral_directive(
                        _cross_reads, len(_spiral_calls) - _spiral_reads
                    )
                    _log_event_row(job_id, "code_writer", _spiral_msg)
                    if _cross_reads >= _WRITER_SPIRAL_ABORT_READS:
                        # abort: the spiral makes the next identical draft
                        # certain — take the strike NOW instead of spending
                        # another full window proving it.
                        _noop = max(_noop, 2)
                        update["noop_fix_cycles"] = _noop
                    elif _cross_reads >= _WRITER_SPIRAL_WARN_READS:
                        # Post-invocation directive on the retry slot. The
                        # consumer (_summarize_test_report) merges this
                        # top-level key into the report feedback it injects,
                        # so the directive is writer-visible.
                        update["feedback_for_writer"] = (
                            (
                                str(update.get("feedback_for_writer") or "")
                                + "\n"
                                + _spiral_msg
                            ).strip()
                        )
                # [W26-5/prod-418] The node bumps update["test_retry_count"]
                # at entry (state still holds the PRE-cycle count) — pass the
                # bumped value so the final-round rule fires on time.
                if _noop_should_escalate(
                    _noop,
                    int(
                        update.get("test_retry_count")
                        or state.get("test_retry_count", 0)
                        or 0
                    ),
                    step_death=_writer_hit_step_budget(result),
                ):
                    _noop_note = (
                        "code_writer produced an identical draft twice after "
                        "failed tests — the fix loop is no longer making "
                        "progress on this strategy."
                    )
                    if _writer_hit_step_budget(result):
                        _noop_note = (
                            "code_writer invocation ended on langgraph "
                            "step-budget exhaustion without changing the "
                            "tested draft — the next tester cycle would "
                            "re-test identical code (escalating instead of "
                            "burning the round)."
                        )
                    # [wave-57 class 2] The death demands a strategy-axis try
                    # first (job 597/581/586: the spiral-abort force-2 made
                    # the terminal return fire with ZERO axis attempts — the
                    # strike-1 bounce was unreachable from here). Spend the
                    # pivot (once per job) before either terminal return;
                    # scraper_analyzer spends the rung and the writer gets
                    # the axis directive through the declared channel.
                    _pivot = _writer_axis_pivot(state, update)
                    if _pivot is not None:
                        _log_event_row(
                            job_id, "code_writer",
                            "[NO-OP AXIS PIVOT] identical draft at the "
                            "terminal arm — spending the strategy-axis "
                            "pivot (bounce to scraper_analyzer) instead of "
                            "dying with zero axis attempts",
                        )
                        return Command(
                            goto="scraper_analyzer",
                            update={**update, **_pivot, "messages": []},
                        )
                    if int(state.get("writer_axis_pivot_count") or 0):
                        _noop_note += (
                            " A strategy-axis pivot was already spent and "
                            "the draft stayed identical — no untried axis "
                            "experiment remains."
                        )
                    _notify_phase(job_id, "code_writer", "failed")
                    if state.get("skip_approvals", False):
                        logger.error(
                            "_invoke_code_writer: no-op fix loop + skip_approvals "
                            "→ cleanup (honest failure, job %s)", job_id,
                        )
                        return Command(
                            goto="cleanup",
                            update={
                                **update,
                                "messages": [],
                                "error_message": _noop_note,
                            },
                        )
                    return Command(
                        goto="human_approval",
                        update={
                            **update,
                            "messages": [],
                            "interrupt_reason": "noop_fix_loop",
                            "interrupt_message": _noop_note + (
                                " Edit the scraper or change the strategy/fields,"
                                " then retry."
                            ),
                            "interrupt_options": ["Retry code generation", "Cancel"],
                            "interrupt_decisions": [
                                {"type": "approve", "label": "Retry code generation",
                                 "allow_feedback": True},
                                {"type": "reject", "label": "Cancel", "allow_feedback": False},
                            ],
                        },
                    )
                # [wave-56 F2] Strike 1 with budget remaining: the fix loop
                # just proved it cannot repair within this strategy. Spend a
                # ladder rung instead of re-testing the identical bytes —
                # scraper_analyzer's _escalate_strategy picks the next one,
                # or routes out honestly when exhausted.
                _bounce = _noop_strike1_ladder_bounce(state, update)
                if _bounce is not None:
                    _cur_strat = str(
                        (state.get("scraper_analysis") or {}).get("strategy") or ""
                    )
                    logger.warning(
                        "_invoke_code_writer: no-op strike 1 — draft unchanged; "
                        "spending a strategy-ladder rung instead of re-testing "
                        "identical code (strategy '%s' → scraper_analyzer, job %s)",
                        _cur_strat, job_id,
                    )
                    _log_event_row(
                        job_id, "code_writer",
                        f"[NO-OP LADDER BOUNCE] draft fingerprint {_new_fp[:12]} "
                        f"unchanged — strategy '{_cur_strat}' recorded as tried; "
                        f"scraper_analyzer spends the next ladder rung",
                    )
                    return Command(
                        goto="scraper_analyzer",
                        update={**update, **_bounce, "messages": []},
                    )
            else:
                # Draft changed (or nothing to compare yet) — reset the streak.
                update["noop_fix_cycles"] = 0
        except Exception as _noop_exc:
            logger.debug("_invoke_code_writer: no-op gate skipped: %s", _noop_exc)

        update["messages"] = []
        scraper_analysis = state.get("scraper_analysis") or {}
        strategy = scraper_analysis.get("strategy", "")
        if strategy:
            update["scraping_method"] = strategy
        # [job-82 D6] Route via Command — this node carries NO static out-edge
        # any more. With a registered static code_writer → code_tester edge,
        # LangGraph ran BOTH this destination and every failure Command's
        # destination in the same superstep, so the writer's dead-invocation
        # escalation ladder (scraper_analyzer bounce, human_approval, cleanup)
        # executed only as ghost siblings racing the doomed tester cycle.
        # Same contract as _route_after_execution.
        return Command(goto="code_tester", update=update)
    except Exception:
        _notify_phase(job_id, "code_writer", "failed")
        raise
    finally:
        clear_tool_context()




_PROBE_EXHAUSTION_STOP_REASONS = ("short_page", "no_next_link", "no_new_items")
# [job-316 citybeach] Page cap the discovery probe hands every --discover-only
# run (local env and browser_service env_overrides). The probe's verdict is
# "does this listing yield item URLs" — 3 pages answers that in ~1 min where a
# full 29-page walk blew the probe's 180s bound and left the Phase-2 gate
# blind on deep catalogues. src.listing_discovery honors it only when the
# caller passes no explicit max_pages.
_PROBE_DISCOVERY_PAGE_CAP = "3"


def _normalize_probe_stop_reason(stop_reason: str) -> str:
    """Graph-level mirror of the draft-side reclassification
    (src/listing_discovery): an exhaustion-flavored stop_reason on a ZERO-URL
    probe is the blocked signature, not a genuine catalog end — a real
    catalog-end requires having seen items. Reclassify to ``empty_first_page``
    so ``_discovery_coverage_failure`` arms and ``classify_test_failure`` lands
    on "strategy" (access problem → strategy ladder), never "refine".
    Hard reasons (navigate_error) and unknown reasons pass through untouched.
    """
    sr = str(stop_reason or "")
    if sr in _PROBE_EXHAUSTION_STOP_REASONS:
        return "empty_first_page"
    return sr


# [wave-37 W37-NEW-F] Sign-in-wall evidence markers, matched case-insensitively
# against the Phase-1 discovery failure text (traceback body included — the
# 652 goodreads redirect surfaced only as a URL inside the HTTPError line).
_AUTH_WALL_MARKERS = (
    "sign_in",
    "sign in to",
    "sign in",
    "signin",
    "log in",
    "log_in",
    "login",
    "create an account",
    "create_account",
    "password",
)


def classify_discovery_failure(text: str) -> str | None:
    """[wave-37 W37-NEW-F] Classify a Phase-1 discovery failure text as a
    SITE-side wall, or None when it is not one we can name.

    Prod 652 goodreads: discovery crashed on the login redirect and the job
    burned every remaining writer cycle "fixing" an unfixable wall — a
    sign-in requirement is the SITE's verdict on anonymous access, not a
    draft defect. Returns ``"auth_wall"`` when the text carries sign-in /
    login / create-account evidence; the tester's crash arm routes that to
    honest cleanup-fail instead of the writer fix cycle.
    """
    if not text:
        return None
    low = str(text).lower()
    if any(marker in low for marker in _AUTH_WALL_MARKERS):
        return "auth_wall"
    return None


def _probe_listing_candidates(state: dict) -> tuple[str, str]:
    """(primary, alternate) ``SCRAPER_LISTING_URL`` candidates for the Phase-1
    probe — [wave-61] the unified chain. Primary = URL-shaped search_criteria
    (job-72) → list_page job URL (job-310) → navigator promotion, demoted by
    the probe verdict when the primary is proven dead. Alternate = the rescue
    chain's first survivor: promotion → criteria → job URL (job-76: the
    list_page job URL was an ITEM page — as a listing it can only ever yield
    0; job-85: the navigator's verified promotion outranks the user's
    assertion once the primary is dead).
    """
    try:
        from agents.nodes.run_execution import resolve_listing_candidate

        primary, alt, _note = resolve_listing_candidate(state)
    except Exception:
        return "", ""
    if alt == primary:
        alt = ""
    return primary, alt


_NO_DISCOVERY_SOURCE_MARKER = "No --query, --category-url, or --listing-url provided"


def _probe_listing_env_candidate(state: dict, listing_override: str = "") -> str:
    """[wave-32 E1a] F17-walk the probe's ``SCRAPER_LISTING_URL`` chain.

    run_execution's candidate chain (run_execution.py:815-826) domain-guards
    EACH candidate and falls through to the next on a drop; the probe's C2
    mirror must do the same. The old ``override or primary or alt`` + nuke-
    the-whole-env-on-drop behavior (587) tested the draft's default discovery
    instead of the same-domain candidate it had. '' only when nothing
    survives; '' on the job's registrable means "cannot judge" — never gate.
    """
    primary, alt = _probe_listing_candidates(state)
    try:
        from agents.nodes.run_execution import _registrable_of

        _job_reg = _registrable_of(state.get("url", ""))
    except Exception:
        _job_reg = ""
    for _c in (listing_override, primary, alt):
        if not (isinstance(_c, str) and _c.strip()):
            continue
        if _job_reg:
            try:
                _c_reg = _registrable_of(_c)
            except Exception:
                _c_reg = ""
            if _c_reg and _c_reg != _job_reg:
                logger.warning(
                    "_probe_listing_env_candidate: F17 dropped cross-domain "
                    "candidate %s (job domain %s)", _c[:70], _job_reg,
                )
                continue
        return _c.strip()
    return ""


def _identity_snapshot(workspace_dir: str) -> dict[str, tuple[int, int]]:
    """[wave-22 C1] path → (mtime_ns, size) for the files a probe run can
    write (outputs, probe-persisted outputs, the draft's seed list).

    mtime floors GUESS which file a subprocess wrote — a window the tester's
    own sample or a sibling attempt can win. The snapshot makes ownership a
    set identity: a file the probe wrote is one that is NEW or CHANGED since
    the snapshot.
    """
    import glob as _glob

    snap: dict[str, tuple[int, int]] = {}
    # [wave-24 W24-2] discovered_urls_checkpoint.json joins the identity set:
    # a probe writes it (the templates checkpoint discovery), and owned-file
    # identity must see it like input_urls.json.
    for pattern in (
        "output_*.json", "probe_output_*.json", "input_urls.json",
        "discovered_urls_checkpoint.json",
    ):
        for p in _glob.glob(os.path.join(workspace_dir or "", pattern)):
            try:
                st = os.stat(p)
            except OSError:
                continue
            snap[os.path.abspath(p)] = (st.st_mtime_ns, st.st_size)
    return snap


def _probe_owned_files(
    snapshot: dict[str, tuple[int, int]], workspace_dir: str
) -> list[str]:
    """Paths that are NEW (absent from the snapshot) or CHANGED (stat pair
    differs) since ``snapshot`` — the files THIS probe attempt wrote."""
    owned: list[str] = []
    for p, now in _identity_snapshot(workspace_dir).items():
        if snapshot.get(p) != now:
            owned.append(p)
    return owned


def _probe_yield_dead(probe_yield: dict) -> bool:
    """[job-85 supercheapauto] Is this probe yield a DEAD listing?

    The shared predicate (``src.listing_discovery.listing_yield_failure``)
    treats a junk-only yield — a PDP-as-listing's 1 self link, raw count 1-2
    with no usable yield — the same as a raw zero. The old
    ``discovered_urls == 0`` check armed nothing for that class, so the probe
    blessed a listing execution could never crawl.

    [wave-22 C1] An INCONCLUSIVE stamp (blank coverage, no count) is never
    dead — blank evidence must not arm the zero-yield FAIL or the retry/
    escalation arms.
    """
    if probe_yield.get("inconclusive"):
        return False
    try:
        from src.listing_discovery import listing_yield_failure

        # [85-gap-c/wave-13] A --discover-only probe's ``coverage.found`` is 0
        # BY CONSTRUCTION (Phase 2 never ran), not a filter verdict. Passed
        # through verbatim, the predicate's found==0 arm reduces to
        # "discovered>2 + exhaustion stop ⇒ dead" — which declares a healthy
        # SMALL catalogue (job-85's own 2-page listing ends ``no_next_link``
        # with a real yield) a dead listing. Nulling it selects the
        # predicate's "no post-filter signal" arm: judge by raw yield only,
        # which is the only signal a probe has.
        _cov_pf = dict(probe_yield.get("coverage") or {})
        _cov_pf["found"] = None
        return listing_yield_failure({**probe_yield, "coverage": _cov_pf})
    except Exception:
        return int(probe_yield.get("discovered_urls") or 0) == 0


# [wave-94 B0/M4] Page-identity gate — documented tuning constant (a code
# constant, NOT an env kill switch; row in docs/env_knobs.md). A direct-lane
# fetch failure is INCONCLUSIVE, never dead (_probe_yield_dead doctrine).
_REUSE_IDENTITY_FETCH_TIMEOUT_S = 20


def _listing_path_related(requested_url: str, final_url: str) -> bool:
    """[wave-94 R19 #6 / M1] Path-relatedness of a listing redirect target.

    Normalize both URLs (strip query + fragment via urlsplit; strip one
    trailing slash, root stays ``/``). Related iff SAME host (www-stripped)
    AND one of:

    (i)   ``final_path == requested_path`` (query differences ignored);
    (ii)  DESCENDANT — ``final_path.startswith(requested_path + "/")``, with
          the root-listing special case ``requested_path == "/"`` matching
          any non-root ``final_path`` (a descendant of the submitted listing
          is always related);
    (iii) ANCESTOR at depth >= 1 — ``requested_path.startswith(final_path +
          "/")`` AND ``final_path not in ("", "/")`` (a non-root ancestor is
          related; the SITE ROOT or EMPTY final path is DEAD — the
          redirect-to-homepage class this gate exists to catch).

    NOTE (M1): a bare ``/``-segment prefix reading would make ``/`` related
    to EVERY path — exactly the wrong-page class the gate must flag.
    """
    from urllib.parse import urlsplit

    def _host(part) -> str:
        h = (part.hostname or "").lower()
        return h[4:] if h.startswith("www.") else h

    def _norm_path(p: str) -> str:
        if len(p) > 1:
            p = p.rstrip("/")
        return p or "/"

    rq = urlsplit(str(requested_url or ""))
    fn = urlsplit(str(final_url or ""))
    rq_host, fn_host = _host(rq), _host(fn)
    if not rq_host or rq_host != fn_host:
        return False
    rp, fp = _norm_path(rq.path), _norm_path(fn.path)
    if fp == rp:
        return True
    if rp == "/":
        # root listing: any non-root final path is a descendant of it
        return fp != "/"
    if fp.startswith(rp + "/"):
        return True
    if rp.startswith(fp + "/") and fp not in ("", "/"):
        return True
    return False


def _listing_identity_verdict(state, requested_url: str) -> dict | None:
    """[wave-94 B0/M4] ONE lightweight direct fetch that judges page IDENTITY
    (did the listing URL land on a DIFFERENT page?), reusing EXISTING
    machinery only: ``httpx.get(requested_url, follow_redirects=True,
    timeout=_REUSE_IDENTITY_FETCH_TIMEOUT_S)``. No new proxy ladder, no new
    client class. Runs ONCE, reuse-gated, inside the tester node's
    positive-probe branch — after B0 proved a live yield, so this judges
    identity, not reachability.

    Returns ``{"requested", "final_url", "status_code", "related"}``; ANY
    exception / non-2xx → ``None`` = INCONCLUSIVE, never dead (the
    ``_probe_yield_dead`` inconclusive doctrine). ``follow_redirects=True``
    is what makes ``resp.url`` the FINAL url — browser_service /probe-single
    does not carry it. Non-reuse states never fetch.
    """
    if (state.get("reuse_listing") or {}).get("stage") != "baseline":
        return None
    try:
        import httpx

        resp = httpx.get(
            requested_url,
            follow_redirects=True,
            timeout=_REUSE_IDENTITY_FETCH_TIMEOUT_S,
        )
        if not (200 <= int(resp.status_code) < 300):
            return None
        final_url = str(resp.url)
        related = _listing_path_related(requested_url, final_url)
        return {
            "requested": requested_url,
            "final_url": final_url,
            "status_code": int(resp.status_code),
            "related": bool(related),
        }
    except Exception:
        return None


def _apply_listing_identity_gate(state, report, verdict: dict) -> dict:
    """[wave-94 B0/M4] Synthesize the deterministic FAIL when the listing
    redirected to a path-unrelated page — the SAME shape the zero-yield arm
    builds, but HONEST about discovery: ``discovered_urls`` is KEPT (evidence
    not destroyed) and ``phases_tested.phase1_discovery`` stays True (the
    probe DID run). ``stop_reason="identity_mismatch"`` so routing and the
    decision artifact can tell this detector from B0's dead-yield."""
    related = bool(verdict.get("related"))
    if related:
        logger.info(
            "[LISTING-REUSE] identity gate PASSED for job %s — %s landed on a "
            "related path (%s)",
            state.get("job_id"), str(verdict.get("requested") or "")[:80],
            str(verdict.get("final_url") or "")[:120],
        )
        try:
            from agents.nodes.check_tracker import _merge_reuse_decision

            _merge_reuse_decision(str(state.get("site_slug") or ""), {
                "evidence": {"identity_gate": dict(verdict)}
            })
        except Exception:
            pass
        return report
    final_url = str(verdict.get("final_url") or "")
    report = report if isinstance(report, dict) else {}
    report["identity_gate"] = {
        "requested": verdict.get("requested"),
        "final_url": final_url,
        "status_code": verdict.get("status_code"),
        "related": False,
    }
    cov = dict(report.get("discovery_coverage") or {})
    cov["stop_reason"] = "identity_mismatch"
    report["discovery_coverage"] = cov
    report["overall_assessment"] = "FAIL"
    report["confidence_score"] = 0.0
    report["ready_for_execution"] = False
    msg = (
        "LISTING IDENTITY MISMATCH — the submitted listing "
        f"{str(verdict.get('requested') or '')[:120]} landed on "
        f"{final_url[:120] or 'an unrelated path'}, which is not a related "
        "path of it. The old listing's scraper cannot know this page's "
        "markup; the reuse baseline is refused and a full build will "
        "re-analyze the real page."
    )
    report.setdefault("issues", []).insert(
        0, {"severity": "high", "message": msg, "description": msg}
    )
    report["feedback_for_writer"] = (
        "PHASE-1 DISCOVERY YIELDED against a WRONG PAGE — the listing URL "
        "redirected to an unrelated path (identity gate).\nrequested="
        + str(verdict.get("requested") or "")
        + "\nfinal_url=" + final_url
        + "\nA reused scraper's discovery selectors were built for the "
        "PRIOR listing; this run needs a fresh strategy."
    )
    # phases_tested.phase1_discovery stays True — the probe DID run.
    report.setdefault("phases_tested", {}).setdefault("phase1_discovery", True)
    try:
        from agents.nodes.check_tracker import _log_reuse_row, _merge_reuse_decision

        slug = str(state.get("site_slug") or "")
        if slug:
            _merge_reuse_decision(slug, {
                "evidence": {
                    "identity_gate": {
                        "requested": verdict.get("requested"),
                        "final_url": final_url,
                        "status_code": verdict.get("status_code"),
                        "related": False,
                    }
                }
            })
        _log_reuse_row(
            state,
            "identity gate FAIL: {req} landed on {fin} (unrelated path) — "
            "baseline refused".format(
                req=str(verdict.get("requested") or "")[:120], fin=final_url[:120]
            ),
        )
    except Exception:
        pass
    return report


def _arm_listing_probe_verdict(state: dict, probe_yield, crashed: bool) -> dict | None:
    """[wave-61] Attempt-attributed zero-yield verdict on the injected listing.

    Arms the execution demotion ONLY when every leg holds (guardian R2/R5):
    the final probe yield is a clean-exit DEAD yield (``_probe_yield_dead`` —
    raw zero, empty_first_page, or junk-yield), the attempt ledger attributes
    that dead yield to the CURRENT primary candidate, and the first fallback
    candidate has NO dead attempt (demoting onto a proven-dead fallback is
    the 653-inverse — both-dead means no verdict). A crashed or inconclusive
    attempt is unknown, not dead: the 653 shape (PDP dead, promotion retry
    timed out) arms; a both-yields-zero shape does not.

    [wave-94] NOT armed on the listing-reuse baseline: the listing is the
    user's explicit ask — there is no demotion target, and arming a verdict
    would let the chains demote onto the stale listing the reuse lane
    suppresses.

    Returns the verdict dict for ``state["listing_probe_verdict"]`` or None.
    Un-attributed yields (no ledger) never arm — blind demotion is the
    hijack class the evidence gate exists to prevent.
    """
    if (state.get("reuse_listing") or {}).get("stage") == "baseline":
        logger.info(
            "[LISTING-REUSE] probe verdict not armed (reuse lane: the listing "
            "is the user's explicit ask — no demotion target)"
        )
        return None
    if crashed or not isinstance(probe_yield, dict):
        return None
    if not _probe_yield_dead(probe_yield):
        return None
    attempts = probe_yield.get("listing_attempts")
    if not isinstance(attempts, list) or not attempts:
        return None
    try:
        from agents.nodes.run_execution import (
            listing_fallback_chain,
            listing_primary_chain,
        )

        primary_chain = listing_primary_chain(state)
        if not primary_chain:
            return None
        dead_candidate = str(probe_yield.get("listing_candidate") or "").strip()
        if dead_candidate != str(primary_chain[0][0]).strip():
            return None
        dead_set = {
            str(_a.get("candidate") or "").strip()
            for _a in attempts
            if isinstance(_a, dict) and _a.get("dead") is True
        }
        if not dead_candidate or dead_candidate not in dead_set:
            return None
        for cand in listing_fallback_chain(state):
            c = str(cand or "").strip()
            if c and c not in dead_set:
                return {
                    "verdict": "zero_yield",
                    "candidate": dead_candidate,
                    "demotion_target": c,
                    "stop_reason": str(probe_yield.get("stop_reason") or ""),
                    "attempts": attempts,
                }
    except Exception:
        return None
    return None


def _probe_retry_warranted(state: dict, probe_yield: dict | None) -> bool:
    """Should the Phase-1 probe retry once on the navigator's listing?

    Only a CLEAN-EXIT DEAD YIELD on the primary candidate warrants it: a
    crash is a code bug (not a listing choice), a real yield means discovery
    works ([job-85] "real" means usable — a PDP's 1 junk link is dead, not
    working), and an inconclusive probe (timeout, dispatch failure) has no
    evidence either way. No distinct same-domain navigator listing → nothing
    better to try. F17 applies to the retry candidate too.
    """
    if not isinstance(probe_yield, dict) or not _probe_yield_dead(probe_yield):
        return False
    primary, alt = _probe_listing_candidates(state)
    if not primary or not alt or alt == primary:
        # primary is only set for list_page; other modes already ran on alt.
        return False
    try:
        from agents.nodes.run_execution import _registrable_of

        _job_reg = _registrable_of(primary)
        _alt_reg = _registrable_of(alt)
        if not (_job_reg and _alt_reg and _alt_reg == _job_reg):
            return False
    except Exception:
        return False
    return True


def _state_at_next_tier(state: dict) -> tuple[dict | None, str, str]:
    """[wave-19 T1.2] A COPY of ``state`` whose access recipe sits at the NEXT
    configured proxy tier — the shipped ``_escalate_tier_axis`` semantics
    (never downgrade, skip unconfigured tiers, no-op at residential) applied
    to the recipe the probe's T0.2 ``_stealth_env`` staging reads.

    Returns ``(None, "", previous_tier)`` when no higher tier is configured:
    the ladder is exhausted and a re-run would manufacture the same
    experiment twice.
    """
    analysis = state.get("scraper_analysis")
    if not isinstance(analysis, dict):
        analysis = {}
    recipe = analysis.get("access_recipe")
    previous = (
        str(recipe.get("proxy_tier") or "none")
        if isinstance(recipe, dict)
        else "none"
    )
    escalated = _escalate_tier_axis({"proxy_tier": previous})
    if not escalated:
        return None, "", previous
    next_tier = str(escalated.get("proxy_tier"))
    new_state = dict(state)
    new_analysis = dict(analysis)
    new_recipe = dict(recipe) if isinstance(recipe, dict) else {}
    # BOTH URL classes ride the escalated identity: a --discover-only probe
    # is pure discovery, so the escalation IS the experiment being tested.
    new_recipe["proxy_tier"] = next_tier
    new_recipe["discovery_proxy_tier"] = next_tier
    new_analysis["access_recipe"] = new_recipe
    new_analysis["proxy_tier"] = next_tier
    new_state["scraper_analysis"] = new_analysis
    return new_state, next_tier, previous


def _discovered_url_issues(urls, job_url: str) -> list[str]:
    """[wave-19 T1.9] Discovered-URL hygiene: URLs that are NOT absolute
    http(s) pointing at the job's own registrable domain.

    The myhouse class (local e2e job 332): listing nodes carry
    PROTOCOL-RELATIVE paths (``'//products/x'``) which survive
    ``urljoin(SITE_URL, ...)`` as ``https://products/x`` — the path's first
    segment silently becomes the netloc. Discovery then reports a healthy
    count while every execution fetch dies on a nonexistent host. Judged the
    same way the traverse contamination gate judges traversal results
    (registrable-domain ownership). No job URL / no resolver → no ownership,
    no flags (gate no-ops)."""
    try:
        from urllib.parse import urlsplit

        from experimental.nav_traversal.traversal import _registrable
    except Exception:
        return []
    job_reg = _registrable(job_url or "")
    if not job_reg:
        return []
    bad: list[str] = []
    for u in urls or []:
        s = u if isinstance(u, str) else str(u)
        parts = urlsplit(s.strip())
        if parts.scheme not in ("http", "https") or not parts.netloc:
            bad.append(s)
            continue
        if _registrable(s) != job_reg:
            bad.append(s)
    return bad


def _discovery_yield_hygiene(probe_yield: dict, urls, job_url: str) -> dict:
    """[wave-19 T1.9] A majority-malformed discovered-URL list DEADENS the
    probe yield: ``discovered_urls -> 0`` with ``stop_reason =
    'malformed_discovery_urls'`` so the deterministic zero-yield FAIL arm owns
    it (precise writer feedback instead of a 10-fetch execution burn) and the
    tier escalation still applies. Healthy majority / no url list / zero
    yield → unchanged."""
    if not isinstance(probe_yield, dict):
        return probe_yield
    try:
        if int(probe_yield.get("discovered_urls") or 0) <= 0:
            return probe_yield
    except (TypeError, ValueError):
        return probe_yield
    if not urls:
        return probe_yield  # url list unavailable — gate no-ops
    bad = _discovered_url_issues(urls, job_url)
    if len(bad) * 2 <= len(urls):
        return probe_yield
    dead = dict(probe_yield)
    dead["discovered_urls"] = 0
    dead["stop_reason"] = "malformed_discovery_urls"
    cov = dict(dead.get("coverage") or {})
    cov["hygiene"] = {
        "malformed": len(bad),
        "total": len(urls),
        "examples": [str(b)[:120] for b in bad[:3]],
    }
    dead["coverage"] = cov
    return dead


def _read_probe_discovered_urls(
    workspace_dir: str, pre_snapshot: dict[str, tuple[int, int]]
) -> list[str]:
    """URLs the probe's ``--discover-only`` run just wrote to the draft's
    ``input_urls.json``, bound by IDENTITY to the pre-probe snapshot (the
    seed file must be new or changed since it — a pre-probe seed list must
    never yield a verdict, mtime freshness alone can be laundered).
    Missing/stale/unreadable → [] (gate no-ops)."""
    import json as _json
    import os as _os

    path = _os.path.abspath(_os.path.join(workspace_dir, "input_urls.json"))
    try:
        now = _os.stat(path)
        if pre_snapshot.get(path) == (now.st_mtime_ns, now.st_size):
            return []
        with open(path, encoding="utf-8") as fh:
            data = _json.load(fh)
    except Exception:
        return []
    urls = data.get("urls") if isinstance(data, dict) else data
    return urls if isinstance(urls, list) else []


def _probe_phase1_discovery(
    slug: str, state: dict, job_id: int
) -> tuple[bool, str | None, dict | None]:
    """Probe the draft's Phase-1 discovery, retrying ONCE on the navigator's
    listing when the primary candidate yields zero, then ONCE at the next
    configured proxy tier. [wave-19 T1.2]

    [job-76 myhouse] The list_page job URL is tried first (job-310 contract),
    but when that URL is an ITEM page the probe tests a listing that can only
    ever yield 0 — while the navigator's promoted listing works. One retry,
    only on a clean-exit zero, only with a distinct same-domain navigator
    listing (see ``_probe_retry_warranted``).

    [job-324 myhouse] A dead yield after the listing arms means the draft
    cannot see the site AT ONE NETWORK IDENTITY — a throttled direct egress
    IP is not evidence about the higher tiers. One tier-escalation re-run at
    the same listing (recipe mutated → _stealth_env stages it); the attempt
    is recorded on the coverage, and dead at BOTH identities sets the
    FAIL-class ``all_tiers_blocked`` stop reason instead of a bare zero.
    """
    # [wave-24 W24-2] The three probe invocations below run through the
    # checkpoint-guarded wrapper: a probe that discovers 0 must not destroy
    # the real run's banked discovery checkpoint.
    # [wave-61 R2] attempt ledger — which candidate each attempt ran, so a
    # dead yield can be ATTRIBUTED before a demotion verdict arms (an
    # un-attributed yield never arms; a dead fallback vetoed the demotion).
    _attempts: list[dict] = []
    try:
        _cand_used = _probe_listing_env_candidate(state)
    except Exception:
        _cand_used = ""
    _current_candidate = _cand_used

    def _stamp_attempt(yield_: dict | None, crashed_: bool, candidate: str) -> None:
        _attempts.append({
            "candidate": str(candidate or "")[:300],
            "crashed": bool(crashed_),
            "dead": bool(
                not crashed_
                and isinstance(yield_, dict)
                and _probe_yield_dead(yield_)
            ),
            "inconclusive": not crashed_ and not isinstance(yield_, dict),
        })

    def _attach_ledger(yield_: dict | None, candidate: str) -> dict | None:
        if isinstance(yield_, dict):
            yield_["listing_candidate"] = str(candidate or "")[:300]
            yield_["listing_attempts"] = _attempts
        return yield_

    crashed, tb, probe_yield = _probe_phase1_discovery_checked(slug, state, job_id)
    _stamp_attempt(probe_yield, crashed, _current_candidate)
    _listing_used = ""
    if not crashed and _probe_retry_warranted(state, probe_yield):
        _primary, _alt = _probe_listing_candidates(state)
        logger.info(
            "_probe_phase1_discovery: primary listing yielded 0 (job %s) — "
            "retrying once with the navigator's listing %s",
            job_id, _alt[:80],
        )
        _listing_used = _alt
        _current_candidate = _alt
        crashed, tb, probe_yield = _probe_phase1_discovery_checked(
            slug, state, job_id, listing_override=_alt
        )
        _stamp_attempt(probe_yield, crashed, _alt)
    if (
        not crashed
        and isinstance(probe_yield, dict)
        and _probe_yield_dead(probe_yield)
    ):
        # [wave-20 T2] A draft whose coverage says ``ran_phase1: False``
        # never LOOKED (job 360 marimekko: its invented url_list mode gate
        # returned on the seed file). Escalating a network identity against
        # a fetch that never ran tests the SITE, not the CODE — and the
        # miss stamps ``all_tiers_blocked`` over a code bug. Skip the
        # escalation entirely and stamp the honest code verdict; decided
        # BEFORE ``_state_at_next_tier`` is consulted.
        _cov = probe_yield.get("coverage")
        if isinstance(_cov, dict) and _cov.get("ran_phase1") is False:
            logger.info(
                "_probe_phase1_discovery: draft SKIPPED its own Phase 1 "
                "(job %s) — no escalation against a fetch that never ran",
                job_id,
            )
            probe_yield["stop_reason"] = "phase1_skipped"
            _cov["stop_reason"] = "phase1_skipped"
            probe_yield["coverage"] = _cov
            return crashed, tb, _attach_ledger(probe_yield, _current_candidate)
        _esc_state, _next_tier, _prev_tier = _state_at_next_tier(state)
        if _esc_state is not None:
            logger.info(
                "_probe_phase1_discovery: dead at tier '%s' (job %s) — ONE "
                "identity-escalation re-run at tier '%s'",
                _prev_tier, job_id, _next_tier,
            )
            _esc_crashed, _esc_tb, _esc_yield = _probe_phase1_discovery_checked(
                slug, _esc_state, job_id, listing_override=_listing_used
            )
            _stamp_attempt(_esc_yield, _esc_crashed, _current_candidate)
            _annotation = {
                "attempted": True,
                "tier": _next_tier,
                "previous_tier": _prev_tier,
            }
            if _esc_crashed:
                # A crash at the higher tier is the same code; the honest
                # zero from the earlier run stands, annotated — the caller's
                # zero-yield gate fires on real evidence either way.
                _annotation["crashed"] = True
            elif isinstance(_esc_yield, dict):
                _annotation["still_dead"] = _probe_yield_dead(_esc_yield)
                if not _annotation["still_dead"]:
                    logger.info(
                        "_probe_phase1_discovery: tier '%s' ESCALATION "
                        "SUCCEEDED (job %s, discovered=%s)",
                        _next_tier, job_id, _esc_yield.get("discovered_urls"),
                    )
                    _esc_cov = dict(_esc_yield.get("coverage") or {})
                    _esc_cov["tier_escalation"] = _annotation
                    _esc_yield["coverage"] = _esc_cov
                    return _esc_crashed, _esc_tb, _attach_ledger(
                        _esc_yield, _current_candidate
                    )
            else:
                _annotation["inconclusive"] = True
            if isinstance(probe_yield, dict):
                _cov = dict(probe_yield.get("coverage") or {})
                _cov["tier_escalation"] = _annotation
                if _esc_crashed or (
                    _annotation.get("still_dead") or _annotation.get("inconclusive")
                ):
                    # Dead (or unproven) at BOTH identities — say so.
                    _cov["stop_reason"] = "all_tiers_blocked"
                    probe_yield["stop_reason"] = "all_tiers_blocked"
                probe_yield["coverage"] = _cov
    return crashed, tb, _attach_ledger(probe_yield, _current_candidate)


def _read_discovery_checkpoint(ws: str) -> dict | None:
    """[wave-24 W24-2] The workspace's discovery checkpoint, or None."""
    try:
        with open(
            os.path.join(ws or "", "discovered_urls_checkpoint.json"), encoding="utf-8"
        ) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _checkpoint_url_count(data: dict | None) -> int:
    """URLs banked in a checkpoint dict; -1 when absent (nothing to protect)."""
    if not isinstance(data, dict):
        return -1
    urls = data.get("urls")
    if isinstance(urls, list):
        return len(urls)
    try:
        return int(data.get("count") or 0)
    except (TypeError, ValueError):
        return 0


def _restore_zeroed_checkpoint(ws: str, pre: dict | None) -> None:
    """[wave-24 W24-2] Undo a probe's 0-URL checkpoint overwrite.

    The probe runs the draft with ``--discover-only``; a failing discovery
    makes the template checkpoint 0 URLs OVER the real run's banked
    checkpoint (394: 240-URL run → empty_render probe → checkpoint 0), and
    the next crash-retry resumes from empty. Restore the pre-probe content
    when the on-disk checkpoint now holds 0 URLs and the saved one held >0.
    """
    if _checkpoint_url_count(pre) <= 0:
        return
    if _checkpoint_url_count(_read_discovery_checkpoint(ws)) == 0:
        try:
            with open(
                os.path.join(ws, "discovered_urls_checkpoint.json"), "w", encoding="utf-8"
            ) as fh:
                json.dump(pre, fh)
            logger.info(
                "_restore_zeroed_checkpoint: probe zeroed the discovery "
                "checkpoint — pre-probe checkpoint (%d URLs) restored",
                _checkpoint_url_count(pre),
            )
        except Exception as exc:
            logger.debug("_restore_zeroed_checkpoint: restore failed: %s", exc)


def _probe_phase1_discovery_checked(slug, state, job_id, root: str | None = None, **kw):
    """[wave-24 W24-2] Checkpoint-guarded wrapper around the Phase-1 probe.

    Whatever the probe does to ``discovered_urls_checkpoint.json``, a banked
    >0-URL checkpoint from the real run survives it. ``root`` is injectable
    for tests; production resolves it from settings like every sibling.
    """
    if root is None:
        try:
            from django.conf import settings

            root = settings.PROJECT_ROOT
        except Exception:
            root = "."
    ws = os.path.join(root, "workspace", slug)
    _pre_ckpt = _read_discovery_checkpoint(ws)
    try:
        return _probe_phase1_discovery_once(slug, state, job_id, **kw)
    finally:
        _restore_zeroed_checkpoint(ws, _pre_ckpt)


def _probe_cache_note(state: dict) -> str:
    """[wave-32 A2] Read-only probe-cache state for the `[PROBE]` row.

    Answers "was the domain's cached verdict in play, and how old is it"
    (587 §6-Q5) WITHOUT the side effects the real reader has — no
    last_used_at touch, no expiry delete: this is telemetry, not a cache use.
    """
    try:
        from urllib.parse import urlparse

        from django.utils import timezone as _tz
        from scraper.models import ProbeCache

        _host = urlparse(state.get("url") or "").hostname
        if not _host:
            return "miss(no-url)"
        entry = ProbeCache.objects.filter(domain=_host).first()
        if not entry:
            return "miss"
        _age = (_tz.now() - entry.cached_at).total_seconds()
        return (
            f"hit age_s={int(_age)} method={entry.method} "
            f"akamai={entry.needs_akamai_bypass} captcha={entry.captcha_detected}"
        )
    except Exception:
        return "?"


def _probe_sessionlog_row(
    job_id: int,
    state: dict,
    outcome: str,
    rc,
    stderr: str,
    candidate: str,
    owned_files,
) -> None:
    """[wave-32 A2] One SessionLog row per smoke probe run.

    587's probe diagnosis lived only in container stdout; the job log — the
    thing an RCA actually reads — showed nothing. Row carries rc, the stderr
    tail, the resolved listing candidate, the owned-output detection count,
    and the domain's probe-cache state (A2 covers D-A1/D-A3 + the cache
    question; output-detection 0 vs >1 is recorded for D-A2's blind spot).
    """
    try:
        _names = (
            ",".join(os.path.basename(p) for p in owned_files[:3])
            if owned_files
            else "-"
        )
        _stderr_tail = (stderr or "").strip()[-200:].replace("\n", " | ")
        _probe_cache_state = _probe_cache_note(state or {})
        _log_event_row(
            job_id,
            "probe",
            (
                f"[PROBE] outcome={outcome} rc={rc if rc is not None else '-'} "
                f"candidate={(candidate or '<draft default>')[:80]} "
                f"owned_outputs={len(owned_files) if owned_files is not None else '-'} "
                f"({_names}) cache={_probe_cache_state} "
                f"stderr={_stderr_tail}"
            ),
        )
    except Exception:
        pass


def _probe_phase1_discovery_once(
    slug: str, state: dict, job_id: int, listing_override: str = ""
) -> tuple[bool, str | None, dict | None]:
    """One ``--discover-only`` probe run of the draft's Phase-1 discovery.

    ``listing_override`` (the retry path) replaces the candidate chain's
    primary — the F17 domain guard still applies. See
    ``_probe_phase1_discovery`` for the contract.

    Returns ``(crashed, traceback_tail, probe_yield)``. ``probe_yield`` is a
    dict (``discovered_urls``, ``stop_reason``, ``coverage``) ONLY when a fresh
    output file was written by THIS probe run (mtime floor — never a stale
    artifact); timeouts / unsupported flags / no fresh output are inconclusive
    (``crashed=False, probe_yield=None``) — we don't fail on slow or opaque
    discovery.
    """
    if not slug:
        return False, None, None
    # Only jobs with a discovery phase (nav modes); url_list has no Phase 1.
    if state.get("input_mode") not in ("search_term", "list_page", "navigation"):
        return False, None, None
    import subprocess

    try:
        root = _get_project_root()
        draft = os.path.join(root, "workspace", slug, "scraper_draft.py")
        if not os.path.isfile(draft):
            return False, None, None
        # Only probe if the draft actually supports --discover-only (static AST check).
        from agents.nodes.run_execution import _accepted_cli_flags

        accepted = _accepted_cli_flags(draft)
        if accepted is not None and "discover-only" not in accepted:
            return False, None, None
        # C2: mirror run_execution's SCRAPER_LISTING_URL candidate chain so the
        # probe tests the listing execution will actually use (job 310: for
        # list_page the JOB URL outranks the navigator's promotion; F17
        # domain-guards everything). The retry passes listing_override to test
        # the navigator's promotion after the primary yielded zero (job-76).
        # [wave-32 E1a] the F17 guard walks the chain with fall-through — a
        # dropped candidate must not null the whole env (587).
        _probe_env_candidate = _probe_listing_env_candidate(state, listing_override)
        # T0.2 (wave-19, job 324): the probe must test EXECUTION's identity —
        # the gate used to run bare os.environ while the real run rides the
        # recipe's proxy tiers, so a draft that would have succeeded under its
        # measured recipe was condemned by a direct-only probe. Same-tier
        # recipes stage nothing (_stealth_env's own rule) → legacy env unchanged.
        from agents.nodes.run_execution import _stealth_env

        _probe_env = {
            **os.environ,
            **_stealth_env(state),
            "SCRAPER_DISCOVERY_MAX_PAGES": _PROBE_DISCOVERY_PAGE_CAP,
        }
        if _probe_env_candidate:
            _probe_env["SCRAPER_LISTING_URL"] = _probe_env_candidate
        logger.info(
            "_probe_phase1_discovery: running --discover-only (job %s, listing=%s)",
            job_id, (_probe_env_candidate or "<draft default>")[:80],
        )
        # [wave-30 W30-5] Flag parity with run_execution: the smoke tests the
        # flag set execution will pass — --fresh-discovery only for Phase-1
        # modes (the W30-4 predicate; one decision, two consumers).
        from agents.nodes.run_execution import _wants_fresh_discovery

        probe_args = ["--discover-only"]
        if _wants_fresh_discovery(str(state.get("input_mode") or "")):
            probe_args.append("--fresh-discovery")
        _probe_started = time.time()
        # [wave-22 C1] Identity binding: snapshot the workspace BEFORE the run
        # so the output selection below is a set identity (new-or-changed),
        # not an mtime window the tester's sample or a sibling attempt can win.
        _ws = os.path.join(root, "workspace", slug)
        _pre_snap = _identity_snapshot(_ws)
        # Browser scrapers (Playwright/Selenium) can ONLY run in browser_service —
        # celery-worker has neither installed. Running the draft directly here
        # ModuleNotFoundError-crashes every browser draft, which route_after_testing
        # reads as "playwright failed (no items)" → wrong strategy switch. Mirror
        # run_scraper's dispatch: browser draft → browser_service /scrape; else local.
        from agents.tools.shell_tools import (
            _get_browser_service_url,
            _scraper_needs_browser,
        )

        if _scraper_needs_browser(draft):
            import httpx

            try:
                # Stateless /scrape: read the local draft source, POST it.
                try:
                    with open(draft, encoding="utf-8", errors="replace") as _pf:
                        _draft_source = _pf.read()
                except OSError:
                    _draft_source = ""
                # Read sibling files (discovery_config.json) for staging
                _probe_extra = {}
                for _sf in ("input_urls.json", "discovery_config.json"):
                    _sp = os.path.join(os.path.dirname(draft), _sf)
                    if os.path.isfile(_sp):
                        try:
                            with open(_sp, encoding="utf-8", errors="replace") as _fh:
                                _probe_extra[_sf] = _fh.read()
                        except OSError:
                            pass
                resp = httpx.post(
                    f"{_get_browser_service_url()}/scrape",
                    json={
                        "scraper_source": _draft_source,
                        "scraper_name": os.path.basename(draft),
                        "extra_files": _probe_extra,
                        "args": probe_args,
                        "timeout": 180,
                        "max_retries": 1,
                        # C2: execution-conditions listing for browser drafts too.
                        # The page cap rides along so browser drafts probe fast
                        # for the same reason local ones do.
                        **({"env_overrides": {
                            **_stealth_env(state),
                            **({"SCRAPER_LISTING_URL": _probe_env_candidate}
                               if _probe_env_candidate else {}),
                            "SCRAPER_DISCOVERY_MAX_PAGES": _PROBE_DISCOVERY_PAGE_CAP,
                        }}),
                    },
                    timeout=180 + 60,
                )
                resp.raise_for_status()
                result = resp.json()
                rc = result.get("returncode", 0)
                stderr = result.get("stderr") or ""
                # T2.1: stdout used to be discarded on both paths.
                _stdout = result.get("stdout") or ""
                # [wave-22 C1] The runner's contract: "output_content — full
                # output JSON text (caller persists it)". Persist it to a
                # probe_-PREFIXED file so the identity selection below can
                # bind to THIS run; an output_*.json name would be re-selected
                # by run_execution's _find_newest_output and leak a probe
                # artifact into a real run's verdict.
                _oc = result.get("output_content") or ""
                if _oc:
                    try:
                        _oc_path = os.path.join(
                            _ws, f"probe_output_{int(_probe_started * 1000)}.json"
                        )
                        with open(_oc_path, "w", encoding="utf-8") as _oc_fh:
                            _oc_fh.write(_oc)
                    except OSError as _oc_exc:
                        logger.debug(
                            "_probe_phase1_discovery: output_content persist "
                            "failed: %s", _oc_exc,
                        )
            except Exception as exc:
                logger.warning(
                    "_probe_phase1_discovery: browser_service dispatch failed (%s) — inconclusive",
                    exc,
                )
                _probe_sessionlog_row(
                    job_id, state, "dispatch_failed", None, str(exc)[:200],
                    _probe_env_candidate, None,
                )
                return False, None, None
        else:
            proc = subprocess.run(
                ["python3", draft] + probe_args,
                cwd=os.path.join(root, "workspace", slug),
                capture_output=True, text=True, timeout=180,
                env=_probe_env,
            )
            rc = proc.returncode
            stderr = proc.stderr or ""
            _stdout = proc.stdout or ""
        if rc != 0 and "Traceback" in stderr:
            lines = stderr.strip().splitlines()
            tail = "\n".join(lines[-12:]) if lines else stderr[:800]
            logger.warning(
                "_probe_phase1_discovery: CRASHED (job %s, rc=%s):\n%s",
                job_id, rc, tail,
            )
            _probe_sessionlog_row(
                job_id, state, "crashed", rc, tail, _probe_env_candidate, None,
            )
            return True, tail, None
        # argparse exit(2) carries NO Traceback — without this hook the probe
        # silently passed a draft whose CLI rejects the execution flags
        # (CLI-contract plan v2 hand-off). Treat it as a crash with the
        # unrecognized-argument list in the tail.
        if rc == 2 and "unrecognized arguments" in stderr:
            tail = stderr.strip()[-800:]
            logger.warning(
                "_probe_phase1_discovery: ARGPARSE REJECTED execution flags "
                "(job %s): %s",
                job_id, tail,
            )
            _probe_sessionlog_row(
                job_id, state, "argparse_rejected", rc, tail,
                _probe_env_candidate, None,
            )
            return True, tail, None
        # [wave-32 A1] `OK` is reserved for rc == 0. A nonzero exit without a
        # crash signature (587: rc=1 "No --query, --category-url, or
        # --listing-url provided") previously logged "OK" and dropped stderr —
        # the probe had the diagnosis and threw it away. Return contract is
        # unchanged (still inconclusive); only the evidence survives now.
        if rc != 0:
            _tail = (stderr or "").strip()[-800:]
            logger.warning(
                "_probe_phase1_discovery: exit=%s rc=%s (no crash signature) "
                "(job %s): %s",
                rc, rc, job_id, _tail,
            )
            # [wave-32 C1] The template's no-discovery-source exit IS a
            # diagnosis, not an inconclusive shrug (587: rc=1 "No --query,
            # --category-url, or --listing-url provided" kept the job burning
            # retries on a draft whose discovery trigger never fired). Route
            # into the crashed force-FAIL arm: crashed=True disables the
            # listing/tier retries (correct — the missing CLI source is
            # transport-independent) and the tail carries the marker into
            # feedback_for_writer. Audit (critique f10): only the two
            # two-phase templates emit the marker, both sys.exit(1); every
            # other nonzero-no-traceback shape stays inconclusive.
            if _NO_DISCOVERY_SOURCE_MARKER in (stderr or ""):
                _probe_sessionlog_row(
                    job_id, state, "no_discovery_source", rc, _tail,
                    _probe_env_candidate, None,
                )
                return True, (
                    f"draft exited rc={rc} with NO discovery source: "
                    f"{_NO_DISCOVERY_SOURCE_MARKER}. The discovery trigger "
                    "never reached main() — wire SCRAPER_LISTING_URL / "
                    "--listing-url and the execution flags before touching "
                    "selectors."
                ), None
        else:
            logger.info(
                "_probe_phase1_discovery: OK (job %s, rc=%s)", job_id, rc
            )
        # [job-65 citybeach] Read THIS probe's yield from the output file it
        # just wrote (mtime floor — a pre-probe artifact must never yield a
        # verdict). Every two-phase template emits
        # metadata.discovery_coverage.{discovered_urls, stop_reason}; on a
        # --discover-only run ``found`` is 0 by construction, so the yield is
        # ``discovered_urls`` (int; some templates emit a list).
        probe_yield: dict | None = None
        _owned: list = []
        try:
            # [wave-22 C1] The probe's output is the file that is NEW or
            # CHANGED since the pre-run snapshot — a set identity, not the
            # old mtime window (which the tester's own 5-item sample or a
            # sibling attempt could win, condemning a healthy listing as
            # dead). More than one candidate means the evidence is ambiguous:
            # inconclusive, never a guess.
            _owned = [
                p
                for p in _probe_owned_files(_pre_snap, _ws)
                if os.path.basename(p).startswith(("output_", "probe_output_"))
            ]
            _probe_out = ""
            if len(_owned) > 1:
                logger.warning(
                    "_probe_phase1_discovery: %d candidate outputs changed "
                    "during the probe (%s) — ambiguous, yield inconclusive "
                    "(job %s)",
                    len(_owned),
                    [os.path.basename(p) for p in _owned][:3],
                    job_id,
                )
            elif _owned:
                _probe_out = _owned[0]
            if _probe_out:
                _cov = _read_discovery_coverage(_probe_out) or {}
                if not _cov or "discovered_urls" not in _cov:
                    # [wave-22 C1] Blank coverage is an INCONCLUSIVE stamp,
                    # never discovered_urls=0 — blank evidence must not arm
                    # the zero-yield FAIL.
                    probe_yield = {
                        "discovered_urls": None,
                        "stop_reason": "inconclusive_blank_coverage",
                        "coverage": dict(_cov),
                        "inconclusive": True,
                    }
                    logger.info(
                        "_probe_phase1_discovery: blank coverage in %s — "
                        "yield inconclusive (job %s)",
                        os.path.basename(_probe_out), job_id,
                    )
                else:
                    _disc = _cov.get("discovered_urls")
                    if isinstance(_disc, list):
                        _disc = len(_disc)
                    try:
                        _disc_n = int(_disc or 0)
                    except (TypeError, ValueError):
                        _disc_n = 0
                    _sr = str(_cov.get("stop_reason") or "")
                    probe_yield = {
                        "discovered_urls": _disc_n,
                        "stop_reason": _sr,
                        "coverage": dict(_cov),
                    }
                logger.info(
                    "_probe_phase1_discovery: discovered=%s stop_reason=%s "
                    "(probe output %s, stdout tail: %r)",
                    probe_yield.get("discovered_urls"),
                    probe_yield.get("stop_reason") or "?",
                    os.path.basename(_probe_out),
                    _stdout.strip()[-200:],
                )
                # [wave-19 T1.9] Hygiene: the probe counts URLs, never their
                # SHAPE. A majority-malformed list (myhouse '//products/x' →
                # 'https://products/x') must deaden the yield HERE — not burn
                # execution's fetches on a nonexistent host. The url list is
                # the draft's own fresh input_urls.json, identity-bound to
                # the pre-run snapshot [wave-22 C1].
                try:
                    _hy_urls = _read_probe_discovered_urls(_ws, _pre_snap)
                    if _hy_urls and probe_yield and not probe_yield.get("inconclusive"):
                        probe_yield = _discovery_yield_hygiene(
                            probe_yield, _hy_urls, state.get("url") or ""
                        )
                        if probe_yield.get("stop_reason") == "malformed_discovery_urls":
                            logger.error(
                                "_probe_phase1_discovery: HYGIENE — majority of "
                                "discovered URLs fail shape/domain checks (job %s, "
                                "examples=%s) — yield deadened",
                                job_id,
                                (probe_yield.get("coverage", {}).get("hygiene", {}).get("examples") or [])[:2],
                            )
                except Exception:
                    pass
            else:
                logger.info(
                    "_probe_phase1_discovery: no fresh probe output — yield "
                    "inconclusive (job %s)", job_id,
                )
        except Exception as _pexc:
            logger.debug("_probe_phase1_discovery: coverage read skipped: %s", _pexc)
        _probe_sessionlog_row(
            job_id, state,
            "no crash signature" if rc != 0 else "ok",
            rc, stderr, _probe_env_candidate, _owned,
        )
        return False, None, probe_yield
    except subprocess.TimeoutExpired:
        logger.info(
            "_probe_phase1_discovery: timed out (job %s) — inconclusive", job_id
        )
        _probe_sessionlog_row(
            job_id, state, "timeout", None, "", _probe_env_candidate, None,
        )
    except Exception as exc:
        logger.warning("_probe_phase1_discovery: errored (job %s): %s", job_id, exc)
    return False, None, None


def _draft_moved_during_test(entry_fp: str, exit_fp: str) -> bool:
    """[wave-24 W24-1] True when the draft changed while the tester ran.

    A verdict rendered on a draft that no longer exists is unproven — prod
    395: the leaked writer's ``edit_file`` landed 2s into the tester's browser
    run. Empty fingerprints (draft absent at either end) are NOT a mutation:
    the absent-draft guard owns that case.
    """
    return bool(entry_fp and exit_fp and entry_fp != exit_fp)


def _coverage_yield_count(cov: dict) -> int:
    """Best-effort URL/item yield of a discovery_coverage block, across the
    key vocabularies templates emit (``found`` / ``discovered_urls``)."""
    if not isinstance(cov, dict):
        return 0
    for key in ("found", "discovered_urls"):
        val = cov.get(key)
        if isinstance(val, list):
            return len(val)
        try:
            n = int(val or 0)
        except (TypeError, ValueError):
            continue
        if n:
            return n
    return 0


def _zero_yield_coverage_update(report: dict, probe_cov: dict) -> tuple[dict, str]:
    """[wave-24 W24-2] Evidence-strength guard for the tester's zero-yield arm.

    Returns ``(coverage_block_to_publish, writer_note)``. When THIS attempt's
    own run already produced discovery coverage with a positive yield
    (attached from its output by _attach_discovery_coverage), that is the
    STRONGER evidence — keep it live and let the caller stash the probe's
    zero under ``probe_discovery_coverage`` (394: a 240-URL run followed by
    an empty_render probe must not read as a 0-URL failure). A run with no
    or zero coverage publishes the probe block — today's behavior.
    """
    prior = report.get("discovery_coverage") if isinstance(report, dict) else None
    prior_strong = _coverage_yield_count(prior) > 0
    if prior_strong and isinstance(probe_cov, dict):
        note = (
            " NOTE: this attempt's own run reported a positive discovery "
            f"yield ({_coverage_yield_count(prior)} URLs, stop_reason="
            f"{prior.get('stop_reason')}) — the probe contradicts the run; "
            "judge against both blocks (probe block: probe_discovery_coverage)."
        )
        return prior, note
    return (probe_cov if isinstance(probe_cov, dict) else {}), ""


def _access_wall_update(
    state: ScrapeState,
    stop_reason: str,
    probe_zero_is_live_block: bool,
    report: dict | None,
) -> dict[str, Any]:
    """[wave-24 W24-3] State fragment feeding the router's access-wall ×2
    early terminal.

    Access-class stop reasons (throttling, tier blocks, render walls) are
    INFRA failures no writer cycle can fix, but routing functions cannot
    mutate state — so the tester's zero-yield arm counts them here and lets
    route_after_testing terminalize on the ×2. A stop only counts when the
    probe's zero IS the live coverage block: a zero stashed under stronger
    run evidence (W24-2) means the run proved its discovery works. Escape,
    once per job (cap 1, mirroring ``remediation_grace_used``): a concrete
    scraper-target diagnosis — the same bar the wave-20 T1 classifier applies
    — resets the counter for one real fix window. ``target: "strategy"``
    NEVER escapes (393 cycle-2 rode exactly such a diagnosis on a BS-429
    into a second pointless writer cycle).
    """
    from .nodes.route_after_testing import (
        _ACCESS_WALL_STOP_REASONS,
        _remediation_scraper_diagnosis,
    )

    if stop_reason not in _ACCESS_WALL_STOP_REASONS or not probe_zero_is_live_block:
        return {}
    prior = int(state.get("access_wall_cycles") or 0)
    escape_used = int(state.get("access_wall_escape_used") or 0)
    diagnosis = _remediation_scraper_diagnosis(
        report if isinstance(report, dict) else {}
    )
    if diagnosis and escape_used < 1:
        return {
            "access_wall_cycles": 0,
            "access_wall_all_throttled": False,
            "access_wall_escape_used": escape_used + 1,
        }
    return {
        "access_wall_cycles": prior + 1,
        "access_wall_all_throttled": (
            (prior == 0 or bool(state.get("access_wall_all_throttled")))
            and stop_reason == "navigate_throttled"
        ),
    }


def _sanitize_pass_verdict(report: dict) -> dict:
    """[wave-37 W37-NEW-B] A PASS over zero real extracted items is not a PASS.

    Prod 672: the tester emitted PASS conf 0.25 with nothing extracted; the
    exhausted arm refused execution (correct) and the job died ON A PASS.
    Force-FAIL the shape at the report boundary (wave-22 B4 idiom: keep the
    tester's own confidence in phase2_confidence so routing can tell a tester
    PASS from a sanitizer override). The working-scraper-rescue arm
    (route_after_testing real-items gate) then behaves: PASS ⇒ items exist
    ⇒ rescue routes to run_execution.
    """
    if not isinstance(report, dict):
        return report
    if str(report.get("overall_assessment") or "").strip().upper() != "PASS":
        return report
    from .tools.browser_http import report_extracted_items

    if report_extracted_items(report) > 0:
        return report
    report["phase2_confidence"] = report.get("confidence_score")
    report["overall_assessment"] = "FAIL"
    report["confidence_score"] = 0.0
    report["ready_for_execution"] = False
    report.setdefault("issues", []).insert(0, {
        "issue_type": "false_pass",
        "message": (
            "PASS verdict carried zero extracted items — sanitizer forced "
            "FAIL [wave-37 W37-NEW-B]; fix the extraction or the emission "
            "filter."
        ),
        "description": (
            "PASS verdict carried zero extracted items — sanitizer forced FAIL."
        ),
    })
    return report


def _invoke_code_tester(state: ScrapeState, config: RunnableConfig) -> dict[str, Any]:
    job_id = state.get("job_id", 0)
    retry_count = state.get("test_retry_count", 0)
    _notify_phase(job_id, "code_tester", "running")
    if retry_count > 0:
        try:
            from scraper.models import Step

            note = "FINAL retry" if retry_count == FINAL_RETRY_SENTINEL else f"Retry cycle {retry_count}"
            Step.objects.filter(job_id=job_id, phase="testing").update(notes=note)
        except Exception:
            pass
    # _check_strategy_mismatch REMOVED (Fix B): with Phase 2 prompts, code_writer
    # emits the correct Playwright strategy unaided — verified via run_node
    # code_writer --no-patches (0 seleniumbase). The deterministic pre-test guard
    # no longer fires; strategy drift is handled by the normal test→retry loop.
    set_tool_context(dict(state), agent_name="code_tester")
    # [B1.2/wave-13] Draft-presence guard at tester entry. A missing or
    # unparseable draft turns the whole invocation into a pre-ordained
    # "No such file" absent-draft cycle — a window burned on a filesystem
    # race, not on the code. Restore the job's own FM-archived draft FIRST;
    # only count absence when the restore cannot save the run. The counter
    # feeds route_after_testing's absent arm (reset on a parseable draft,
    # incremented on absence) because routing functions cannot mutate state.
    _te_absent = 0
    _te_draft = ""
    try:
        from .draft_safety import draft_parses, restore_job_draft

        _te_slug = state.get("site_slug", "")
        _te_draft = (
            os.path.join(_get_project_root(), "workspace", _te_slug, "scraper_draft.py")
            if _te_slug else ""
        )
        if _te_draft and not draft_parses(_te_draft):
            _te_restored = restore_job_draft(
                _get_project_root(), _te_slug, state.get("job_id", 0)
            )
            if _te_restored:
                logger.warning(
                    "_invoke_code_tester: draft absent/unparseable at entry — "
                    "restored job archive copy %s", _te_restored,
                )
        if not (_te_draft and draft_parses(_te_draft)):
            _te_absent = int(state.get("draft_absent_count") or 0) + 1
            logger.error(
                "_invoke_code_tester: NO parseable draft at entry (absent %d) "
                "— the tester will run against a missing file (job %s)",
                _te_absent, job_id,
            )
    except Exception as _te_exc:
        logger.warning("_invoke_code_tester: draft entry guard failed: %s", _te_exc)
    # [wave-37 W37-NEW-D] ONE deterministic ladder repair BEFORE the window is
    # spent: a nav-mode HTTP draft whose proxy wiring was stripped (prod
    # 628/623/600) otherwise burns a full tester window on a guaranteed
    # force-FAIL plus a writer fix cycle for a mechanical defect. Runs BEFORE
    # the entry fingerprint so the repaired bytes are what this pass tests
    # (a post-fingerprint write would stamp the verdict unproven). Budget 1
    # per job via state.ladder_repairs — the second violation keeps today's
    # honest path (tester force-FAIL → writer directive → execution refusal).
    _lr_repaired_here = False
    try:
        if (
            _te_draft
            and int(state.get("ladder_repairs") or 0) < 1
        ):
            from .draft_safety import repair_ladder_violation, uc_probe_signal

            _lr_sa = state.get("scraper_analysis")
            _lr_strategy = (
                (_lr_sa.get("strategy") or "") if isinstance(_lr_sa, dict) else ""
            )
            with open(_te_draft, encoding="utf-8", errors="replace") as _lr_fh:
                _lr_src = _lr_fh.read()
            # [wave-91] the uc exemption rides the explicit probe_method kwarg
            # (the gate functions take no state — uc_probe_signal derives it).
            _lr_new = repair_ladder_violation(
                _lr_src, _lr_strategy, probe_method=uc_probe_signal(state)
            )
            if _lr_new and _lr_new != _lr_src:
                with open(_te_draft, "w", encoding="utf-8") as _lr_fh:
                    _lr_fh.write(_lr_new)
                _lr_repaired_here = True
                logger.warning(
                    "_invoke_code_tester: ladder violation repaired at entry "
                    "(job %s, strategy=%s) — proxied requests call sites "
                    "re-injected; this pass tests the repaired draft",
                    job_id, _lr_strategy or "unknown",
                )
    except Exception as _lr_exc:
        logger.warning(
            "_invoke_code_tester: ladder repair check failed (job %s): %s",
            job_id, _lr_exc,
        )
    # [wave-50 T5d] ONE deterministic algolia-gate repair BEFORE the window is
    # spent: a prescribed job's writer can gut `_discover_phase1` (job 488
    # kept the NAME and deleted the pre-step — 5 nav links shipped as
    # products). Same doctrine as the ladder repair above: splice costs ~0,
    # a force-FAIL plus a writer fix cycle burns a full tester window. Budget
    # 1 per job via state.gate_repairs — the second violation keeps today's
    # honest path. Runs BEFORE the entry fingerprint so the repaired bytes
    # are what this pass tests.
    _gr_repaired_here = False
    try:
        if _te_draft and int(state.get("gate_repairs") or 0) < 1:
            from .draft_safety import (
                algolia_gate_prescribed,
                repair_algolia_gate_violation,
            )

            if algolia_gate_prescribed(state):
                _gr_strategy = (
                    (state.get("scraper_analysis") or {}).get("strategy") or ""
                    if isinstance(state.get("scraper_analysis"), dict) else ""
                )
                _gr_tpl_name = (
                    "requests_scraper.py"
                    if _gr_strategy == "http_requests"
                    else "http_navigation_scraper.py"
                )
                _gr_tpl_path = os.path.join(
                    _get_project_root(), "templates", _gr_tpl_name
                )
                if os.path.isfile(_gr_tpl_path):
                    with open(_te_draft, encoding="utf-8", errors="replace") as _gr_fh:
                        _gr_src = _gr_fh.read()
                    with open(_gr_tpl_path, encoding="utf-8") as _gr_tf:
                        _gr_new = repair_algolia_gate_violation(
                            _gr_src, _gr_tf.read()
                        )
                    if _gr_new and _gr_new != _gr_src:
                        with open(_te_draft, "w", encoding="utf-8") as _gr_fh:
                            _gr_fh.write(_gr_new)
                        _gr_repaired_here = True
                        logger.warning(
                            "_invoke_code_tester: algolia-gate repair applied "
                            "at entry (job %s, strategy=%s, template=%s) — "
                            "the writer's gutted _discover_phase1 spliced back",
                            job_id, _gr_strategy or "unknown", _gr_tpl_name,
                        )
    except Exception as _gr_exc:
        logger.warning(
            "_invoke_code_tester: gate repair check failed (job %s): %s",
            job_id, _gr_exc,
        )
    # [wave-24 W24-1] Fingerprint the draft AT ENTRY (after the presence guard
    # may have restored it — this is exactly what the tester will run). If the
    # exit fingerprint differs, the draft moved under the live test and the
    # verdict is stamped unproven (route_after_testing spends one re-test).
    _w24_entry_fp = ""
    try:
        if _te_draft:
            from .nodes.route_after_testing import draft_file_fp

            _w24_entry_fp = draft_file_fp(_te_draft)
    except Exception as _w24_exc:
        logger.debug("_invoke_code_tester: entry fingerprint failed: %s", _w24_exc)
    # [wave-22 B2] Does this invocation ENTER with the forced-re-test
    # signature — the on-disk draft differs from the last JUDGED one, the
    # allowance is unspent, and the wall arm is not hot? If so, this pass
    # spends the job's ONE forced re-test, win or lose: a forced pass that
    # dies must not leave the router's allowance intact (it would re-bounce
    # here on every terminal). Uses the router's own draft_file_fp so both
    # sides hash identically by construction.
    _b2_forced = False
    try:
        from .nodes.route_after_testing import draft_file_fp as _b2_fp

        _b2_prev = str(state.get("last_tested_draft_fp") or "")
        _b2_cur = _b2_fp(_te_draft) if _te_draft else ""
        _b2_forced = bool(
            _b2_prev
            and _b2_cur
            and _b2_cur != _b2_prev
            and int(state.get("forced_retest_count") or 0) < 1
            and int(state.get("tester_wall_clock_timeouts") or 0) < 2
        )
    except Exception as _b2_exc:
        logger.debug("_invoke_code_tester: B2 signature check failed: %s", _b2_exc)
    # [wave-16 B3] Pre-flight: bounded wait for browser_service health BEFORE
    # the agent invocation. A blip self-heals inside the window; a real outage
    # skips the invocation (the tester's browser run could only die against a
    # dead gateway) and stamps the park detail — route_after_testing sees the
    # flag ABOVE its no-report arms and parks the job (non-terminal,
    # beat-resumed). This node must not Command-route (D6 union trap), so the
    # router owns the destination.
    try:
        from .tools.browser_http import PREFLIGHT_MAX_WAIT_S as _CT_PFW
        from .tools.browser_http import wait_for_browser_service as _ct_preflight

        if not _ct_preflight():
            logger.error(
                "_invoke_code_tester: browser_service unhealthy before testing "
                "(waited %ds for /health) — skipping invocation, parking (job %s)",
                int(_CT_PFW), job_id,
            )
            # [wave-33 E1] the skip counter lives WEBAPP-side — browser-service
            # never sees these, so its own telemetry would silently read zero.
            try:
                from .tools.browser_http import record_browser_tester_skip

                record_browser_tester_skip("preflight_unhealthy")
            except Exception:
                pass
            return {
                "messages": [],
                "browser_unavailable_detail": (
                    f"browser_service unhealthy before testing "
                    f"(waited {int(_CT_PFW)}s for /health)"
                ),
                # [wave-40 T1 guard 4] The counter is declared now (it used to
                # be stripped, so this reset was a no-op). Reset it at the park
                # so a beat-resumed generation does not inherit the dead
                # generation's wall-clock strikes — the park means NOTHING was
                # tested, not that testing failed twice.
                "tester_wall_clock_timeouts": 0,
            }
    except ImportError:
        logger.warning("_invoke_code_tester: pre-flight import failed — proceeding")
    try:
        logger.info("_invoke_code_tester: starting (job %s)", job_id)
        # [A6/job-73 RC1] Stamp the test START. _freshness_floor raises the
        # output floor to last_tested_at on a same-draft re-test — stamping at
        # node EXIT (after the draft wrote its outputs) excluded the current
        # attempt's own passing output from every gate: job 73's 20/20 run was
        # invisible to ground truth and the cascade "exhausted" on a working
        # scraper. Entry stamp keeps A6's protection (prior attempts' outputs
        # predate it) while this attempt's outputs stay visible.
        _test_started_at = time.time()
        messages = build_code_tester_message(state)
        _log_agent_context(state, "code-tester", messages)
        slug = state.get("site_slug", "")
        agent = create_code_tester(site_slug=slug)
        hb = _start_heartbeat(job_id, "code-tester")
        # F5 guard; T0.2: was a raw invoke with NO wall-clock cap.
        _ct_cfg = _agent_config(config, "code_tester")
        try:
            result = _invoke_agent_with_timeout(
                agent, messages, _ct_cfg, "code_tester", job_id,
                timeout=_tester_invoke_timeout(),
            )
        finally:
            _stop_heartbeat(hb)
        _persist_agent_logs(state, result, "code-tester", config)
        # [wave-40 T1 guard 2] browser_unavailable_detail is a declared channel
        # now, so a stale detail would survive into the router's park arm.
        # Reaching this line means the pre-flight PASSED, so any detail left in
        # state is from an earlier attempt — clear it on every tester pass that
        # actually runs. (The pre-flight's own failure return stamps the detail
        # and returns above; the report-level infra classifier is a separate
        # signal and is not touched here.)
        update = {
            "messages": [],
            "draft_absent_count": _te_absent,
            "browser_unavailable_detail": "",
        }
        if _lr_repaired_here:
            # [wave-37 W37-NEW-D] the job's ONE ladder repair is spent win or
            # lose (B2 semantics) — a repeating violation keeps the honest path.
            update["ladder_repairs"] = int(state.get("ladder_repairs") or 0) + 1
        if _gr_repaired_here:
            # [wave-50 T5d] the job's ONE gate repair is spent win or lose
            # (same B2 semantics) — a repeating violation keeps the honest path.
            update["gate_repairs"] = int(state.get("gate_repairs") or 0) + 1
        if bool(state.get("draft_mutated_during_test")):
            # [wave-24 W24-1] Entering with the un-proven flag set: consume the
            # router's one-mutated-verdict re-test allowance so a repeating
            # mutation cannot loop the retest arm.
            update["mutated_verdict_retests"] = (
                int(state.get("mutated_verdict_retests") or 0) + 1
            )
        if _b2_forced:
            # [wave-22 B2] This was the forced re-test — the allowance is now
            # spent regardless of the verdict below, so route_after_testing's
            # funnel cannot bounce terminal→code_tester more than once a job.
            update["forced_retest_count"] = (
                int(state.get("forced_retest_count") or 0) + 1
            )
            logger.info(
                "_invoke_code_tester: forced re-test consumed (draft ≠ last "
                "judged draft at entry) — allowance spent (job %s)", job_id,
            )
        # [job-81 N-C] A dead invocation invalidates whatever verdict is on
        # disk: the report was written by a PREVIOUS cycle about a PREVIOUS
        # draft (job 81: the "cascade exhausted" routing consumed cycle-2's
        # CRASH report, 70 min stale, while cycle-3's fresh draft sat
        # unjudged). The mtime floor on _load_test_report below enforces that.
        # Count consecutive wall-clock deaths on a DEDICATED counter (mirrors
        # the writer's arm): route_after_testing escalates at 2 — this node
        # must NOT Command-route, its conditional edge to route_after_testing
        # would union with the goto and run both destinations (D6).
        _ct_res = result if isinstance(result, dict) else {}
        _ct_err = str(_ct_res.get("_error") or "")
        _ct_dead = bool(_ct_err) or not _ct_res.get("messages")
        if _ct_dead:
            logger.error(
                "_invoke_code_tester: invocation DIED (%s) — on-disk reports "
                "predating this attempt will be rejected (job %s)",
                _ct_err or "no messages", job_id,
            )
        # [B2.6] The escalation counter itself is set BELOW, after the verdict
        # is resolved — "invocation alive but produced no verdict" burns the
        # same window as a wall-clock death and must count too (parity).
        _notify_phase(job_id, "code_tester", "done")
        # [A2/A1/A6] Fingerprint the draft THIS test just ran + track same-draft
        # re-tests. The fingerprint feeds route_after_testing's freshness floor
        # (A6) and the writer's no-op-fix gate (A2); the same-draft counter is
        # the retest cap's budget (A1/QW-3 — routing functions cannot mutate
        # state, so it is maintained here where the same-draft fact is directly
        # observable: same fingerprint twice in a row = re-test, changed draft
        # = reset).
        _draft_fp = ""
        try:
            import hashlib as _hashlib

            _draft_for_fp = (
                os.path.join(_get_project_root(), "workspace", slug, "scraper_draft.py")
                if slug else ""
            )
            if _draft_for_fp and os.path.isfile(_draft_for_fp):
                with open(_draft_for_fp, "rb") as _fp_fh:
                    _draft_fp = _hashlib.sha1(_fp_fh.read()).hexdigest()
        except Exception as _fp_exc:
            logger.debug("_invoke_code_tester: draft fingerprint failed: %s", _fp_exc)
        update["last_tested_draft_fp"] = _draft_fp
        # [wave-32 D4] Size baseline for the writer's [DRAFT-BLOAT] tripwire:
        # growth is only meaningful against what the tester last JUDGED.
        try:
            update["last_tested_draft_bytes"] = (
                os.path.getsize(_draft_for_fp) if _draft_for_fp else 0
            )
        except OSError:
            update["last_tested_draft_bytes"] = 0
        # [wave-24 W24-1] Verdict integrity: did the draft move UNDER this
        # test? Always stamped (True or False) so a clean re-test clears the
        # flag a previous mutated test left behind.
        update["draft_mutated_during_test"] = _draft_moved_during_test(
            _w24_entry_fp, _draft_fp
        )
        if update["draft_mutated_during_test"]:
            logger.warning(
                "_invoke_code_tester: draft MUTATED during the test (fp %s…→%s…) "
                "— verdict stamped unproven (job %s)",
                _w24_entry_fp[:8], _draft_fp[:8], job_id,
            )
        update["last_tested_at"] = _test_started_at
        if _draft_fp:
            _prev_fp = str(state.get("last_tested_draft_fp") or "")
            _prev_retests = int(state.get("test_retest_count", 0) or 0)
            update["test_retest_count"] = (
                _prev_retests + 1 if _draft_fp == _prev_fp else 0
            )
        # [job-81 N-C] min_mtime: only a report written DURING this attempt
        # (after the entry stamp) is this attempt's verdict. A dead/no-op
        # invocation would otherwise adopt the previous cycle's report.
        report = _load_test_report(slug, min_mtime=_test_started_at)
        # only attempt the repair when the report FILE exists but would not
        # parse (a genuinely-missing file is the F19 no-report path, not a
        # corruption case — repairing it would be a no-op call).
        _report_path = os.path.join(
            _get_project_root(), "workspace", slug, "test_report.json"
        ) if slug else ""
        if (
            not report and slug and os.path.isfile(_report_path)
            # [job-81 N-C] Only repair a file THIS attempt wrote. A corrupt
            # report from a PREVIOUS cycle predates the stamp — repairing it
            # would bump its mtime past the floor and re-adopt the stale
            # verdict the floor just rejected.
            and os.path.getmtime(_report_path) >= _test_started_at
        ):
            # _run_budgeted_agent, so it never had an artifact_fix_fn. A corrupt
            # test_report.json (the priceline instance: literal control chars)
            # made _load_test_report return None and route_after_testing then
            # burned the retry loop on a phantom "no report" failure. Repair
            # once and reload BEFORE concluding the report is missing.
            try:
                _fix_json_artifact(slug, "test_report.json")
                # The repair rewrote the file — its mtime is fresh, so the
                # same floor applies cleanly.
                report = _load_test_report(slug, min_mtime=_test_started_at)
            except Exception as exc:
                logger.warning(
                    "_invoke_code_tester: test_report repair failed: %s", exc
                )
        if not report:
            # This attempt produced NO verdict — a previous cycle's report
            # must not ride along in LangGraph state (the key persists across
            # cycles unless overwritten; route_after_testing reads it from
            # state, so a dead/no-op attempt would silently route on the
            # LAST cycle's verdict even with the file-level mtime floor).
            update["test_report"] = None
            # [wave-40 T12] A no-report cycle must clear the detail a PRIOR
            # cycle stamped, even when THIS cycle does not qualify for the A5
            # fast-fail — the report branch resets it (T1 r1) but this branch
            # never did, so a stale detail rode into the next no-report cycle
            # and would misfire the (now-declared) fast-fail arm. Inert while
            # SCRAPER_FAST_FAIL is off; the _ff_detail stamp below overwrites
            # it when this cycle DOES qualify.
            update["fast_fail_detail"] = ""
            # [wave-22 A5] Named fast-fail: a wall-clock death with no report
            # on disk AT DECISION TIME cannot be rescued by the no-report
            # ladder (every rung re-burns a full window against the same
            # wall). Stamp the flag for route_after_testing, which acts on it
            # ABOVE the no-report arms — this node must not Command-route
            # (D6 union trap). The named error rides error_message so the
            # terminal job row explains the death.
            _ff_detail = _fast_fail_detail(
                "code_tester",
                "test_report.json",
                _ct_res,
                output_exists=os.path.isfile(_report_path) if _report_path else False,
            )
            if _ff_detail:
                logger.error(
                    "_invoke_code_tester: fast-fail stamp (job %s): %s",
                    job_id, _ff_detail,
                )
                update["fast_fail_detail"] = _ff_detail
                update["error_message"] = _ff_detail
            # [wave-22 A2] count this attempt against the SAME retry budget
            # every other arm uses. The only other increment (the writer
            # node) is gated on a truthy test_report, so no-verdict cycles
            # never advanced the counter: route_after_testing's
            # retry-no-report arm re-ran writer→tester FOREVER while
            # retry=0/2 (prod 371/372: 3h SoftTimeLimitExceeded deaths with
            # the no-report arm logged 6-7 times). The writer increment is
            # report-gated, this one is no-report-gated — exactly one of the
            # two fires per cycle, no double counting.
            _nr_retry = int(state.get("test_retry_count") or 0)
            if _nr_retry != FINAL_RETRY_SENTINEL:
                update["test_retry_count"] = _nr_retry + 1
                logger.info(
                    "_invoke_code_tester: no verdict for this attempt — "
                    "test_retry_count → %d (job %s)",
                    _nr_retry + 1, job_id,
                )
        # [B2.6/wave-13] Parity: the escalation counter keys on "no verdict
        # for THIS attempt", not merely "the invocation object died". A
        # healthy invocation that wrote no on-disk report burned the same
        # window against the same wall — count it. healthy+report → 0;
        # dead+wall-clock → +1 (unchanged); alive+no report → +1;
        # dead-non-wall-clock (provider crash) stays untouched — different
        # failure class, and the retry ladder already owns it.
        if report:
            update["tester_wall_clock_timeouts"] = 0
            # [wave-40 T1 r1] declared channel: a detail stamped by an earlier
            # no-report cycle would survive a REPORTED cycle and misfire the
            # A5 fast-fail arm (SCRAPER_FAST_FAIL) on a later cycle that died
            # of a different cause. Same reset rule as the counter above.
            update["fast_fail_detail"] = ""
        elif _ct_dead and "wall-clock timeout" in _ct_err:
            update["tester_wall_clock_timeouts"] = (
                int(state.get("tester_wall_clock_timeouts") or 0) + 1
            )
        elif not _ct_dead:
            update["tester_wall_clock_timeouts"] = (
                int(state.get("tester_wall_clock_timeouts") or 0) + 1
            )
        # [job-81 N-C] Two consecutive wall-clock deaths and STILL no verdict
        # for this attempt: stage the escalation — route_after_testing's
        # no-report arm sends counter>=2 to human_approval (or cleanup under
        # skip_approvals, where an auto-approved retry would just burn a third
        # full window against the same wall). The FRESH draft is never judged
        # by what happened here; the interrupt offers re-testing it, not
        # regenerating it.
        _ct_twc = int(
            update.get(
                "tester_wall_clock_timeouts",
                state.get("tester_wall_clock_timeouts") or 0,
            )
            or 0
        )
        if not report and _ct_twc >= 2:
            _ct_note = (
                "code_tester hit its wall-clock timeout twice in a row "
                f"({_ct_err or 'no detail'}) — the site is too slow for the "
                "testing window or the runs are wedging; testing is not "
                "making progress. A draft exists but no verdict was produced "
                "for it."
            )
            if state.get("skip_approvals", False):
                logger.error(
                    "_invoke_code_tester: repeated wall-clock deaths + "
                    "skip_approvals → honest failure (job %s)", job_id,
                )
                update["error_message"] = _ct_note
                update["execution_status"] = "FAILED"
            else:
                update["interrupt_reason"] = "code_tester_wall_clock"
                update["interrupt_message"] = _ct_note + (
                    " The existing draft can still be re-tested or executed "
                    "anyway — retry, execute, or cancel."
                )
                update["interrupt_options"] = [
                    "Retry testing", "Execute anyway", "Cancel",
                ]
                update["interrupt_decisions"] = [
                    {"type": "approve", "label": "Retry testing",
                     "allow_feedback": True},
                    {"type": "approve", "label": "Execute anyway",
                     "allow_feedback": False},
                    {"type": "reject", "label": "Cancel", "allow_feedback": False},
                ]
        if report:
            # [wave-37 W37-NEW-B] Honesty gate FIRST: a PASS over zero real
            # extracted items is not a PASS (prod 672 died on one). Every
            # downstream consumer — coverage attach, deterministic issues,
            # the router's verdict ladder and its real-items rescue arm —
            # sees the sanitized dict.
            report = _sanitize_pass_verdict(report)
            # Phase 4a: deterministically attach the scraper's discovery_coverage
            # so the coverage-aware classifier sees it (the LLM-written report
            # doesn't reliably carry it).
            report = _attach_discovery_coverage(report, slug)
            # Job-311: detect a transient site-side render block (newest
            # output empty_render, an earlier one carried items) BEFORE the
            # classifier turns it into a strategy verdict.
            report = _attach_transient_render_evidence(report, slug)
            # T2.2/T2.3: deterministically check the OUTPUT rows (double-host
            # URLs, inverted price pairs, mapped-but-empty fields) and merge
            # the findings into report.issues — the tester's LLM misses these
            # mechanical defects and routing arms on their suggested_fix shape.
            try:
                from .nodes.route_after_testing import deterministic_output_issues

                _det = deterministic_output_issues(slug, state)
                if _det:
                    _known = {
                        (str(i.get("field")), str(i.get("description")))
                        for i in (report.get("issues") or [])
                        if isinstance(i, dict)
                    }
                    _added = [i for i in _det if (str(i.get("field")), str(i.get("description"))) not in _known]
                    if _added:
                        report["issues"] = (report.get("issues") or []) + _added
                        logger.warning(
                            "_invoke_code_tester: %d deterministic output defect(s) "
                            "appended to test_report: %s",
                            len(_added),
                            "; ".join(str(i.get("description", ""))[:90] for i in _added),
                        )
            except Exception as _dexc:
                logger.debug("_invoke_code_tester: deterministic checks skipped: %s", _dexc)
            # [wave-48 T4b → wave-48b] Known-yield-gap stamp (job 1082 class):
            # a TOP-LEVEL report key — deliberately NOT inside
            # deterministic_gate, whose truthy read is the CLI-contract
            # bounce (route_after_testing belt). Unconditional (wave-45b: the
            # merge is the switch); absent (no state change) when the checker
            # declines.
            try:
                from .nodes.route_after_testing import known_yield_gap_issue

                _kyg = known_yield_gap_issue(state, report)
                if _kyg:
                    report["known_yield_gap"] = _kyg["description"]
                    logger.warning(
                        "_invoke_code_tester: known yield gap stamped: %s",
                        str(_kyg.get("description", ""))[:140],
                    )
            except Exception as _kexc:
                logger.debug("_invoke_code_tester: kyg check skipped: %s", _kexc)
            # [wave-93.4 P1 §2d] Complaint-class stamp — deterministic
            # derivation of evidence already in hand (infra markers, blocked
            # vocabulary, stop_reasons, item counts, checkpoint banked URLs).
            # Zero probes, zero LLM calls.
            # Checkpoint evidence is CURRENT-JOB (H3 does not protect across
            # runs — run_execution deletes the checkpoint file); within-job
            # banked>0 proves the discovery logic against the CURRENT draft
            # only, up to the wall lane's 2-retest bound.
            try:
                from .nodes.route_after_testing import stamp_complaint_classes

                _cc_ws = os.path.join(_get_project_root(), "workspace", slug)
                report = stamp_complaint_classes(
                    report,
                    workspace_dir=_cc_ws,
                    checkpoint_urls=_checkpoint_url_count(
                        _read_discovery_checkpoint(_cc_ws)
                    ),
                )
            except Exception as _cc_exc:
                logger.debug(
                    "_invoke_code_tester: complaint stamp skipped: %s", _cc_exc
                )
            update["test_report"] = report
            logger.info(
                "_invoke_code_tester: loaded test_report from workspace/%s/", slug
            )
            _preserve_test_report(slug)
            # Partner sample (fold B1): persist the first PASS's records +
            # emit job.sample_ready — NOT at field_confirmation (dead code for
            # partner jobs; sample_only bounces before its sample block).
            # Idempotent across retry cycles (dedupe sample:{job_id}).
            try:
                if job_id:
                    from scraper.models import ScrapeJob as _SJ

                    _job = _SJ.objects.filter(pk=job_id).first()
                    if _job is not None:
                        from scraper.api.sample_persist import persist_partner_sample

                        persist_partner_sample(_job, slug=slug, report=report)
            except Exception as exc:  # never break the graph for the sample
                logger.warning("_invoke_code_tester: partner sample hook: %s", exc)
        else:
            logger.warning(
                "_invoke_code_tester: no test_report found at workspace/%s/", slug
            )
            # F19 (prod 352 pattern): retries exhausted (or final attempt) with
            # no test_report — route_after_testing sends this to cleanup WITHOUT
            # execution. Previously the finalize ladder saw no error_message and
            # no execution_status → blessed the job COMPLETED with 0 items
            # (D2-pattern in new clothes). Record the failure so it finalizes
            # FAILED honestly. (Not a rescue case — the rescue path requires
            # real output items, checked in route_after_testing.)
            # NB: is_final_attempt is NOT in scope here (that's
            # route_after_testing's local) — derive it the same way: the
            # sentinel marks the final attempt (route_after_testing.py:391).
            _is_last = (
                retry_count == FINAL_RETRY_SENTINEL
                or retry_count >= MAX_TEST_RETRIES
            )
            _has_real_out = False
            try:
                _ws = os.path.join(_get_project_root(), "workspace", slug)
                if os.path.isdir(_ws):
                    import glob as _glob

                    for _op in sorted(
                        _glob.glob(os.path.join(_ws, "output_*.json")),
                        key=os.path.getmtime,
                        reverse=True,
                    )[:3]:
                        try:
                            if _substantive_item_count(_op) > 0:
                                _has_real_out = True
                                break
                        except Exception:
                            pass
            except Exception:
                pass
            if _is_last and not _has_real_out:
                update["error_message"] = (
                    f"Testing exhausted {MAX_TEST_RETRIES} retries without a "
                    "test_report — code_writer failed to produce a working "
                    "scraper (repeated 900s timeouts). No output produced; "
                    "not executed."
                )
                update["execution_status"] = "FAILED"

        # Deterministic Phase-1 discovery probe: catches discovery-path crashes
        # that --sample testing skips (e.g. session.url phantom attributes). On a
        # real crash, force the test to FAIL so route_after_testing retries
        # code_writer with the traceback. [job-65] A clean-exit run that
        # discovered ZERO URLs fails the test too — under execution conditions
        # (same listing injection as run_execution), so a draft whose discovery
        # cannot see the site never reaches the 0-item execution.
        crashed, tb, probe_yield = _probe_phase1_discovery(slug, dict(state), job_id)
        # [wave-61] attempt-attributed listing verdict: when the probe's dead
        # yield belongs to the CURRENT primary candidate and a fallback
        # survived the attempt ledger, execution — and every later tester
        # cycle's injection — demotes to that fallback (job 653: the PDP job
        # URL seeded execution twice against the promotion the tester had
        # proven). The verdict rides `update` on every path that continues;
        # the arms below keep their own verdicts.
        _lpv = _arm_listing_probe_verdict(state, probe_yield, crashed)
        if _lpv:
            update["listing_probe_verdict"] = _lpv
            logger.warning(
                "_invoke_code_tester: LISTING VERDICT — primary %s is "
                "probe-dead (stop_reason=%s); execution demotes to %s (job %s)",
                _lpv["candidate"][:70], _lpv.get("stop_reason") or "zero-yield",
                _lpv["demotion_target"][:70], job_id,
            )
        if crashed and classify_discovery_failure(tb or "") == "auth_wall":
            # [wave-37 W37-NEW-F] Site-side wall, not a code defect (prod 652
            # goodreads: the login redirect crashed Phase-1 discovery and the
            # job burned its remaining writer cycles "fixing" an unfixable
            # wall). Honest stop: cleanup-fail, never the writer fix cycle —
            # the F13 Command route bypasses route_after_testing's ladder.
            report = report or {}
            report["phase2_confidence"] = report.get("confidence_score")
            report["discovery_unvalidated"] = True
            report["overall_assessment"] = "FAIL"
            report["confidence_score"] = 0.0
            report["ready_for_execution"] = False
            _acov = dict(
                report.get("discovery_coverage") or {}
                if isinstance(report, dict) else {}
            )
            if isinstance(probe_yield, dict) and isinstance(
                probe_yield.get("coverage"), dict
            ):
                _acov.update(probe_yield["coverage"])
            _acov["stop_reason"] = "auth_wall"
            report["discovery_coverage"] = _acov
            _amsg = (
                "Phase-1 discovery hit an auth wall: the site requires "
                "sign-in, so it is not scrapeable anonymously "
                f"(probe failure text: {(tb or '')[:300]})."
            )
            report.setdefault("issues", []).insert(
                0, {"severity": "high", "message": _amsg, "description": _amsg},
            )
            update["test_report"] = report
            update["error_message"] = (
                "Site requires sign-in; not scrapeable anonymously — "
                "Phase-1 discovery hit an auth wall (stop_reason=auth_wall)."
            )[:2000]
            update["execution_status"] = "FAILED"
            logger.warning(
                "_invoke_code_tester: discovery probe hit an AUTH WALL — "
                "honest cleanup-fail, no writer cycle (job %s)", job_id,
            )
            return Command(goto="cleanup", update=update)
        if crashed:
            report = report or {}
            # [wave-22 B4] keep the tester's own verdict readable downstream:
            # the force-FAIL arms used to zero confidence_score outright, so
            # routing could not tell "tester failed it" from "the probe
            # overrode a passing verdict" (338 rode in at 0.97).
            report["phase2_confidence"] = report.get("confidence_score")
            report["discovery_unvalidated"] = True
            report["overall_assessment"] = "FAIL"
            report["confidence_score"] = 0.0
            report["ready_for_execution"] = False
            report.setdefault("issues", []).insert(
                0,
                # Issue-shape fix (P1): carry BOTH keys — _summarize_test_report
                # reads description/field, code-tester.md documents problem, the
                # marker relay reads message. One vocabulary going forward.
                {
                    "severity": "high",
                    "message": "Phase-1 discovery crashed: " + (tb or ""),
                    "description": "Phase-1 discovery crashed: " + (tb or ""),
                },
            )
            report["feedback_for_writer"] = (
                "PHASE-1 DISCOVERY CRASH — caught by the deterministic discovery "
                "probe (which --sample skips, since --sample uses pre-seeded URLs "
                "and never enters Phase 1):\n" + (tb or "")
                + "\nFix the discovery/pagination code. Do NOT re-signature the "
                "template's helpers or reference nonexistent attributes (e.g. "
                "`session.url` — capture the URL from the response instead)."
            )
            update["test_report"] = report
            # [wave-22 B4] sibling-arm honesty: name the failure on the final
            # attempt so the job row never dies with the generic
            # "Pipeline ended before execution" fallback (338's headline).
            _retry_c = state.get("test_retry_count", 0)
            _is_last_c = (
                _retry_c == FINAL_RETRY_SENTINEL or _retry_c >= MAX_TEST_RETRIES
            )
            if _is_last_c:
                update["error_message"] = (
                    "Phase-1 discovery crashed: " + (tb or "")
                    + " — retries exhausted; refusing execution."
                )
                update["execution_status"] = "FAILED"
            logger.warning(
                "_invoke_code_tester: discovery probe FAILED the test (job %s, "
                "retry_count=%s) → retry", job_id, _retry_c
            )
        elif (
            probe_yield is not None
            and _probe_yield_dead(probe_yield)
            and isinstance(report, dict)
            and report.get("discovery_transient")
            and not _lpv
        ):
            # Job-311 lesson: a transient site-side block window must not burn
            # the strategy ladder — the draft demonstrably worked earlier in
            # this same testing phase. [wave-61 R4] CANDIDATE-ATTRIBUTED:
            # when the verdict armed, the dead yield belongs to the current
            # primary — positive evidence from outputs produced under other
            # candidates (job 653: 20/20 on the promotion while the PDP seed
            # starved) is phase-disagreement, not a site transient, and must
            # not silence it. Same-candidate transients (job 311's own shape)
            # suppress exactly as before.
            logger.info(
                "_invoke_code_tester: probe found no usable URLs but "
                "discovery_transient evidence is attached — suppressing the "
                "zero-yield verdict (job %s)",
                job_id,
            )
        elif probe_yield is not None and _probe_yield_dead(probe_yield):
            report = report or {}
            # [wave-22 B4] preserve the tester's verdict before zeroing.
            report["phase2_confidence"] = report.get("confidence_score")
            report["discovery_unvalidated"] = True
            report["overall_assessment"] = "FAIL"
            report["confidence_score"] = 0.0
            report["ready_for_execution"] = False
            _zcov = dict(probe_yield.get("coverage") or {})
            _zsr = _normalize_probe_stop_reason(
                _zcov.get("stop_reason") or probe_yield.get("stop_reason") or ""
            )
            _zcov.update({
                "stop_reason": _zsr,
                "ran_phase1": True,
                "discovered_urls": 0,
                "probe_scope": "discover_only",
            })
            # [wave-24 W24-2] Never publish the probe's zero OVER a stronger
            # evidence block: when the run's own coverage shows a positive
            # yield, it stays live and the probe's zero is stashed beside it.
            _live_cov, _w24_probe_note = _zero_yield_coverage_update(report, _zcov)
            if _live_cov is not _zcov:
                report["probe_discovery_coverage"] = _zcov
            report["discovery_coverage"] = _live_cov
            report.setdefault("phases_tested", {})["phase1_discovery"] = False
            _zmsg = (
                "Phase-1 discovery probe: clean exit but no usable item URLs "
                f"discovered under execution conditions (stop_reason={_zsr}). "
                "The draft's discovery cannot see this site's items with the "
                "current strategy."
            ) + _w24_probe_note
            report.setdefault("issues", []).insert(
                0,
                {"severity": "high", "message": _zmsg, "description": _zmsg},
            )
            report["feedback_for_writer"] = (
                "PHASE-1 DISCOVERY YIELDED 0 URLS — caught by the deterministic "
                "discovery probe (--discover-only, the listing execution will "
                f"use, SCRAPER_LISTING_URL injected):\nstop_reason={_zsr}\n"
                "Fix the discovery selectors/URL-building for this listing's "
                "markup. Do NOT remove the shared discovery module wiring."
            )
            if _lpv:
                report["feedback_for_writer"] += (
                    "\n[wave-61] LISTING VERDICT: the injected listing "
                    f"{_lpv['candidate'][:80]} is probe-verified dead "
                    f"(stop_reason={_lpv.get('stop_reason') or 'zero-yield'}); "
                    "execution will demote to "
                    f"{_lpv['demotion_target'][:80]}. If your discovery code "
                    "is correct on that listing, resubmit the draft unchanged."
                )
            update["test_report"] = report
            # [wave-24 W24-3] Access-wall accounting: count infra-class stops
            # toward the router's ×2 early terminal — but only when the
            # probe's zero IS the live block (a stashed zero under stronger
            # run evidence is not a wall).
            update.update(_access_wall_update(state, _zsr, _live_cov is _zcov, report))
            _retry_z = state.get("test_retry_count", 0)
            _is_last_z = (
                _retry_z == FINAL_RETRY_SENTINEL or _retry_z >= MAX_TEST_RETRIES
            )
            if _is_last_z:
                update["error_message"] = (
                    f"{_zmsg} Retries exhausted; refusing a guaranteed-0-item "
                    "execution."
                )
                update["execution_status"] = "FAILED"
            logger.warning(
                "_invoke_code_tester: discovery probe ZERO-YIELD FAILED the "
                "test (job %s, stop_reason=%s, retry_count=%s)",
                job_id, _zsr, _retry_z,
            )
        elif probe_yield is not None and not isinstance(report, dict):
            # [wave-16 B4] Dead-invocation path: the tester died before writing
            # a verdict (job-217: Z.AI 429 → report None) but the deterministic
            # probe still produced a healthy yield. Annotating the verdict that
            # does not exist crashed HERE ('NoneType' object does not support
            # item assignment), and str(exc) on the job row masked the real
            # death. The sibling branches' ``report = report or {}`` is WRONG
            # for this arm — a synthesized non-empty dict would bypass
            # route_after_testing's no-report arms and read as a judged run.
            # Log the evidence; leave test_report unset so the unjudged-run
            # routing owns the decision.
            logger.warning(
                "_invoke_code_tester: probe yield %s URLs but the tester died "
                "before writing a verdict — leaving test_report unset for the "
                "unjudged-run routing (job %s)",
                probe_yield.get("discovered_urls"), job_id,
            )
        elif probe_yield is not None and isinstance(
            probe_yield.get("discovered_urls"), int
        ):
            # Probe succeeded with real yield: make the self-reported
            # phase1_discovery boolean deterministic and record that the
            # coverage verdict now reflects execution conditions. ``found``
            # stays the tester's own (the probe skips Phase 2 by design —
            # _volume_gap reads found/discovered and must see the real one).
            # [wave-34] The inconclusive probe (wave-22 C1 blank-coverage
            # stamp: discovered_urls=None) must NOT reach this arm — job 372
            # paige crashed here ('>' not supported between NoneType and
            # int) after the tester had already written a good report. An
            # inconclusive probe manufactures evidence in neither
            # direction: the tester's own report stands untouched.
            # phase1_discovery boolean deterministic and record that the
            # coverage verdict now reflects execution conditions. ``found``
            # stays the tester's own (the probe skips Phase 2 by design —
            # _volume_gap reads found/discovered and must see the real one).
            _pcov = dict(report.get("discovery_coverage") or {}) if isinstance(report, dict) else {}
            _pcov.update({
                "stop_reason": probe_yield.get("stop_reason") or _pcov.get("stop_reason"),
                "ran_phase1": True,
                "discovered_urls": probe_yield["discovered_urls"],
                "probe_scope": "discover_only",
            })
            report["discovery_coverage"] = _pcov
            report.setdefault("phases_tested", {})["phase1_discovery"] = (
                probe_yield["discovered_urls"] > 0
            )
            update["test_report"] = report
            logger.info(
                "_invoke_code_tester: probe yield %s URLs — phase1_discovery set "
                "deterministically (job %s)", probe_yield["discovered_urls"], job_id,
            )
            # [wave-94 B0 identity gate / M4 / D9b] reuse-stage-gated, STRICTLY
            # inside this positive-probe arm (an inconclusive probe never
            # triggers the identity fetch): ONE direct fetch judges whether
            # the new listing landed on a RELATED page. A mismatch
            # synthesizes the deterministic FAIL shape (evidence preserved) →
            # route_after_testing's reuse guard falls back; a fetch failure is
            # INCONCLUSIVE, never dead (the Akamai residual, §2.d — recorded).
            if (state.get("reuse_listing") or {}).get("stage") == "baseline":
                _iv_requested = str(probe_yield.get("listing_candidate") or "").strip()
                if not _iv_requested:
                    try:
                        from agents.nodes.run_execution import (
                            listing_primary_chain as _lpc94,
                        )

                        _iv_chain = _lpc94(state)
                        _iv_requested = (
                            str(_iv_chain[0][0]).strip() if _iv_chain else ""
                        )
                    except Exception:
                        _iv_requested = ""
                try:
                    from agents.nodes.check_tracker import (
                        _log_reuse_row as _lrr94,
                    )
                    from agents.nodes.check_tracker import (
                        _merge_reuse_decision as _mrd94,
                    )

                    _mrd94(str(slug), {
                        "evidence": {
                            "b0_discovered": probe_yield["discovered_urls"]
                        }
                    })
                except Exception:
                    _lrr94 = None
                    _mrd94 = None
                if _iv_requested:
                    _iv = _listing_identity_verdict(state, _iv_requested)
                    if _iv is None:
                        logger.info(
                            "[LISTING-REUSE] identity fetch inconclusive for job "
                            "%s (never dead — the under-delivery/wrong-page "
                            "detection rests on B0's raw yield + M7)", job_id,
                        )
                        if _mrd94 is not None:
                            try:
                                _mrd94(str(slug), {
                                    "evidence": {
                                        "identity_gate": "inconclusive_fetch_blocked"
                                    }
                                })
                            except Exception:
                                pass
                        if _lrr94 is not None:
                            _lrr94(
                                state,
                                "B0 probe yielded {n} urls; identity fetch "
                                "inconclusive (fetch blocked) — gate could not "
                                "run".format(n=probe_yield["discovered_urls"]),
                            )
                    else:
                        if _lrr94 is not None:
                            _lrr94(
                                state,
                                "B0 probe yielded {n} urls; identity gate "
                                "{verdict}: {req} → {fin}".format(
                                    n=probe_yield["discovered_urls"],
                                    verdict="related" if _iv["related"] else "MISMATCH",
                                    req=_iv["requested"][:100],
                                    fin=_iv["final_url"][:100],
                                ),
                            )
                        report = _apply_listing_identity_gate(state, report, _iv)
                        update["test_report"] = report

        # L2 CLI-contract hard gate (docs/cli-contract-plan.md): the LOAD-BEARING
        # closure. A draft with no wired discovery trigger passes --sample
        # testing (seed mode) and would ship seed-only at execution. Force the
        # report FAIL so route_after_testing skips the PASS exit entirely (the
        # job-7 escape) and bounces to code_writer with the violation.
        _cli_violation = None
        try:
            from .nodes.run_execution import cli_contract_violation

            _draft = os.path.join(
                _get_project_root(), "workspace", slug, "scraper_draft.py"
            )
            _sa_t = state.get("scraper_analysis")
            _strategy_t = (
                (_sa_t.get("strategy") or "") if isinstance(_sa_t, dict) else ""
            )
            _cli_violation = cli_contract_violation(
                _draft, state.get("input_mode", ""), _strategy_t
            )
        except Exception as _exc:
            logger.warning(
                "_invoke_code_tester: CLI-contract check errored (job %s): %s",
                job_id, _exc,
            )
        # [wave-19 T1.1] L2 ladder gate — same force-FAIL lane: a nav-mode
        # HTTP-family draft with no proxy-aware fetch path must not PASS
        # testing (it would zero under egress throttling at execution,
        # job 324 myhouse).
        _violation_kind = "cli" if _cli_violation else None
        if not _cli_violation:
            try:
                from .draft_safety import (
                    ladder_preservation_violation,
                    uc_probe_signal,
                )

                _cli_violation = ladder_preservation_violation(
                    _draft,
                    state.get("input_mode", ""),
                    _strategy_t,
                    probe_method=uc_probe_signal(state),
                )
                if _cli_violation:
                    _violation_kind = "ladder"
            except Exception as _exc:
                logger.warning(
                    "_invoke_code_tester: ladder gate errored (job %s): %s",
                    job_id, _exc,
                )
        # [wave-40 T7] third arm on the same lane: helper CALL signatures.
        # Neither the compile gate nor F821 binds arguments, so the 760/791/762
        # class (unexpected kwarg, multiple values for argument, non-compiling
        # regex literal) passed testing and crashed at execution hours later.
        # The write-path gate rejects these at the writer now; this belt covers
        # a draft that reached disk another way (FM restore, hand-carried
        # workspace).
        if not _cli_violation:
            try:
                from .draft_safety import (
                    DRAFT_CALL_VIOLATION_MARKER,
                    draft_call_violation,
                )

                _call_src = ""
                if os.path.isfile(_draft):
                    with open(_draft, encoding="utf-8", errors="replace") as _call_fh:
                        _call_src = _call_fh.read()
                _call_violation = draft_call_violation(_call_src)
                if _call_violation.startswith(DRAFT_CALL_VIOLATION_MARKER):
                    _cli_violation = _call_violation
                    _violation_kind = "call"
            except Exception as _exc:
                logger.warning(
                    "_invoke_code_tester: call-signature gate errored (job %s): %s",
                    job_id, _exc,
                )
        if _cli_violation:
            report = report or {}
            # [wave-22 B4] preserve the tester's verdict before zeroing.
            report["phase2_confidence"] = report.get("confidence_score")
            report["overall_assessment"] = "FAIL"
            report["confidence_score"] = 0.0
            report["ready_for_execution"] = False
            # [wave-34 F4] which deterministic gate forced the FAIL — routing
            # consults this belt so a forced-FAIL can never be overridden.
            # [wave-40 T7] the stamp is a DICT now ({"violation_kind": ...}) so
            # the call class is distinguishable from cli/ladder;
            # route_after_testing reads it truthily, so the string stamps
            # historical reports carry still satisfy the same belt.
            report["deterministic_gate"] = {"violation_kind": _violation_kind or "cli"}
            report.setdefault("issues", []).insert(
                0,
                {
                    "severity": "high",
                    "message": _cli_violation,
                    "description": _cli_violation,
                },
            )
            if _violation_kind == "ladder":
                report["feedback_for_writer"] = (
                    "LADDER PRESERVATION VIOLATION (deterministic — testing "
                    "cannot pass while the draft fetches unproxied):\n"
                    + _cli_violation + "\n"
                    "Wire your HTTP fetches through the shared ladder exactly "
                    "as your template does (from src.http_fetch import "
                    "create_fetch_json / create_fetch_text), or pass "
                    "proxies=proxy_config.get_proxy_dict(tier) on your "
                    "requests calls. Use edit_file; do NOT rewrite the scraper."
                )
            elif _violation_kind == "call":
                # [wave-40 T7] its own directive — the CLI text below would
                # send the writer chasing argparse declarations on a draft
                # whose actual defect is a mis-bound helper call.
                report["feedback_for_writer"] = (
                    "HELPER CALL SIGNATURE VIOLATION (deterministic — testing "
                    "cannot pass while a helper is called with arguments it "
                    "does not accept; this is the 760/791/762 crash class):\n"
                    + _cli_violation + "\n"
                    "Fix each flagged call site to the real signature shown "
                    "beside the finding. Use edit_file; do NOT rewrite the "
                    "scraper."
                )
            else:
                report["feedback_for_writer"] = (
                    "CLI CONTRACT VIOLATION (deterministic — testing cannot pass "
                    "while discovery is unwired):\n" + _cli_violation + "\n"
                    "Add the missing argparse declarations AND the "
                    "SCRAPER_LISTING_URL env gate in main(), exactly as your "
                    "template does. Use edit_file; do NOT rewrite the scraper."
                )
            update["test_report"] = report
            # F19-pattern honest failure when the retry budget is spent.
            _retry_now = state.get("test_retry_count", 0)
            _is_last_now = (
                _retry_now == FINAL_RETRY_SENTINEL
                or _retry_now >= MAX_TEST_RETRIES
            )
            if _is_last_now:
                update["error_message"] = (
                    _cli_violation
                    + " — retries exhausted; refusing seed-only execution."
                )
                update["execution_status"] = "FAILED"
            logger.warning(
                "_invoke_code_tester: CLI contract violation → test FAIL "
                "(job %s, retry_count=%s)", job_id, _retry_now,
            )
        # [wave-64 F3] contract-env scan: WARNING-ONLY, appended to the issues
        # TAIL (never position 0 — that slot is the remediation-message
        # fallback; never a forced FAIL — MEDIUM is non-veto by routing). Job
        # 663's writer invented its own budget env; this surfaces the drift
        # in the tester's report so it stops being invisible. Gated on a LIVE
        # dict report: the dead-tester arm ships test_report=None on purpose
        # (stale-report rejection, job-81) — the scan must never manufacture
        # a report where the harness refused one.
        if not _cli_violation and isinstance(report, dict):
            try:
                from .draft_safety import missing_contract_env_issue

                _f3_issue = missing_contract_env_issue(_call_src)
                if _f3_issue:
                    _known = {
                        (str(i.get("field")), str(i.get("description")))
                        for i in (report.get("issues") or [])
                        if isinstance(i, dict)
                    }
                    if (
                        str(_f3_issue.get("field")),
                        str(_f3_issue.get("description")),
                    ) not in _known:
                        report["issues"] = (report.get("issues") or []) + [
                            _f3_issue
                        ]
                        update["test_report"] = report
                        logger.warning(
                            "_invoke_code_tester: contract-env drift warning "
                            "appended (job %s): %s",
                            job_id,
                            str(_f3_issue.get("description", ""))[:120],
                        )
            except Exception as _exc:
                logger.warning(
                    "_invoke_code_tester: contract-env scan errored (job %s): %s",
                    job_id, _exc,
                )
        # [job-329 wall] Pin the draft the tester just judged, whatever the
        # verdict — run_execution refuses any post-verdict drift against it.
        from .nodes.run_execution import _stamp_tested_draft

        _stamp_tested_draft(update, slug)
        # [w6h W3 S2 R2/R4] Evidence-guard seam on EVERY tester exit: arm
        # the once-only listing override when this test was a gated empty
        # contradicted by the salvage's validated sample, and consume the
        # stamp+override when THIS invocation ran armed (one-shot). Lives
        # here because routers return plain strings and cannot write state.
        _s2_tester_exit(update, state, report)
        # [wave-72 Path B] Empirical declaration of unextractable core
        # fields — reads the VERDICT THIS INVOCATION produced (post the
        # force-FAIL arms above), writes update["fields_unavailable"],
        # cascade-logs, and ORM-stamps the job row. Routers return bare
        # strings, so this must live in the node (F8).
        try:
            from .nodes.route_after_testing import _declare_unavailable_fields

            _declare_unavailable_fields(state, update)
        except Exception as _decl_exc:
            logger.warning(
                "_invoke_code_tester: field-unavailable declaration "
                "errored (job %s): %s", job_id, _decl_exc,
            )
        return update
    except Exception:
        _notify_phase(job_id, "code_tester", "failed")
        raise
    finally:
        clear_tool_context()


def _stamp_cleanup_report_extracted(slug: str, product_count) -> None:
    """[wave-58 3b] Land the DETERMINISTIC extracted count on the cleanup
    report — whatever the LLM wrote, the number the operator reads is the
    pipeline's own (job 613: cleanup_report claimed ``extracted: 11`` while
    Job.product_count said 3, and nothing ever reconciled the two because
    cleanup's "extracted" was free text). Best-effort on purpose: a missing
    or unparseable report must never fail the cleanup node. Called even when
    the cleanup LLM died (critique N6) — an invented count is likeliest
    exactly there.
    """
    if not slug or product_count is None:
        return
    try:
        import json as _json

        _pc = int(product_count or 0)
        path = os.path.join(
            _get_project_root(), "workspace", slug, "cleanup_report.json")
        if not os.path.isfile(path):
            return
        with open(path, encoding="utf-8") as _f:
            report = _json.load(_f)
        if not isinstance(report, dict):
            return
        if report.get("extracted") != _pc:
            logger.warning(
                "_stamp_cleanup_report_extracted: cleanup_report extracted "
                "%r → %d (deterministic row count, job site %s)",
                report.get("extracted"), _pc, slug,
            )
        report["extracted"] = _pc
        with open(path, "w", encoding="utf-8") as _f:
            _json.dump(report, _f, indent=2, default=str)
    except Exception as exc:
        logger.warning("_stamp_cleanup_report_extracted: %s", exc)


def _invoke_cleanup(state: ScrapeState, config: RunnableConfig) -> dict[str, Any]:
    job_id = state.get("job_id", 0)
    # [wave-67 L4] Idempotency latch: a re-entry (1309 ran cleanup twice —
    # 12:39:16 + 12:40:22) must not re-run the LLM agent or re-promote the
    # scraper; the first pass already finalized the job.
    if state.get("cleanup_done"):
        logger.info(
            "_invoke_cleanup: already done for this job — no-op (job %s)", job_id
        )
        _log_event_row(
            job_id, "cleanup",
            "[CLEANUP-IDEMPOTENT] re-entry after a completed cleanup — no-op",
        )
        _notify_phase(job_id, "cleanup", "skipped")
        return {"messages": []}
    _notify_phase(job_id, "cleanup", "running")
    set_tool_context(dict(state), agent_name="cleanup")
    try:
        logger.info("_invoke_cleanup: starting (job %s)", job_id)

        slug = state.get("site_slug", "")
        # Archive the current production scraper BEFORE the agent runs, so we can
        # restore it on failure (the agent used to clobber it unconditionally).
        archive_path = _archive_existing_scraper(slug)

        messages = build_cleanup_message(state)
        _log_agent_context(state, "cleanup", messages)
        agent = create_cleanup_agent(site_slug=slug)
        # [wave-15 PR-2a] This was the last raw un-walled invoke on the happy
        # path (skill_learner got the same treatment in QW-1): a hung cleanup
        # LLM call produced no heartbeat and no SessionLog rows, so the job
        # looked silent to the watchdog while the thread sat in a socket
        # read. Bound like every other LLM phase — wall-clock cap, [INVOKE-
        # TIMEOUT] row on expiry, heartbeat beats while it waits.
        hb = _start_heartbeat(job_id, "cleanup")
        try:
            result = _invoke_agent_with_timeout(
                agent, messages, _agent_config(config, "cleanup"),
                "cleanup", job_id,
            )
        finally:
            _stop_heartbeat(hb)
        _persist_agent_logs(state, result, "cleanup", config)
        # [wave-58 3b] the deterministic count lands on the report AFTER the
        # LLM (and even if the LLM produced no report-shaped content) — the
        # report can no longer disagree with Job.product_count.
        _stamp_cleanup_report_extracted(slug, state.get("product_count"))

        # Deterministic, failure-safe scraper promotion (the agent no longer cp's
        # scraper.py — see build_cleanup_message). Per-job copy + success gate.
        # [wave-68 690 RCA] Judge the run by its SUBSTANTIVE yield (finalize's
        # ground truth), not the raw row count — 690 promoted a title-only junk
        # draft (30 raw / 0 substantive) over a good production scraper because
        # the raw count passed the job-77 guard.
        _promote_count = _promotion_item_count(
            state.get("output_file"), state.get("product_count")
        )
        scraper_path = _promote_scraper(
            slug, job_id, state.get("execution_status", ""), archive_path,
            product_count=_promote_count,
        )
        # Keep the failed cycle's evidence (pillowtalk gap): the workspace is
        # wiped by the next job; a FAILED job must leave its test report.
        _archive_failure_evidence(slug, job_id, state.get("execution_status", ""))
        # [wave-29 B1] cross-job writer memory — failure capture (best-effort).
        if state.get("execution_status", "") != "SUCCESS":
            _record_writer_memory(state, outcome="failure")
        _notify_phase(job_id, "cleanup", "done")
        out: dict[str, Any] = {"messages": [], "cleanup_done": True}
        if scraper_path:
            out["scraper_path"] = scraper_path
        return out
    except Exception:
        _notify_phase(job_id, "cleanup", "failed")
        raise
    finally:
        clear_tool_context()


def _invoke_skill_learner(state: ScrapeState, config: RunnableConfig) -> dict[str, Any]:
    job_id = state.get("job_id", 0)
    slug = state.get("site_slug", "")
    # Skip on non-SUCCESS: learning from a failed/incomplete scrape injects
    # garbage into the skill DB (skill_learner writes reusable skills +
    # copies learning_report.json into scrapers/<slug>/analysis/). Mirrors
    # _invoke_store_job_listings's guard. != SUCCESS is forward-compatible
    # with a future PARTIAL status.
    # [QW-1] Also skip when code generation was skipped (re-scrape reusing the
    # existing scraper): nothing new was learned about generation, and the
    # tail LLM call only re-derives what the first run already recorded.
    if (
        state.get("execution_status", "FAILED") != "SUCCESS"
        or state.get("skip_code_generation")
    ):
        logger.info(
            "_invoke_skill_learner: skipping (execution_status=%s, "
            "skip_code_generation=%s, job %s)",
            state.get("execution_status"), state.get("skip_code_generation"), job_id,
        )
        _notify_phase(job_id, "skill_learner", "skipped")
        return {"messages": []}
    _notify_phase(job_id, "skill_learner", "running")
    # [wave-29 B2] cross-job writer memory — success capture (best-effort,
    # deterministic fields only; the SUCCESS-only guard above is what keeps
    # failed sites OUT of this path — their facts land via B1 at cleanup).
    _record_writer_memory(state, outcome="success")
    set_tool_context(dict(state), agent_name="skill_learner")
    try:
        # [wave-67 L4] The LLM work moved OUT of the graph: dispatch the
        # post-terminal celery task — the agent invoke, the guarded FM
        # preservation and the proposal auto-apply live in
        # scraper.tasks.run_skill_learning (the learning report only exists
        # AFTER the agent runs, so preservation must move with it). The
        # dispatch is crash-isolated: a broker hiccup logs and the job
        # completes — learning is advisory. (1309: the in-graph learner tail
        # cost 7.6min of the job's last mile and ran 3×.)
        from scraper.tasks import run_skill_learning

        run_skill_learning.delay(
            job_id,
            {
                "job_id": job_id,
                "site_slug": slug,
                "url": state.get("url", ""),
                "platform": state.get("platform", "custom"),
                "nav_learning_report": state.get("nav_learning_report"),
            },
        )
        _log_event_row(
            job_id, "skill-learner",
            "[LEARNER-DISPATCHED] post-terminal skill learning queued",
        )
        _notify_phase(job_id, "skill_learner", "done")
    except Exception as exc:
        logger.warning(
            "_invoke_skill_learner: post-terminal dispatch failed — learning "
            "skipped, job unaffected (job %s): %s", job_id, exc,
        )
        _notify_phase(job_id, "skill_learner", "skipped")
    finally:
        clear_tool_context()
    return {"messages": []}


def _invoke_dagster_converter(
    state: ScrapeState, config: RunnableConfig
) -> dict[str, Any]:
    """Post-completion agent: convert the existing scraper into the client's
    BaseTlsScraper format. Non-blocking — failure is logged but doesn't affect
    the job status."""
    job_id = state.get("job_id", 0)
    slug = state.get("site_slug", "")
    # Dagster conversion is OPT-IN ([dagster-opt-in], intake checkbox /
    # partner-API flag): skip unless the job explicitly asked for it. state.get
    # (not state[...]) because tests drive this node with a bare dict.
    if not state.get("dagster_enabled", False):
        logger.info(
            "_invoke_dagster_converter: skipping (not opted in, job %s)", job_id
        )
        return {"messages": []}
    # P2 (Railway job-1 forensics): skip on non-SUCCESS — converting a
    # scraper for a failed job burned 6 minutes on prod. Same guard pattern
    # as skill_learner/store_job_listings.
    if state.get("execution_status", "FAILED") != "SUCCESS":
        logger.info(
            "_invoke_dagster_converter: skipping (execution_status=%s, job %s)",
            state.get("execution_status"), job_id,
        )
        return {"messages": []}
    _notify_phase(job_id, "dagster_converter", "running")

    # Only run if the scraper exists + job succeeded
    try:
        root = _get_project_root()
        scraper_exists = os.path.isfile(
            os.path.join(root, "scrapers", slug, "scraper.py")
        ) or os.path.isfile(
            os.path.join(root, "workspace", slug, "scraper_draft.py")
        )
        if not scraper_exists:
            logger.info("_invoke_dagster_converter: no scraper found for %s — skipping", slug)
            _notify_phase(job_id, "dagster_converter", "skipped")
            return {"messages": []}
    except Exception:
        _notify_phase(job_id, "dagster_converter", "skipped")
        return {"messages": []}

    set_tool_context(dict(state), agent_name="dagster_converter")
    try:
        logger.info("_invoke_dagster_converter: starting (job %s, slug %s)", job_id, slug)

        ws_dagster = os.path.join(root, "workspace", slug, f"{slug}_dagster.py")

        # T3.1: deterministic renderer first — 0 LLM calls on the happy path.
        # (job 302: the LLM converter burned 34 calls / 7m05s of wall hand-copying
        # the draft's own parsing logic. The renderer does that mechanically off
        # the draft's AST and its output must pass the SAME acceptance gate below.)
        _rendered = ""
        try:
            from .dagster_renderer import describe_rejection, render_dagster_module

            _draft_path = ""
            for _cand in (
                os.path.join(root, "workspace", slug, "scraper_draft.py"),
                os.path.join(root, "scrapers", slug, "scraper.py"),
            ):
                if os.path.isfile(_cand):
                    _draft_path = _cand
                    break
            if _draft_path:
                _template = ""
                _tpl_path = os.path.join(root, "templates", "dagster_template.py")
                if os.path.isfile(_tpl_path):
                    with open(_tpl_path, encoding="utf-8", errors="replace") as _tf:
                        _template = _tf.read()
                _report: dict[str, Any] = {}
                _rendered = render_dagster_module(
                    _draft_path, _template,
                    {
                        "site_slug": slug,
                        "site_url": state.get("url", ""),
                        "site_name": state.get("site_name", ""),
                        "input_mode": state.get("input_mode", ""),
                        "job_id": job_id,
                    },
                    _report,
                )
                if _rendered:
                    logger.info(
                        "_invoke_dagster_converter: deterministic render OK "
                        "(shape=%s) — LLM skipped (job %s)",
                        _report.get("shape"), job_id,
                    )
                    os.makedirs(os.path.dirname(ws_dagster), exist_ok=True)
                    with open(ws_dagster, "w", encoding="utf-8") as _f:
                        _f.write(_rendered)
                else:
                    logger.info(
                        "_invoke_dagster_converter: renderer declined (%s) — "
                        "LLM fallback (job %s)",
                        describe_rejection(_report), job_id,
                    )
        except Exception as _exc:
            _rendered = ""
            logger.warning(
                "_invoke_dagster_converter: renderer attempt failed — LLM "
                "fallback (job %s): %s", job_id, _exc,
            )

        if not _rendered:
            messages = build_dagster_converter_message(state)
            _log_agent_context(state, "dagster-converter", messages)
            agent = create_dagster_converter(site_slug=slug)
            # T0.2: wall-clock cap — this was the other raw unbounded invoke
            # (job 302: 34 LLM calls, 7m05s of wall with no backstop).
            result = _invoke_agent_with_timeout(
                agent, messages, _agent_config(config, "dagster_converter"),
                "dagster_converter", job_id,
            )
            _persist_agent_logs(state, result, "dagster-converter", config)

        # Acceptance gate (runs for BOTH the rendered and the LLM-written file)
        if os.path.isfile(ws_dagster):
            # Syntax + import-binding check (P0-5: ast.parse alone misses
            # commented-out imports and undefined base classes — the file
            # "syntax OK"s but NameErrors at import time).
            try:
                import ast
                with open(ws_dagster) as f:
                    _src = f.read()
                _tree = ast.parse(_src)
                # Collect names bound by imports/classdefs/assignments at module scope.
                _bound = set()
                for _node in ast.iter_child_nodes(_tree):
                    if isinstance(_node, (ast.Import, ast.ImportFrom)):
                        for _alias in _node.names:
                            _bound.add(_alias.asname or _alias.name.split(".")[0])
                    elif isinstance(_node, ast.ClassDef):
                        _bound.add(_node.name)
                    elif isinstance(_node, ast.Assign):
                        for _t in _node.targets:
                            if isinstance(_t, ast.Name):
                                _bound.add(_t.id)
                # Check that every base class referenced in a ClassDef is bound
                # (not commented out). Catches `class X(BaseTlsScraper):` when
                # `# from dagster_scraper_base import BaseTlsScraper` is commented.
                _unresolved = []
                for _node in ast.walk(_tree):
                    if isinstance(_node, ast.ClassDef):
                        for _base in _node.bases:
                            if isinstance(_base, ast.Name) and _base.id not in _bound:
                                _unresolved.append(f"class {_node.name}: base '{_base.id}' not imported")
                if _unresolved:
                    logger.warning(
                        "_invoke_dagster_converter: %s_dagster.py has unresolved "
                        "names (won't import): %s — file NOT copied to scrapers/",
                        slug, "; ".join(_unresolved[:3]),
                    )
                else:
                    # Per-job copy to the File Master always; promote to production
                    # {slug}_dagster.py only on success (mirrors _promote_scraper —
                    # don't clobber a good dagster file with a failed job's output).
                    import src.artifacts as artifacts

                    with open(ws_dagster, "rb") as _f:
                        _dagster_bytes = _f.read()
                    per_job_key = artifacts.scrapers_key(slug, "jobs", f"dagster-{job_id}.py")
                    artifacts.write(per_job_key, _dagster_bytes)
                    if state.get("execution_status") == "SUCCESS":
                        prod_key = artifacts.scrapers_key(slug, f"{slug}_dagster.py")
                        artifacts.write(prod_key, artifacts.read(per_job_key))
                        logger.info(
                            "_invoke_dagster_converter: SUCCESS → promoted %s_dagster.py (job %s)",
                            slug, job_id,
                        )
                    else:
                        logger.info(
                            "_invoke_dagster_converter: non-SUCCESS → %s_dagster.py "
                            "left as-is, per-job copy at jobs/dagster-%s.py",
                            slug, job_id,
                        )
                    _notify_phase(job_id, "dagster_converter", "done")
                    return {"messages": [], "dagster_path": per_job_key}
            except SyntaxError as exc:
                logger.warning(
                    "_invoke_dagster_converter: %s_dagster.py has syntax error: %s",
                    slug, exc,
                )
        else:
            logger.warning(
                "_invoke_dagster_converter: agent did not write %s_dagster.py",
                slug,
            )
        _notify_phase(job_id, "dagster_converter", "failed")
        return {"messages": []}
    except Exception as exc:
        logger.warning("_invoke_dagster_converter: failed (non-blocking): %s", exc)
        _notify_phase(job_id, "dagster_converter", "failed")
        return {"messages": []}
    finally:
        clear_tool_context()


def _invoke_store_job_listings(
    state: ScrapeState, config: RunnableConfig
) -> dict[str, Any]:
    """Post-completion: ingest job listings from the output JSON into the DB.

    Deterministic (not an LLM agent). Reads the output file, parses the jobs array,
    and inserts/updates JobListing rows. Only runs for job content types.
    Non-blocking — failure is logged but doesn't affect the job.
    """
    job_id = state.get("job_id", 0)
    _notify_phase(job_id, "store_job_listings", "running")
    page_type = state.get("page_type", "")
    exec_status = state.get("execution_status", "")
    output_file = state.get("output_file", "")
    slug = state.get("site_slug", "")
    job_id = state.get("job_id", 0)

    # Guard: only for job content types + successful execution + output exists
    if "job" not in page_type.lower():
        _notify_phase(job_id, "store_job_listings", "skipped")
        return {"messages": []}
    if exec_status != "SUCCESS":
        _notify_phase(job_id, "store_job_listings", "skipped")
        return {"messages": []}
    if not output_file:
        # Try to find the latest output file (newest mtime across workspace
        # and scrapers — see _find_newest_output for why mtime, not name-sorted).
        try:
            root = _get_project_root()
            site_folder = os.path.join(root, "scrapers", slug)
            workspace_folder = os.path.join(root, "workspace", slug)
            output_file = _find_newest_output(workspace_folder, site_folder, slug=slug)
        except Exception:
            output_file = ""
    if not output_file or not os.path.isfile(output_file):
        logger.info("_invoke_store_job_listings: no output file for %s — skipping", slug)
        _notify_phase(job_id, "store_job_listings", "skipped")
        return {"messages": []}

    try:
        import json as _json
        from datetime import datetime as _dt

        with open(output_file, encoding="utf-8") as f:
            data = _json.load(f)

        # Get the output key (usually "jobs")
        ct_config = state.get("content_type_config") or {}
        output_key = ct_config.get("output_key", "jobs")
        items = data.get(output_key) or data.get("jobs") or data.get("products") or []
        if not items:
            logger.info("_invoke_store_job_listings: no items in %s — skipping", output_file)
            _notify_phase(job_id, "store_job_listings", "skipped")
            return {"messages": []}

        # Known fields → model columns; everything else → extra_data
        _KNOWN_FIELDS = {
            "title", "company", "location", "description", "salary",
            "job_type", "employment_type", "posted_date", "valid_through",
            "url", "job_id", "src_url", "remarks",
        }

        # Resolve the Site FK
        from scraper.models import JobListing
        from scraper.models import Site as SiteModel
        site_obj = None
        if slug:
            site_obj = SiteModel.objects.filter(slug=slug).first()

        site_name = state.get("site_name", "") or (site_obj.name if site_obj else "") or slug
        scrape_job_ref = None
        if job_id:
            from scraper.models import ScrapeJob
            scrape_job_ref = ScrapeJob.objects.filter(id=job_id).first()

        created_count = 0
        updated_count = 0
        for item in items:
            if not isinstance(item, dict):
                continue

            # Parse posted_date
            posted_raw = item.get("posted_date") or item.get("date_posted") or ""
            posted_date = None
            if posted_raw:
                for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y", "%d/%m/%Y"):
                    try:
                        posted_date = _dt.strptime(str(posted_raw)[:19], fmt).date()
                        break
                    except ValueError:
                        continue

            valid_raw = item.get("valid_through") or ""
            valid_through = None
            if valid_raw:
                for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
                    try:
                        valid_through = _dt.strptime(str(valid_raw)[:19], fmt).date()
                        break
                    except ValueError:
                        continue

            url = item.get("url", "")
            job_src_id = item.get("job_id") or item.get("job_number") or ""

            # Extra data: any field not in the known set
            extra = {k: v for k, v in item.items() if k not in _KNOWN_FIELDS}

            # Dedup key: (site_slug, url) — or (site_slug, job_source_id) if no url
            # P0-13: assess posted_date reliability. Sites that dynamically set
            # datePosted to "today" produce fabricated freshness. Don't overwrite
            # a prior reliable date with an unreliable one on update.
            _scrape_date = _dt.now().date()
            _date_str, _reliable, _reason = (None, True, "ok")
            if posted_raw:
                try:
                    from src.job_fields import assess_date_reliability
                    _date_str, _reliable, _reason = assess_date_reliability(str(posted_raw), _scrape_date)
                except Exception:
                    _reliable = True  # conservative: trust the date if assessment fails

            defaults = {
                "title": (item.get("title") or "")[:500],
                "company": (item.get("company") or "")[:300],
                "location": (item.get("location") or "")[:300],
                "description": item.get("description") or "",
                "salary": (item.get("salary") or "")[:300],
                "job_type": (item.get("job_type") or "")[:100],
                "employment_type": (item.get("employment_type") or item.get("employment_type") or "")[:100],
                "date_posted_reliable": _reliable,
                "valid_through": valid_through,
                "site_name": site_name,
                "site": site_obj,
                "scrape_job": scrape_job_ref,
                "extra_data": extra,
            }

            # Dedup: prefer url, fall back to job_source_id
            # P0-13: only set posted_date when reliable (avoids overwriting
            # with a fabricated "today" on every re-scrape). When unreliable,
            # leave posted_date as-is (NULL on first create) — the dashboard
            # uses scraped_at (first_seen_at) as the freshness signal instead.
            if _reliable and posted_date:
                defaults["posted_date"] = posted_date

            if url:
                defaults["url"] = url[:1000]
                defaults["job_source_id"] = str(job_src_id)[:200]
                obj, created = JobListing.objects.update_or_create(
                    site_slug=slug, url=url[:1000], defaults=defaults
                )
            elif job_src_id:
                defaults["job_source_id"] = str(job_src_id)[:200]
                obj, created = JobListing.objects.update_or_create(
                    site_slug=slug, job_source_id=str(job_src_id)[:200], defaults=defaults
                )
            else:
                # No natural dedup key — synthesize a DETERMINISTIC one from the
                # stable fields so re-scrapes (and acks_late redeliveries in
                # Phase 3) UPDATE instead of creating duplicates. The old bare
                # .create(url="", job_source_id="", ...) produced a fresh row per
                # item per run (the locumtenens-style dup explosion).
                import hashlib as _hashlib

                _key_src = "␟".join(
                    [
                        str(item.get("title") or ""),
                        str(item.get("company") or ""),
                        str(item.get("location") or ""),
                    ]
                )
                _synth_id = "synth:" + _hashlib.sha1(
                    _key_src.encode("utf-8")
                ).hexdigest()[:24]
                defaults["job_source_id"] = _synth_id
                obj, created = JobListing.objects.update_or_create(
                    site_slug=slug, job_source_id=_synth_id, defaults=defaults
                )

            if created:
                created_count += 1
            else:
                updated_count += 1

        logger.info(
            "_invoke_store_job_listings: %d created, %d updated from %s (job %s)",
            created_count, updated_count, output_file, job_id,
        )
        _notify_phase(job_id, "store_job_listings", "done")
        return {"messages": [], "listings_stored": created_count + updated_count}
    except Exception as exc:
        logger.warning("_invoke_store_job_listings: failed (non-blocking): %s", exc)
        _notify_phase(job_id, "store_job_listings", "failed")
        return {"messages": []}


def _log_agent_context(state: ScrapeState, agent_name: str, messages: list) -> None:
    """Write the agent's initial HumanMessage as a visible [CONTEXT] log entry.

    This makes the context/summary each agent receives from previous agents
    easily visible in the UI under the agent's own log section.
    """
    job_id = state.get("job_id")
    if not job_id or not messages:
        return
    context = ""
    for msg in messages:
        if hasattr(msg, "type") and msg.type == "human":
            context = getattr(msg, "content", "")
            break
    if not context:
        return
    try:
        from scraper.models import SessionLog

        # [wave-55 H9b] allocated under the job lock (see helper).
        with _session_seq_alloc(job_id) as alloc:
            SessionLog.objects.create(
                job_id=job_id,
                role=SessionLog.ROLE_SYSTEM,
                agent=agent_name,
                content=f"[CONTEXT] {context[:20000]}",
                seq=alloc(),
            )
    except Exception:
        pass


def _persist_agent_logs(
    state: ScrapeState, result: dict, agent_name: str, config: RunnableConfig
) -> None:
    """Extract messages from agent result and persist as SessionLog rows."""
    job_id = state.get("job_id")
    if not job_id:
        return

    # [QW-6] A wall-clock abandonment produced NO messages, so the early
    # return below hid it: the job's tool-call trail just went silent for
    # 900s with zero DB record of why. Write one ToolCallLog row so the
    # abandonment is visible (and countable) in the tool-calls view.
    _err = str(result.get("_error") or "") if isinstance(result, dict) else ""
    if "wall-clock timeout" in _err or (
        str(result.get("_error_class") or "") == "WallClockTimeout"
        if isinstance(result, dict)
        else False
    ):
        try:
            from scraper.models import ToolCallLog

            ToolCallLog.objects.create(
                job_id=job_id,
                agent=agent_name,
                tool_name="wall_clock_timeout",
                tool_call_id="",
                call_seq=ToolCallLog.objects.filter(job_id=job_id).count(),
                args_summary=_err[:500],
                result_summary="agent exceeded its wall clock; thread abandoned",
            )
        except Exception as _wc_exc:
            logger.warning(
                "_persist_agent_logs: wall-clock row failed for %s: %s",
                agent_name, _wc_exc,
            )

    messages = result.get("messages", [])

    # [wave-68 D6.2] Universal [MODEL] row — one SessionLog row per invoke,
    # on EVERY path (success AND dead). Identity is the build-time stamp
    # (injected onto the result by _invoke_agent_with_timeout); tokens and
    # llm_calls are summed PER-INVOKE from the result messages (immune to
    # same-client re-invoke double-counting) and read "na" on dead rows —
    # there are no messages to sum. Replaces the old emission that only
    # fired on the messages path and read ``result.model_used`` — a dict
    # attribute that could never exist (written nowhere).
    try:
        _ident = (
            result.get("_model_identity") or {}
            if isinstance(result, dict)
            else {}
        )
        if _ident.get("requested"):
            _llm_calls = 0
            _tok_in = _tok_out = _tok_reason = _tok_cache = 0
            for _m in (messages if isinstance(messages, list) else []):
                if getattr(_m, "type", "") != "ai":
                    continue
                _llm_calls += 1
                _u = getattr(_m, "usage_metadata", None) or {}
                _tok_in += int(_u.get("input_tokens") or 0)
                _tok_out += int(_u.get("output_tokens") or 0)
                _tok_reason += int(
                    (_u.get("output_token_details") or {}).get("reasoning") or 0
                )
                # [wave-69 P0] DeepSeek prefix-cache hit tokens per invoke —
                # LiteLLM normalizes prompt_cache_hit_tokens into
                # input_token_details.cache_read; the whitespace parser takes
                # defaults so legacy rows read "na" (NO migration).
                _tok_cache += int(
                    (_u.get("input_token_details") or {}).get("cache_read") or 0
                )
            _dead = bool(_err or str(result.get("_error_class") or ""))
            # [w6h W3] the CLASS on dead rows (na on ok rows) — 695's W1
            # showed only a bare ok=0 with no class, forcing SessionLog
            # archaeology to even name the failure. Additive token: the
            # telemetry parser checks specific keys only.
            _err_class_tok = str(result.get("_error_class") or "na")
            _content = (
                "[MODEL] requested={requested} source={source} "
                "effective={effective} ok={ok} swapped={swapped} "
                "agent={agent} ladder={ladder} llm_calls={llm_calls} "
                "tokens_in={tokens_in} tokens_out={tokens_out} "
                "tokens_reasoning={tokens_reasoning} "
                "tokens_cache_read={tokens_cache_read} err={err}"
            ).format(
                requested=_ident.get("requested", "unknown"),
                source=_ident.get("source", "unknown"),
                effective=_ident.get("effective") or "na",
                ok=0 if _dead else 1,
                swapped=(
                    1
                    if _ident.get("effective")
                    not in (None, "", _ident.get("requested"))
                    else 0
                ),
                agent=agent_name,
                ladder=_ident.get("ladder", "default"),
                llm_calls=_llm_calls if not _dead else "na",
                tokens_in=_tok_in if not _dead else "na",
                tokens_out=_tok_out if not _dead else "na",
                tokens_reasoning=_tok_reason if not _dead else "na",
                tokens_cache_read=_tok_cache if not _dead else "na",
                err=_err_class_tok,
            )
            from scraper.models import SessionLog as _SL

            # [wave-55 H9b] allocated under the job lock (see helper).
            with _session_seq_alloc(job_id) as alloc:
                _SL.objects.create(
                    job_id=job_id,
                    role=_SL.ROLE_SYSTEM,
                    agent=agent_name,
                    content=_content,
                    seq=alloc(),
                )
    except Exception:
        pass

    if not messages:
        # [job-82] A dead invocation from a NON-wall-clock exception (provider
        # 5xx, unclassified httpx read error, decode/validation failure)
        # previously left NO trace in the job's DB rows — the SessionLog
        # showed a healthy-looking silence and the exception surfaced only in
        # a truncated celery log line. One ToolCallLog row makes every
        # invocation-ending exception visible (and classifiable) in the
        # tool-calls view, for every agent, not just code_writer.
        # [wave-68] the [MODEL] row above already fired — this is the
        # tool-call trail's dead marker only.
        _di_class = str(result.get("_error_class") or "") if isinstance(result, dict) else ""
        if _err or _di_class:
            try:
                from scraper.models import ToolCallLog

                ToolCallLog.objects.create(
                    job_id=job_id,
                    agent=agent_name,
                    tool_name="dead_invocation",
                    tool_call_id="",
                    call_seq=ToolCallLog.objects.filter(job_id=job_id).count(),
                    args_summary=(_di_class or "unknown")[:200],
                    result_summary=_err[:500] or "invocation ended with an exception and no messages",
                )
            except Exception as _di_exc:
                logger.warning(
                    "_persist_agent_logs: dead-invocation row failed for %s: %s",
                    agent_name, _di_exc,
                )
        return

    try:
        from scraper.models import SessionLog, ToolCallLog

        # [wave-55 H9b] the whole flush allocates under the job lock, so a
        # heartbeat beat landing mid-flush cannot take a number this loop is
        # about to write.
        with _session_seq_alloc(job_id) as alloc:
            for i, msg in enumerate(messages):
                if hasattr(msg, "type"):
                    role = msg.type
                    content = getattr(msg, "content", "")
                    if not content:
                        continue

                    if role == "ai":
                        log_role = SessionLog.ROLE_ASSISTANT
                    elif role == "tool":
                        log_role = SessionLog.ROLE_TOOL
                    else:
                        log_role = SessionLog.ROLE_USER

                    SessionLog.objects.create(
                        job_id=job_id,
                        role=log_role,
                        agent=agent_name,
                        content=str(content)[:20000],
                        seq=alloc(),
                    )
        logger.info(
            "_persist_agent_logs: %d messages for %s (job %s)",
            len(messages),
            agent_name,
            job_id,
        )
    except Exception as exc:
        logger.warning("Failed to persist logs for %s: %s", agent_name, exc)

    try:
        from scraper.models import ToolCallLog

        call_seq_start = ToolCallLog.objects.filter(job_id=job_id).count()
        pending_calls: dict[str, Any] = {}

        for msg in messages:
            if getattr(msg, "type", "") == "ai":
                tool_calls = getattr(msg, "tool_calls", None)
                if not tool_calls:
                    continue
                for tc in tool_calls:
                    tc_id = tc.get("id", "")
                    args_summary = _summarize_tool_args(
                        tc.get("name", ""), tc.get("args", {})
                    )
                    tcl = ToolCallLog.objects.create(
                        job_id=job_id,
                        agent=agent_name,
                        tool_name=tc.get("name", "unknown"),
                        tool_call_id=tc_id,
                        call_seq=call_seq_start,
                        args_summary=args_summary,
                    )
                    if tc_id:
                        pending_calls[tc_id] = tcl
                    call_seq_start += 1

        for msg in messages:
            if getattr(msg, "type", "") == "tool":
                tc_id = getattr(msg, "tool_call_id", "")
                if tc_id and tc_id in pending_calls:
                    result_text = str(getattr(msg, "content", ""))[:500]
                    result_summary = _clean_result_summary(result_text)
                    pending_calls[tc_id].result_summary = result_summary
                    pending_calls[tc_id].save(update_fields=["result_summary"])

        tool_count = len(pending_calls)
        if tool_count:
            logger.info(
                "_persist_agent_logs: %d tool calls for %s (job %s)",
                tool_count,
                agent_name,
                job_id,
            )
    except Exception as exc:
        logger.warning("Failed to persist tool calls for %s: %s", agent_name, exc)


def _persist_probe_summary(
    job_id: int, url: str, probe_result: dict, raw_data: dict
) -> None:
    """Persist check_accessibility probe result as a SessionLog entry."""
    if not job_id:
        return
    try:
        from scraper.models import SessionLog

        conn = probe_result.get("connectivity", {})
        status_code = raw_data.get("status_code", "?")
        method = conn.get("method_that_worked", "unknown")
        proxy_tier = conn.get("proxy_tier", "none")
        needs_browser = conn.get("js_rendering_needed", "?")
        anti_bot = conn.get("anti_bot_detected", False)
        http_method = conn.get("http_method")
        browser_method = conn.get("browser_method")
        # [wave-92] additive observability (§3e): whether the winning rung
        # SUSTAINED (3 consecutive gate-passing fetches) — a single-shot win
        # that lied is exactly the job-2425 class this column exists to expose.
        sustained_ok = conn.get("sustained_ok", False)
        sustained_fetches = conn.get("sustained_fetches", 0)

        summary_lines = [
            f"Probe result for {url[:80]}",
            f"  Method: {method} (proxy: {proxy_tier})",
            f"  HTTP method: {http_method or 'none'}",
            f"  Browser method: {browser_method or 'none'}",
            f"  Status code: {status_code}",
            f"  JS rendering needed: {needs_browser}",
            f"  Anti-bot detected: {anti_bot}",
            f"  Sustained verify: {sustained_ok} ({sustained_fetches} fetches)",
        ]
        if raw_data.get("captcha_type"):
            summary_lines.append(f"  Captcha type: {raw_data['captcha_type']}")
        if raw_data.get("methods_tried"):
            summary_lines.append(
                f"  Methods tried: {', '.join(raw_data['methods_tried'])}"
            )

        # [wave-55 H9b] allocated under the job lock (see helper).
        with _session_seq_alloc(job_id) as alloc:
            SessionLog.objects.create(
                job_id=job_id,
                role=SessionLog.ROLE_SYSTEM,
                agent="check_accessibility",
                content="\n".join(summary_lines),
                seq=alloc(),
            )
    except Exception as exc:
        logger.warning("Failed to persist probe summary for job %s: %s", job_id, exc)


# ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
# ARCHIVED def _route_after_navigation_explore(state: ScrapeState) -> str:
# ARCHIVED     """Route after navigation_explore.
# ARCHIVED
# ARCHIVED     Normally proceeds to navigation_synthesize.  If navigate_explore
# ARCHIVED     flagged playwright_unavailable, the node already issued a
# ARCHIVED     Command(goto="human_approval") internally — this function only
# ARCHIVED     handles the case where the state carries the flag without a Command
# ARCHIVED     (defensive fallback).
# ARCHIVED     """
# ARCHIVED     if state.get("playwright_unavailable"):
# ARCHIVED         logger.info("route_after_navigate_explore: routing to human_approval")
# ARCHIVED         return "human_approval"
# ARCHIVED     return "navigation_synthesize"
# ═══ END ARCHIVED ═══


# ═══════════════════════════════════════════════════════════════════════════
# Conditional edge functions
# ═══════════════════════════════════════════════════════════════════════════


def route_from_human_approval(state: ScrapeState) -> str:
    """Route the graph after human_approval resolves.

    Handles both legacy ``{"choice": "Cancel"}`` and new
    ``{"decision": "reject", "feedback": "..."}`` format.
    """
    reason = state.get("interrupt_reason", "")
    response = state.get("human_response")

    if isinstance(response, dict):
        choice = response.get("decision", response.get("choice", ""))
        label = response.get("label", choice)
    else:
        choice = str(response) if response else ""
        label = choice

    cancel_values = {"Cancel", "Abort", "reject", "Cancel entire job"}
    if choice in cancel_values:
        logger.info("route_from_human_approval: user cancelled (%s)", reason)
        return "__end__"

    # Handle testing_exhausted BEFORE the approve_values override,
    # because "Provide feedback for final retry" has decision="approve"
    # and would get its label overwritten to "Continue anyway".
    if reason == "testing_exhausted":
        # [wave-19 T1.7] skip_approvals (intake) auto-approve is NOT a human
        # choosing "Continue anyway" — falling through to field_confirmation
        # executes the draft the tester just failed (job 323: 3 failed cycles,
        # auto-approved into execution). Mirror the jobs-79/80 writer arm:
        # honest cleanup when nobody is here to make the call.
        if state.get("skip_approvals", False):
            logger.error(
                "route_from_human_approval: testing_exhausted + skip_approvals "
                "→ cleanup (honest failure, no human approved execution)"
            )
            return "cleanup"
        feedback = state.get("human_feedback", "")
        if label == "Provide feedback for final retry":
            if not feedback:
                logger.warning(
                    "route_from_human_approval: testing_exhausted -> final retry "
                    "requested but no feedback provided, proceeding to field_confirmation"
                )
                return "field_confirmation"
            logger.info(
                "route_from_human_approval: testing_exhausted -> scraper_analyzer "
                "(FINAL retry with user feedback: %s)",
                feedback[:200],
            )
            # F18: the sentinel (test_retry_count=FINAL_RETRY_SENTINEL) is set
            # by the human_approval node itself — a path fn may only return a
            # plain node name (Command(update=...) here raised TypeError).
            return "scraper_analyzer"
        logger.info(
            "route_from_human_approval: testing_exhausted -> field_confirmation"
        )
        return "field_confirmation"

    # low_coverage (validate_coverage gate): honor "Retry content analysis" BEFORE
    # the approve_values override clobbers its label to "Continue anyway" (the
    # retry option is decision-type approve, so without this it silently proceeds).
    # Retry -> product_analyzer (re-map fields); anything else -> proceed.
    if reason == "low_coverage":
        if "retry" in (label or "").lower() or "retry" in (choice or "").lower():
            logger.info("route_from_human_approval: low_coverage -> retry product_analyzer")
            return "product_analyzer"
        logger.info("route_from_human_approval: low_coverage -> proceed to scraper_analyzer")
        return "scraper_analyzer"

    # coverage_exhausted (validate_coverage gate, after MAX_COVERAGE_RETRIES):
    # "Continue anyway" -> proceed with partial coverage; "Abort"/cancel -> end.
    if reason == "coverage_exhausted":
        if choice in cancel_values:
            logger.info("route_from_human_approval: coverage_exhausted -> abort (END)")
            return "__end__"
        logger.info("route_from_human_approval: coverage_exhausted -> proceed to scraper_analyzer")
        return "scraper_analyzer"

    # code_tester_wall_clock (job-81 N-C): two consecutive DEAD code_tester
    # invocations left the draft unjudged. MUST be handled BEFORE the
    # approve_values clobber below (same reason as code_writer_failed).
    # "Retry testing" → re-run the test on the SAME draft (it was never
    # judged); "Execute anyway" → proceed as if the test passed (human's
    # call); anything else ends the job.
    if reason == "code_tester_wall_clock":
        if "execute" in (label or "").lower():
            logger.info(
                "route_from_human_approval: code_tester_wall_clock -> "
                "field_confirmation (execute unjudged draft on human's call)"
            )
            return "field_confirmation"
        if "retry" in (label or "").lower():
            logger.info(
                "route_from_human_approval: code_tester_wall_clock -> code_tester "
                "(re-test the unjudged draft)"
            )
            return "code_tester"
        logger.info(
            "route_from_human_approval: code_tester_wall_clock -> end "
            "(draft never judged)"
        )
        return "__end__"

    # code_writer_failed (T0.4): two consecutive DEAD code_writer invocations.
    # MUST be handled BEFORE the approve_values clobber below — the retry
    # option is decision-type approve, so its label would be overwritten to
    # "Continue anyway" and the retry would end the job instead.
    # Retry -> scraper_analyzer (re-derive strategy + regenerate); anything
    # non-retry ends the job (the default would have routed to cleanup and
    # "finalized" a job with no draft at all).
    if reason == "code_writer_failed":
        if "retry" in (label or "").lower():
            logger.info(
                "route_from_human_approval: code_writer_failed -> retry scraper_analyzer"
            )
            return "scraper_analyzer"
        logger.info("route_from_human_approval: code_writer_failed -> end (no draft)")
        return "__end__"

    approve_values = {"approve", "yes", "ok", "continue", "continue anyway", "proceed"}
    if choice.lower() in approve_values:
        choice = "continue"
        label = "Continue anyway"

    routing: dict[str, str] = {
        "re_scrape": "setup_workspace",
        "retry_failed": "setup_workspace",
        "choose_mechanism": "code_writer",
        "low_coverage": "code_writer",
        "validation_failed": "field_confirmation",
        "reanalyze_exhausted": "run_execution",
        # pre_execution node was removed (Wave 2 Cut 2); keep this entry as a
        # safety net so any in-flight job resuming a legacy pre_execution
        # interrupt routes straight to run_execution (the merged behaviour).
        "pre_execution": "run_execution",
        "field_confirmation": "run_execution",
        "playwright_unavailable": "browser_traverse",
        "review": "run_execution",
    }

    if reason == "low_confidence":
        if "continue" in (label or "").lower():
            logger.info(
                "route_from_human_approval: low_confidence -> continue to product_analyzer"
            )
            return "product_analyzer"
        logger.info(
            "route_from_human_approval: low_confidence -> retry setup_workspace"
        )
        return "setup_workspace"

    if reason in (
        "budget_exhausted_site",
        "budget_exhausted_product",
        "budget_exhausted_navigation",
    ):
        if "retry" in (label or "").lower() or "higher budget" in (label or "").lower():
            target = (
                "site_analyzer"
                if "site" in reason
                else (
                    "browser_traverse"
                    if "navigation" in reason
                    else "product_analyzer"
                )
            )
            logger.info(
                "route_from_human_approval: %s -> retry %s with higher budget",
                reason,
                target,
            )
            return target
        if "continue" in (label or "").lower():
            logger.info("route_from_human_approval: %s -> continue anyway", reason)
            if reason in ("budget_exhausted_site", "budget_exhausted_navigation"):
                return "scraper_analyzer"
            return "normalize_fields"
        logger.info("route_from_human_approval: %s -> cancelled", reason)
        return "__end__"

    if reason == "missing_artifact_site":
        if "redo" in (label or "").lower():
            logger.info(
                "route_from_human_approval: missing_artifact_site -> redo site_analyzer"
            )
            return "site_analyzer"
        if "continue" in (label or "").lower():
            logger.info(
                "route_from_human_approval: missing_artifact_site -> continue without"
            )
            return "update_tracker_analysis"
        logger.info("route_from_human_approval: missing_artifact_site -> cancelled")
        return "__end__"

    if reason == "missing_artifact_product":
        if "redo" in (label or "").lower():
            logger.info(
                "route_from_human_approval: missing_artifact_product -> redo product_analyzer"
            )
            return "product_analyzer"
        if "continue" in (label or "").lower():
            logger.info(
                "route_from_human_approval: missing_artifact_product -> continue without"
            )
            return "scraper_analyzer"
        logger.info("route_from_human_approval: missing_artifact_product -> cancelled")
        return "__end__"

    if reason == "playwright_unavailable":
        if "retry" in (label or "").lower() or "playwright" in (label or "").lower():
            logger.info(
                "route_from_human_approval: playwright_unavailable -> retry browser_traverse"
            )
            return "browser_traverse"
        if "probe_html" in (label or "").lower() or "continue" in (label or "").lower():
            logger.info(
                "route_from_human_approval: playwright_unavailable -> proceed with probe_html"
            )
            return "product_analyzer"
        logger.info("route_from_human_approval: playwright_unavailable -> cancelled")
        return "__end__"

    next_node = routing.get(reason, "cleanup")
    logger.info("route_from_human_approval: reason=%s -> %s", reason, next_node)
    return next_node


# ═══════════════════════════════════════════════════════════════════════════
# Graph builder
# ═══════════════════════════════════════════════════════════════════════════


def build_scrape_graph(
    checkpointer: Any | None = None,
) -> CompiledStateGraph:
    """Build and compile the full scraping StateGraph.

    The graph is assembled with:

    * 6 LLM agent subgraphs (site_analyzer, product_analyzer, code_writer,
      code_tester, cleanup, skill_learner)
    * 12 deterministic nodes (parse_command, check_tracker, setup_workspace,
      update_tracker_analysis, validate_analysis, validate_coverage,
      field_confirmation, run_execution, route_after_testing,
      route_after_cleanup, human_approval)
    * 3 conditional edges (check_tracker → Command-based routing,
      route_after_testing, route_after_cleanup, route_from_human_approval)

    Args:
        checkpointer: Optional LangGraph checkpointer.  When ``None``,
            ``get_checkpointer()`` is used to obtain a PostgresSaver.

    Returns:
        A compiled ``StateGraph`` ready to invoke.
    """
    if checkpointer is None:
        try:
            from .checkpointer import get_checkpointer

            checkpointer = get_checkpointer()
        except Exception as exc:
            logger.warning(
                "Could not create Postgres checkpointer, running without persistence: %s",
                exc,
            )
            checkpointer = None

    workflow = StateGraph(ScrapeState)

    # ── Add nodes (in execution order so the Mermaid diagram reads top-to-bottom) ─
    # Setup
    workflow.add_node("parse_command", parse_command)
    workflow.add_node("check_tracker", check_tracker)
    workflow.add_node("setup_workspace", setup_workspace)
    workflow.add_node("check_accessibility", check_accessibility)
    # Analysis
    workflow.add_node("site_analyzer", _invoke_site_analyzer)
    # ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
    # workflow.add_node("navigation_explore", _invoke_navigation_explore)
    # workflow.add_node("navigation_agent", _invoke_navigation_agent)
    # workflow.add_node("navigation_synthesize", _invoke_navigation_synthesize)
    # ═══ END ARCHIVED ═══
    workflow.add_node("browser_traverse", _invoke_navigation_traverse)
    workflow.add_node("product_analyzer", _invoke_product_analyzer)
    workflow.add_node("update_tracker_analysis", update_tracker_analysis)
    workflow.add_node("validate_analysis", validate_analysis)
    workflow.add_node("normalize_fields", normalize_fields)
    workflow.add_node("validate_coverage", validate_coverage)
    # Generation & testing
    workflow.add_node("scraper_analyzer", _decide_strategy)
    workflow.add_node("code_writer", _invoke_code_writer)
    workflow.add_node("code_tester", _invoke_code_tester)
    workflow.add_node("field_confirmation", field_confirmation)
    # (Wave 2 Cut 2) pre_execution_approval node removed — its gate was merged
    # into field_confirmation (item-count now shown there); field_confirmation
    # routes straight to run_execution on approve.
    # Execution & post-completion
    workflow.add_node("run_execution", run_execution)
    # [job-65 phase 3a] Zero-item executions recycle through the strategy
    # ladder once before cleanup (Command-routed — no static out-edge here).
    workflow.add_node("route_after_execution", _route_after_execution)
    workflow.add_node("cleanup", _invoke_cleanup)
    workflow.add_node("nav_skill_review", _invoke_nav_skill_review)
    workflow.add_node("skill_learner", _invoke_skill_learner)
    workflow.add_node("dagster_converter", _invoke_dagster_converter)
    workflow.add_node("store_job_listings", _invoke_store_job_listings)
    # Generic human-in-the-loop handler (reached from many gates)
    workflow.add_node("human_approval", human_approval)
    # [wave-16 B3] Dependency park: browser_service itself cannot serve.
    # Command-routed terminal node — no static out-edge (like route_after_execution).
    workflow.add_node("park_browser_unavailable", _park_browser_unavailable)
    # [wave-53 candidate 10] Provider park: the code_writer died twice on a
    # provider-class error with no draft — same Command-routed terminal shape.
    workflow.add_node("park_provider_dead", _park_provider_dead)
    # [wave-94] Listing-reuse one-shot fallback: a failed baseline degrades to
    # today's fresh path. Command-routed (like the parks above — no static
    # out-edge); the node wipes the workspace, clears the skip flags and the
    # stale verdict, and re-enters at check_accessibility.
    workflow.add_node("listing_reuse_fallback", listing_reuse_fallback)

    # ── Wire edges ──────────────────────────────────────────────────────

    # START → parse_command → check_tracker
    workflow.add_edge(START, "parse_command")
    workflow.add_edge("parse_command", "check_tracker")

    # check_tracker uses Command-based routing internally (no conditional
    # edge needed — the node itself decides goto).
    # From check_tracker, Command goto may be: setup_workspace, human_approval, __end__

    # setup_workspace → check_accessibility (probe + captcha check)
    workflow.add_edge("setup_workspace", "check_accessibility")

    # check_accessibility uses Command-based routing (skip flags on resume,
    # or probe result on first pass). goto may be: site_analyzer,
    # validate_analysis, scraper_analyzer, code_writer, code_tester, or END.

    # F13: site_analyzer routes via Command (folded into _on_success above) —
    # NO registered out-edges. The old conditional edge unioned with the
    # budget-exhaustion Command (both destinations ran — the D6 shadow branch).

    # browser_traverse → product_analyzer: Command-routed INSIDE the node
    # (no static edge — [wave-26/D6 hotfix, job 348] the old edge unioned
    # with the cross-domain Command(goto="cleanup") and BOTH destinations
    # ran in one super-step; same lesson as F13 site_analyzer and the
    # job-65 run_execution rewiring).
    # ═══ ARCHIVED NAVIGATION (replaced by browser_traverse) ═══
    # # navigation_explore → conditional (human_approval if Playwright down, else navigation_synthesize).
    # # navigate_explore may also return Command(goto="navigation_agent") when it detects a form-driven
    # # site it can't drive deterministically (low product links + form detected) — the LLM navigation_agent
    # # then drives the form with browser tools + skills, and flows into navigation_synthesize.
    # workflow.add_conditional_edges(
    #     "navigation_explore",
    #     _route_after_navigation_explore,
    #     {
    #         "navigation_synthesize": "navigation_synthesize",
    #         "human_approval": "human_approval",
    #     },
    # )
    # workflow.add_edge("navigation_agent", "navigation_synthesize")
    # workflow.add_edge("navigation_synthesize", "product_analyzer")
    # ═══ END ARCHIVED ═══

    # update_tracker_analysis → validate_analysis
    workflow.add_edge("update_tracker_analysis", "validate_analysis")

    # validate_analysis uses Command-based routing internally.
    # From validate_analysis, Command goto may be: product_analyzer,
    # human_approval, code_writer

    # F13: product_analyzer routes via Command (happy path → normalize_fields
    # via its _on_success; budget-exhaustion/missing-artifact/remap → their own
    # gotos). The static edge unioned with those Commands (the D6 shadow
    # branch: prod 272 needed TWO cancels and ended with a misleading error;
    # the remap path's intended skip of normalize/validate never happened).
    # normalize_fields keeps its own static edge (its source never returns
    # a Command).
    workflow.add_edge("normalize_fields", "validate_coverage")

    # validate_coverage uses Command-based routing internally.
    # From validate_coverage, Command goto may be: scraper_analyzer,
    # human_approval, code_tester

    # scraper_analyzer → code_writer and code_writer → code_tester are
    # COMMAND-ROUTED now (D6 shadow branch, prod job 82): both nodes return
    # Command on every exit — the happy paths target exactly what these static
    # edges pointed at, and the failure arms (dead writer → scraper_analyzer /
    # human_approval / cleanup; strategy ladder exhausted → cleanup /
    # human_approval) previously fired only as GHOST siblings running in
    # parallel with the doomed static-edge destination, because LangGraph
    # unions a Command goto with any registered static out-edge. Mirror of the
    # product_analyzer (F13) and run_execution (job-65) precedents above.
    # (The read-only code_review phase was removed; code_tester validates
    # functionality and route_after_testing handles retries.)

    # code_tester → route_after_testing (conditional)
    workflow.add_conditional_edges(
        "code_tester",
        route_after_testing,
        {
            "field_confirmation": "field_confirmation",
            "scraper_analyzer": "scraper_analyzer",
            "product_analyzer": "product_analyzer",
            "code_writer": "code_writer",
            # [QW-3/A1] same-draft re-test for unproven-coverage failures
            # (429 / throttle / transient render) — capped by
            # state.test_retest_count, maintained inside _invoke_code_tester.
            "code_tester": "code_tester",
            # [W26-3/prod-410] terminal-cleanup invariant: an exhausted arm
            # whose six vetoes are clean and whose output holds real items
            # routes to execution instead of an honest-failure cleanup.
            "run_execution": "run_execution",
            "human_approval": "human_approval",
            "cleanup": "cleanup",
            # [wave-16 B3 / wave-37 / wave-40 T2] infra-park lanes: tester
            # pre-flight unhealthy (route_after_testing.py:1484), report-level
            # infra outage, access_wall_all_throttled (:1902) and the
            # park_unhealthy-with-dead-gateway arm (:2190) all return this
            # name. An unmapped return raises KeyError inside langgraph and
            # FAILED the job instead of parking it.
            "park_browser_unavailable": "park_browser_unavailable",
            # [wave-94] the reuse lane's one-shot fallback: a baseline cycle
            # that is not a clean certified PASS (shared veto helper + M7 +
            # phase-coverage, or no verdict at all) degrades to the fresh
            # path instead of re-opening writer cycles on the reused draft.
            "reuse_fallback": "listing_reuse_fallback",
        },
    )

    # field_confirmation uses Command-based routing internally (goto is either
    # run_execution on approve, or product_analyzer on reject for re-analysis).
    # No conditional edge needed — the Command decides.
    # (Wave 2 Cut 2: the old pre_execution_approval hop in between was removed.)

    # run_execution → route_after_execution (job-65 phase 3a: zero-item
    # executions recycle through the strategy ladder; everything else routes
    # to cleanup via the node's Command — NO static out-edge, the D6 lesson:
    # a static edge unioned with Command routing runs BOTH destinations).
    workflow.add_edge("run_execution", "route_after_execution")

    # cleanup → nav_skill_review (capture navigation learnings post-scrape)
    workflow.add_edge("cleanup", "nav_skill_review")

    # nav_skill_review → skill_learner (or END if skill_learner skipped)
    workflow.add_edge("nav_skill_review", "skill_learner")

    # skill_learner → dagster_converter → store_job_listings → END
    workflow.add_edge("skill_learner", "dagster_converter")
    workflow.add_edge("dagster_converter", "store_job_listings")
    workflow.add_edge("store_job_listings", END)

    # human_approval → conditional resume routing
    workflow.add_conditional_edges(
        "human_approval",
        route_from_human_approval,
        {
            "setup_workspace": "setup_workspace",
            "scraper_analyzer": "scraper_analyzer",
            "code_writer": "code_writer",
            "code_tester": "code_tester",
            "field_confirmation": "field_confirmation",
            "run_execution": "run_execution",
            "skill_learner": "skill_learner",
            "product_analyzer": "product_analyzer",
            "browser_traverse": "browser_traverse",
            "nav_skill_review": "nav_skill_review",
            "site_analyzer": "site_analyzer",
            "update_tracker_analysis": "update_tracker_analysis",
            "normalize_fields": "normalize_fields",
            "cleanup": "cleanup",
            "__end__": END,
        },
    )

    # ── Compile ─────────────────────────────────────────────────────────
    compiled = workflow.compile(checkpointer=checkpointer)

    logger.info("Scrape graph compiled with %d nodes", len(workflow.nodes))
    # No per-node INFO dump here: ~26 extra lines per compile that greps read
    # as park/deadman events (audit M6 clause 3). The node inventory is the
    # `workflow.nodes` iterable, not the log.

    return compiled


# ═══════════════════════════════════════════════════════════════════════════
# Edge helper functions (not exposed as nodes)
# ═══════════════════════════════════════════════════════════════════════════


def _route_after_site_analyzer(state: ScrapeState) -> str:
    """Route after site_analyzer based on input_mode.

    - navigation/list_page/search_term → browser_traverse (browser-driven navigation)
    - url_list → update_tracker_analysis (existing product/content analysis flow)
    """
    input_mode = state.get("input_mode", "url_list")
    if input_mode in ("navigation", "list_page", "search_term"):
        logger.info(
            "_route_after_site_analyzer: input_mode=%s → browser_traverse",
            input_mode,
        )
        return "browser_traverse"
    logger.info(
        "_route_after_site_analyzer: input_mode=%s → update_tracker_analysis",
        input_mode,
    )
    return "update_tracker_analysis"


__all__ = ["build_scrape_graph"]
