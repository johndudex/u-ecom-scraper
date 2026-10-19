"""Present sample products for human approval.

[HIP #7] Runs the scraper on up to 5 sample products from input_urls.json,
presents extracted data, and interrupts for user approval.  On rejection [G1]
loops back to ``product_analyzer`` for re-analysis (max 2 full cycles).
If input_urls.json does not exist, shows fields from product_analysis.json
(the initial product URL analysis).
"""

import json
import logging
import os
import subprocess

from langgraph.types import Command, interrupt

from ..constants import MAX_TEST_RETRIES
from ..decisions import DECISION_APPROVE, _parse_decision, build_decisions
from ..state import ScrapeState

logger = logging.getLogger(__name__)

MAX_REANALYZE_CYCLES = 2


def _pass_terminal_update(state: ScrapeState) -> dict:
    """[wave-67 L2] The clean-pass latch. A BUDGETED arrival here is a
    PASS-terminal route: the only arms that route field_confirmation with fix
    budget remaining are the clean-PASS arm and the ground-truth override
    (route_after_testing). The exhausted mercy ships arrive at MAX retries —
    those are not clean passes and must not latch. The test router's strategy
    cascade reads the latch: once a PASS shipped, a later strategy-class
    verdict downgrades to a targeted code-fix instead of abandoning the
    proven strategy (1307: two post-PASS strategy-switch cascades + 3 writer
    windows re-derived the identical http_navigation artifact, 35min)."""
    try:
        if int(state.get("test_retry_count") or 0) < MAX_TEST_RETRIES:
            return {"clean_pass_seen": True}
    except Exception:
        pass
    return {}
FIELD_CONFIRMATION_SAMPLE_COUNT = 5

BROWSER_METHODS = {
    "undetected_chromedriver",
    "seleniumbase_uc",
    "playwright",
    "undetected_chromedriver_scraper",
    "stealth_browser",
    "uc_chrome",
}


def _get_project_root() -> str:
    try:
        from django.conf import settings

        if hasattr(settings, "PROJECT_ROOT"):
            return str(settings.PROJECT_ROOT)
    except Exception:
        pass
    return os.getcwd()


def _needs_browser_queue(scraper_path: str, scraping_method: str) -> bool:
    if scraping_method in BROWSER_METHODS:
        return True
    try:
        with open(scraper_path, encoding="utf-8") as fh:
            head = fh.read(2000).lower()
        for indicator in (
            "seleniumbase",
            "undetected",
            "uc_open",
            "uc_mode",
            "chrome_driver",
            "selenium",
        ):
            if indicator in head:
                return True
    except Exception:
        pass
    return False


def _build_field_summary_from_analysis(slug: str, root: str) -> str:
    """Build a field summary from product_analysis.json when input_urls.json is missing."""
    analysis_path = os.path.join(root, "workspace", slug, "product_analysis.json")
    if not os.path.isfile(analysis_path):
        return "No product analysis or input URLs available."

    try:
        with open(analysis_path, encoding="utf-8") as fh:
            analysis = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        return f"Product analysis file could not be read: {exc}"

    fields = analysis.get("fields", {})
    if not fields:
        return "Product analysis has no field mappings."

    lines = [
        f"Fields mapped from initial product page ({analysis.get('analyzed_products', '?')} products):"
    ]
    for field_name, field_info in fields.items():
        if isinstance(field_info, dict):
            method = field_info.get("method", "?")
            selector = field_info.get("selector", "")
            examples = field_info.get("examples", [])
            tested = field_info.get("tested", False)
            status = "tested" if tested else "untested"
            line = f"  - {field_name}: [{method}] {selector} ({status})"
            if examples:
                line += f" e.g. {examples[0]}"
            lines.append(line)
        else:
            lines.append(f"  - {field_name}: {field_info}")

    return "\n".join(lines)


def _find_latest_output(slug: str, root: str) -> str | None:
    workspace_dir = os.path.join(root, "workspace", slug)
    if not os.path.isdir(workspace_dir):
        return None
    candidates = sorted(
        [
            os.path.join(workspace_dir, f)
            for f in os.listdir(workspace_dir)
            if f.startswith("output_") and f.endswith(".json")
        ]
    )
    return candidates[-1] if candidates else None


def _format_output_products(output_path: str, output_key: str = "products",
                            allowed: set[str] | None = None,
                            schema_nested: dict | None = None) -> str:
    try:
        with open(output_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        return f"(output file could not be read: {exc})"

    items = data.get(output_key, [])
    if not items:
        for key in ("products", "articles", "jobs", "threads", "results", "pages"):
            items = data.get(key, [])
            if items:
                break
    if not items:
        return "(scraper produced 0 items)"

    # DISPLAY-ONLY prune: work on shallow copies so the on-disk workspace file
    # (read by route_after_testing as ground truth) is never mutated. When a
    # schema is present the sample then shows the same field-set + nested shape
    # the final output will have.
    if allowed or schema_nested:
        try:
            from src.content_types import prune_record_to_schema
            items = [prune_record_to_schema(dict(p), allowed, schema_nested) for p in items]
        except Exception:
            pass

    meta = data.get("metadata", {})
    label = output_key.rstrip("s")
    lines = [
        f"{output_key.title()} extracted: {len(items)}",
        f"Duration: {meta.get('scraping_duration_seconds', '?')}s",
        f"Failed: {meta.get('failed_products', meta.get('failed_items', '?'))}",
        "",
    ]

    # When a schema is present, render each item's ACTUAL surviving keys (so the
    # preview matches the output, including nested fields). Otherwise keep the
    # hardcoded field list (byte-identical to legacy behavior).
    if allowed or schema_nested:
        for i, p in enumerate(items[:5], 1):
            lines.append(f"--- {label.title()} {i} ---")
            for field, val in p.items():
                if val:
                    lines.append(f"  {field}: {str(val)[:120]}")
            lines.append("")
    else:
        universal_fields = ["title", "url", "status_code", "remarks"]
        product_fields = ["price", "original_price", "availability", "currency", "brand", "sku"]
        all_display_fields = universal_fields + product_fields
        for i, p in enumerate(items[:5], 1):
            lines.append(f"--- {label.title()} {i} ---")
            for field in all_display_fields:
                val = p.get(field, "")
                if val:
                    val_str = str(val)[:120]
                    lines.append(f"  {field}: {val_str}")
            for field in ["author", "company", "location", "salary", "publish_date", "content", "rank", "snippet", "description"]:
                val = p.get(field, "")
                if val:
                    val_str = str(val)[:120]
                    lines.append(f"  {field}: {val_str[:80]}")
            lines.append("")

    return "\n".join(lines)[:4000]


def _item_label(state: ScrapeState) -> str:
    """Human-readable plural label for the content being scraped (e.g.
    'products', 'jobs', 'articles'). Folded over from pre_execution_approval
    during the Wave 2 Cut 2 gate merge."""
    content_type_config = state.get("content_type_config", {})
    if content_type_config and "output_key" in content_type_config:
        key = content_type_config["output_key"]
        if key == "products":
            return "products"
        return key.rstrip("s")
    return "items"


def _estimate_item_count(state: ScrapeState, slug: str, root: str) -> int:
    """Estimate how many items the full scrape will process.

    Mirrors pre_execution_approval's logic (now merged here): read
    input_urls.json's ``urls`` list; fall back to ``item_count``/``product_count``
    in state when the file is absent (e.g. discovery-driven jobs). Returns 0
    only when neither source has data.
    """
    item_count = state.get("item_count", 0) or state.get("product_count", 0)
    input_path = os.path.join(root, "workspace", slug, "input_urls.json")
    try:
        with open(input_path) as fh:
            data = json.load(fh)
            urls = data.get("urls", [])
            if urls:
                return len(urls)
    except Exception:
        pass
    return item_count or 0


def _execute_after_fail_row(state: ScrapeState) -> str | None:
    """[w6h W1] Telemetry row naming the moment a known-failed draft is
    auto-executed (the 690 seam): the ``skip_approvals`` arm runs below every
    approval gate, so a tester FAIL arriving here executes ungated. The denial
    itself is NOT in state (it only ever existed as a
    ``route_after_testing`` cascade row), so it is RE-DERIVED through the
    wave-32 guard (``route_after_testing._remap_proven_dead``) — never a
    re-implementation that can drift from it. TELEMETRY ONLY: routing, state
    and timing are untouched, because the only other fire of this arm (job
    680 nordstrom) EXECUTED AND PASSED — a veto keyed on this shape would
    have flipped a legitimate pass (false-veto rate 50%, n=2). Plan:
    scratch/w6h_w1_plan.md (GUARDIAN-APPROVED).

    Returns the single-line row content, or None when there is no report to
    name (or the report is unreadable). Fires on any non-PASS verdict,
    including UNKNOWN. Every read is guarded: a surprise degrades to a
    truthful row (``remap_denied=unknown``) or None — never raises.
    """
    try:
        report = state.get("test_report") if isinstance(state, dict) else None
        if not isinstance(report, dict):
            return None
        assessment = str(report.get("overall_assessment") or "UNKNOWN")
        if assessment == "PASS":
            return None
        issues = report.get("issues") or []
        if not isinstance(issues, list):
            issues = []
        n_high = 0
        for issue in issues:
            try:
                if str((issue or {}).get("severity", "")).lower() == "high":
                    n_high += 1
            except Exception:
                continue
        try:
            confidence = float(report.get("confidence_score") or 0.0)
        except Exception:
            confidence = 0.0
        try:
            retry = int(state.get("test_retry_count") or 0)
        except Exception:
            retry = 0
        remediation = report.get("remediation")
        if not isinstance(remediation, dict):
            remediation = {}
        fields = remediation.get("fields")
        if not isinstance(fields, list):
            fields = []
        remap_denied = "false"
        try:
            if remediation.get("target") == "mapping":
                from .route_after_testing import _remap_proven_dead

                remap_denied = (
                    "true" if _remap_proven_dead(state, fields) else "false"
                )
        except Exception:
            remap_denied = "unknown"
        return (
            f"[EXECUTE-AFTER-FAIL] verdict={assessment} high={n_high} "
            f"issues={len(issues)} confidence={confidence:.2f} "
            f"retry={retry}/{MAX_TEST_RETRIES} "
            f"remap_denied={remap_denied} fields={fields or []}"
        )
    except Exception as exc:
        logger.warning(
            "[EXECUTE-AFTER-FAIL] telemetry build failed (job %s): %s",
            state.get("job_id") if isinstance(state, dict) else None,
            exc,
        )
        return None


def field_confirmation(state: ScrapeState) -> Command:
    slug = state["site_slug"]
    root = _get_project_root()
    scraper_path = os.path.join(root, "workspace", slug, "scraper_draft.py")
    input_path = os.path.join(root, "workspace", slug, "input_urls.json")

    ct_config = state.get("content_type_config", {})
    output_key = ct_config.get("output_key", "products") if ct_config else "products"

    # Schema conformance for the approval sample (display-only). When the user
    # gave a schema, prune a COPY so the preview matches the final output's
    # field-set + nested shape. allowed=None when no target_fields → show all.
    try:
        from src.content_types import resolve_allowed_fields
        _fc_allowed = resolve_allowed_fields(state.get("target_fields") or [], state.get("output_schema") or {})
    except Exception:
        _fc_allowed = None
    _fc_nested = state.get("nested_schema") or None

    if state.get("sample_only", False):
        job_id = state.get("job_id", 0)
        logger.info(
            "field_confirmation: skipping (sample_only mode), going to execution"
        )
        try:
            from django.utils.timezone import now as dj_now
            from scraper.models import Step

            Step.objects.filter(job_id=job_id, phase="field_confirmation").update(
                status=Step.STATUS_DONE, completed_at=dj_now()
            )
            Step.objects.filter(job_id=job_id, phase="execution").update(
                status=Step.STATUS_DONE, completed_at=dj_now()
            )
        except Exception:
            pass
        return Command(goto="run_execution")

    if not os.path.isfile(scraper_path):
        logger.error("field_confirmation: scraper not found at %s", scraper_path)
        return Command(
            update={"error_message": "scraper_draft.py not found"},
            goto="cleanup",
        )

    sample_text = ""

    input_mode = state.get("input_mode", "url_list")
    search_criteria = state.get("search_criteria", "")

    # `search_criteria` is a production filter ONLY for search_term jobs
    # (run_execution.py has the same gate + rationale). For navigation/
    # list_page it is a discovery hint — don't filter the sample by keyword.
    if input_mode == "search_term" and search_criteria:
        cmd_args = [
            "--query",
            search_criteria,
            "--sample",
        ]

        scraping_method = state.get("scraping_method", "")
        if _needs_browser_queue(scraper_path, scraping_method):
            output = _run_sample_via_queue(scraper_path, cmd_args)
        else:
            output = _run_sample_in_process(scraper_path, cmd_args, root)

        sample_text = output[:3000] if output.strip() else ""

        if not sample_text:
            output_file = _find_latest_output(slug, root)
            if output_file:
                logger.info("field_confirmation: reading output file %s", output_file)
                sample_text = _format_output_products(output_file, output_key, allowed=_fc_allowed, schema_nested=_fc_nested)
    elif os.path.isfile(input_path):
        cmd_args = [
            "--input",
            input_path,
            "--sample",
            str(FIELD_CONFIRMATION_SAMPLE_COUNT),
        ]

        scraping_method = state.get("scraping_method", "")
        if _needs_browser_queue(scraper_path, scraping_method):
            output = _run_sample_via_queue(scraper_path, cmd_args)
        else:
            output = _run_sample_in_process(scraper_path, cmd_args, root)

        sample_text = output[:3000] if output.strip() else ""

        if not sample_text:
            output_file = _find_latest_output(slug, root)
            if output_file:
                logger.info("field_confirmation: reading output file %s", output_file)
                sample_text = _format_output_products(output_file, output_key, allowed=_fc_allowed, schema_nested=_fc_nested)
    else:
        logger.info(
            "field_confirmation: input_urls.json not found, reading latest output"
        )
        # Bug C fix (deterministic): the OLD code ran the scraper with --urls
        # <single sample URL> → ALWAYS extracted exactly 1 item (manny-abascal)
        # → 1 < 3 ground-truth → cascade → the whack-a-mole root cause. Instead,
        # just read the latest output file that code_tester already produced
        # (which may have 5+ items from --input testing). If no output exists,
        # skip the sample — do NOT poison the gate with a 1-item --urls run.
        output_file = _find_latest_output(slug, root)
        if output_file:
            logger.info(
                "field_confirmation: reading output file %s", output_file
            )
            sample_text = _format_output_products(output_file, output_key, allowed=_fc_allowed, schema_nested=_fc_nested)
        else:
            sample_text = ""

    if not sample_text:
        report = state.get("test_report")
        if report:
            assessment = report.get("overall_assessment", "UNKNOWN")
            issues = report.get("issues", [])
            issue_lines = []
            for issue in issues[:5]:
                severity = issue.get("severity", "?")
                desc = issue.get("description", issue.get("field", "?"))
                issue_lines.append(f"  - [{severity.upper()}] {desc}")
            issue_text = (
                "\n".join(issue_lines) if issue_lines else "  (no issues listed)"
            )
            sample_text = (
                f"Test assessment: {assessment}\n"
                f"Issues found:\n{issue_text}\n\n"
                f"Full test report at: workspace/{slug}/test_report.json"
            )
        else:
            sample_text = _build_field_summary_from_analysis(slug, root)

    _persist_field_confirmation_sample(state.get("job_id", 0), sample_text)

    # Intake jobs run unattended — skip the sample-approval gate, proceed to
    # execution. (Homepage jobs still pause here for review.)
    if state.get("skip_approvals", False):
        logger.info("field_confirmation: skip_approvals → auto-approve (job %s)", state.get("job_id"))
        # [w6h W1] Telemetry-only: name the moment a known-failed draft is
        # auto-executed (the 690 seam). No routing/state change — job 680
        # PASSED through this same arm, so this row must never become a veto.
        try:
            _eaf_row = _execute_after_fail_row(state)
            if _eaf_row and state.get("job_id"):
                from ..graph import _log_event_row

                _log_event_row(
                    state.get("job_id"), "field_confirmation", _eaf_row
                )
        except Exception as exc:
            logger.warning(
                "execute-after-fail telemetry failed for job %s: %s",
                state.get("job_id"),
                exc,
            )
        return Command(update=_pass_terminal_update(state), goto="run_execution")

    # (Wave 2 Cut 2) Fold the pre_execution_approval gate's item-count estimate
    # into THIS interrupt so the single gate shows both the sample fields AND
    # how many items the full scrape will process. An approve below routes
    # straight to run_execution (the old second gate was removed).
    estimated_count = _estimate_item_count(state, slug, root)
    label = _item_label(state)
    if estimated_count > 0:
        message = (
            f"Ready to scrape ~{estimated_count} {label} from '{slug}'. "
            "Review the sample extraction below. Approve to proceed with the "
            "full scrape, or reject to re-analyze."
        )
    else:
        message = (
            "Review the sample extraction below. Approve to proceed with the "
            "full scrape, or reject to re-analyze."
        )

    human_response = interrupt(
        {
            "reason": "field_confirmation",
            "message": message,
            "sample_output": sample_text,
            "estimated_products": estimated_count,
            "decisions": build_decisions(
                approve_label="Approve",
                reject_label="Reject",
                reject_with_feedback=True,
            ),
        }
    )

    decision = _parse_decision(human_response)
    feedback = decision.get("feedback", "")

    _persist_field_confirmation_decision(state.get("job_id", 0), decision, feedback)

    if decision.get("decision") == DECISION_APPROVE:
        logger.info("field_confirmation: user approved samples")
        # (Wave 2 Cut 2) the old second gate (pre_execution_approval) was merged
        # into THIS interrupt — the item-count estimate is now shown above, so an
        # approve routes straight to run_execution.
        return Command(update=_pass_terminal_update(state), goto="run_execution")

    reanalyze = state.get("reanalyze_count", 0) + 1
    logger.info(
        "field_confirmation: user rejected, reanalyze cycle %d/%d (feedback: %s)",
        reanalyze,
        MAX_REANALYZE_CYCLES,
        feedback[:200] if feedback else "(none)",
    )

    if reanalyze < MAX_REANALYZE_CYCLES:
        return Command(
            update={
                "reanalyze_count": reanalyze,
                "human_feedback": feedback,
                "skip_site_analysis": True,
                "skip_product_analysis": False,
                "skip_code_generation": True,
            },
            goto="product_analyzer",
        )

    return Command(
        update={
            "reanalyze_count": reanalyze,
            "human_feedback": feedback,
            "interrupt_reason": "reanalyze_exhausted",
            "interrupt_message": (
                f"Product re-analysis has been attempted {reanalyze} times (max {MAX_REANALYZE_CYCLES}) "
                f"and the results were still rejected. Continue anyway to proceed with the "
                f"current scraper, or Abort to stop."
            ),
            "interrupt_options": ["Continue anyway", "Abort"],
            "interrupt_decisions": build_decisions(
                approve_label="Continue anyway",
                reject_label="Abort",
                reject_with_feedback=False,
            ),
        },
        goto="human_approval",
    )


def _run_sample_in_process(scraper_path: str, args: list[str], cwd: str) -> str:
    cmd = ["python3", scraper_path] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=cwd,
        )
        return result.stdout[:5000]
    except subprocess.TimeoutExpired:
        return "[timeout] scraper timed out on sample run"
    except Exception as exc:
        return f"[error] {exc}"


def _read_sibling_files(scraper_path: str) -> dict[str, str]:
    """Read input_urls.json + discovery_config.json from the scraper's dir (for stateless /scrape staging)."""
    extra: dict[str, str] = {}
    d = os.path.dirname(scraper_path)
    for f in ("input_urls.json", "discovery_config.json"):
        p = os.path.join(d, f)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    extra[f] = fh.read()
            except OSError:
                pass
    return extra


def _run_sample_via_queue(scraper_path: str, args: list[str]) -> str:
    try:
        from django.conf import settings

        browser_service_url = getattr(
            settings, "BROWSER_SERVICE_URL", "http://browser_service:8001"
        )
        # Stateless /scrape: send the local scraper source (not a path).
        try:
            with open(scraper_path, encoding="utf-8", errors="replace") as _f:
                _source = _f.read()
        except OSError as exc:
            return f"[queue error] could not read scraper source: {exc}"
        # W8: the previous call had NO status check — a 429/502 body became
        # stdout="" and the user reviewed an empty sample as if it were real.
        from ..tools.browser_http import post_scrape_with_retry

        _res = post_scrape_with_retry(
            f"{browser_service_url}/scrape",
            {
                "scraper_source": _source,
                "scraper_name": os.path.basename(scraper_path),
                "extra_files": _read_sibling_files(scraper_path),
                "args": args,
                "timeout": 300,
                # [wave-33 C3] short probe — no crash-retry ladder.
                "max_retries": 1,
            },
            timeout=310,
        )
        if not _res.ok:
            return f"[scrape unavailable] {_res.error}"
        return (_res.data.get("stdout", "") or "")[:5000]
    except Exception as exc:
        return f"[queue error] {exc}"


def _persist_field_confirmation_sample(job_id: int, sample_text: str) -> None:
    if not job_id:
        return
    try:
        from scraper.models import SessionLog

        from agents.graph import _session_seq_alloc

        with _session_seq_alloc(job_id) as alloc:
            SessionLog.objects.create(
                job_id=job_id,
                role=SessionLog.ROLE_SYSTEM,
                agent="field_confirmation",
                content=f"Sample output presented for review:\n\n{sample_text[:4000]}",
                seq=alloc(),
            )
    except Exception as exc:
        logger.warning(
            "Failed to persist field_confirmation sample for job %s: %s", job_id, exc
        )


def _persist_field_confirmation_decision(
    job_id: int, decision: dict, feedback: str
) -> None:
    if not job_id:
        return
    try:
        from scraper.models import SessionLog

        choice = decision.get("decision", "unknown")
        lines = [f"User decision: {choice}"]
        if feedback:
            lines.append(f"Feedback: {feedback[:500]}")
        from agents.graph import _session_seq_alloc

        with _session_seq_alloc(job_id) as alloc:
            SessionLog.objects.create(
                job_id=job_id,
                role=SessionLog.ROLE_USER,
                agent="field_confirmation",
                content="\n".join(lines),
                seq=alloc(),
            )
    except Exception as exc:
        logger.warning(
            "Failed to persist field_confirmation decision for job %s: %s", job_id, exc
        )
