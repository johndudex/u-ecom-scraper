"""Celery tasks for executing the LangGraph scrape pipeline.

The primary task ``run_scrape_task`` builds the compiled StateGraph, streams
events via ``LangGraphService.stream_graph``, and finalises the job.

A secondary task ``resume_scrape_task`` re-invokes the graph with a
``Command(resume=...)`` after a human approval is resolved.

Browser-based scraper execution is handled by browser_service via HTTP,
not by a separate Celery queue.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from agents import invocation_registry
from agents.constants import BAN_ABORT_SENTINEL  # [wave-93 R-N7] scrub exempt
from celery import shared_task
from celery.exceptions import MaxRetriesExceededError, SoftTimeLimitExceeded
from celery.signals import task_failure
from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from . import lease_watch
from .admission import ADMISSION_PARK_TTL_S, admission_site_parked  # [wave-67 m3]
from .micro_lane import MICRO_QUEUE, _micro_worker_alive, route_queue_for_job
from .models import (
    _TERMINAL_JOB_STATUSES,
    Approval,
    JobListing,
    ScrapeJob,
    Step,
)
from .services import LangGraphService

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════
# Constants — kept from the old tasks.py; still useful for Step population
# ═══════════════════════════════════════════════════════════════════════════

PHASE_MAP: dict[str, str] = {
    "accessibility_check": "Accessibility Check",
    "site_analysis": "Site Analysis",
    "browser_traverse": "Browser Navigation",
    "navigation_skill_review": "Navigation Skill Review",
    "navigation_analysis": "Navigation Analysis",
    "content_analysis": "Content Analysis",
    "product_analysis": "Content Analysis",
    "scraper_analysis": "Scraper Analysis",
    "code_generation": "Code Generation",
    "testing": "Testing Loop",
    "field_confirmation": "Field Confirmation",
    "execution": "Execution",
    "cleanup": "Cleanup",
    "skill_learning": "Skill Learning",
}

AGENT_PHASE_MAP: dict[str, str] = {
    "site-analyzer": "site_analysis",
    "browser-traverse": "browser_traverse",
    "nav-skill-review": "navigation_skill_review",
    "product-analyzer": "product_analysis",
    "scraper-analyzer": "scraper_analysis",
    "code-writer": "code_generation",
    "code-tester": "testing",
    "cleanup": "cleanup",
    "skill-learner": "skill_learning",
}

# ═══════════════════════════════════════════════════════════════════════════
# Primary Celery task
# ═══════════════════════════════════════════════════════════════════════════


def _publish_job_status(job_id: int, status: str) -> None:
    try:
        LangGraphService._publish_redis(job_id, {"type": "status", "status": status})
    except Exception:
        pass


def _scope_shortfall_row(scope, scope_value, product_count) -> str:
    """[wave-48 T6 → wave-49 F2] The [SCOPE-SHORTFALL] honesty note row.

    Intake asked firstn/N and the run shipped fewer — make the gap visible
    on the job record (intake board) instead of a COMPLETED row that reads
    as success (job 1082: asked 10, shipped 2). Wave-49: the ``count <= 0``
    exemption is GONE — job 468 proved a zero-item run can be recorded
    COMPLETED (the override's zero-blindness), so asked-N-shipped-0 is
    precisely the shape this marker exists to expose.
    """
    try:
        if str(scope or "").strip().lower() != "firstn":
            return ""
        target = int(str(scope_value or "").strip() or 0)
    except (TypeError, ValueError):
        return ""
    try:
        count = int(product_count or 0)
    except (TypeError, ValueError):
        return ""
    if target <= 0 or count >= target:
        return ""
    return f"[SCOPE-SHORTFALL] asked {target}, shipped {count}"


def _override_count_items(items) -> int:
    """[wave-49 F1] The finalize ground-truth override's row counter.

    Job 468: five real $0.00 sample PDPs (``status_code: 200``) were zeroed
    because ``has_substantive_field`` tested their only payload field with
    bare truthiness. The predicate itself is fixed at the source
    (``src/content_types._field_has_value``: a typed numeric zero IS data);
    this wrapper adds the override's own invariant — a **missing**
    ``status_code`` key is not evidence of a failed fetch (only a written
    ``<= 0`` is), so absence no longer zeroes an honest extraction.
    """
    from src.content_types import has_substantive_field

    kept = 0
    for prod in items:
        if not isinstance(prod, dict):
            continue
        _sc = prod.get("status_code")
        if _sc is not None and _sc <= 0:
            continue  # written fetch failure
        if has_substantive_field(prod):
            kept += 1
    return kept


def _finalize_job_failed(
    job_id: int,
    error_message: str,
    close_steps: bool = False,
    reconcile_count: bool = True,
) -> None:
    """Persist an honest FAILED row for *job_id* (F4-safe).

    Shared by the in-task ``except`` path and the ``task_failure`` signal
    handler (worker-child process death): recycle DB connections first, then
    guard every write so the row always finalizes even on a dead connection
    (prod 284/332/333 — the failure is often the DB connection itself).

    ``reconcile_count`` [wave-58 3a] the FAILED count describes the final
    bytes — EXCEPT when the caller already adjudicated the artifact as
    not-this-run's-evidence (finalize_from_artifacts' no-execution-step
    refusal and its bar-forced failure both zero the count deliberately and
    pass False: re-reading the refused file would re-credit the exact rows
    the wave-55 arm refused).
    """
    try:
        from django.db import close_old_connections

        close_old_connections()
    except Exception:
        pass
    message = (error_message or "unknown failure")[-4000:]
    try:
        job = ScrapeJob.objects.get(pk=job_id)
    except Exception:
        logger.error("Job %s: cannot finalize FAILED — row missing", job_id)
        return
    job.status = ScrapeJob.STATUS_FAILED
    job.error_message = message  # tail: keep the exception, not the banner
    job.completed_at = timezone.now()
    # [wave-58 3a / critique S4] The crash path writes FAILED rows too — the
    # same describe-the-bytes rule applies here (best-effort: a count
    # correction must never un-fail the row). The reconciler saves its own
    # field so the F4-guarded save below keeps its exact contract.
    if reconcile_count:
        try:
            _reconcile_failed_product_count(job)
        except Exception:
            pass
    try:
        job.save(update_fields=["status", "error_message", "completed_at"])
    except Exception:
        try:
            job = ScrapeJob.objects.get(pk=job_id)  # fresh instance+connection
            job.status = ScrapeJob.STATUS_FAILED
            job.error_message = message
            job.completed_at = timezone.now()
            if reconcile_count:
                try:
                    _reconcile_failed_product_count(job)
                except Exception:
                    pass
            job.save(update_fields=[
                "status", "error_message", "completed_at"])
        except Exception:
            logger.error("Job %s: could not persist FAILED status (job stranded)", job_id)
    try:
        _publish_job_status(job_id, ScrapeJob.STATUS_FAILED)
    except Exception:
        pass
    if close_steps:
        # A SIGKILLed child leaves Step rows RUNNING forever (UI shows a phase
        # that will never finish); the in-task path doesn't need this because
        # _run_graph_job's own finalization closes them.
        try:
            Step.objects.filter(
                job_id=job_id, status__in=(Step.STATUS_RUNNING, Step.STATUS_PENDING)
            ).update(status=Step.STATUS_FAILED, completed_at=timezone.now())
        except Exception:
            pass
    try:
        from scraper.models import Site

        db_site = Site.objects.filter(url=(job.url or "").rstrip("/")).first()
        if db_site and db_site.status == "in_progress":
            db_site.status = "failed"
            db_site.save(update_fields=["status"])
            logger.info("Job %s: reset Site '%s' to failed", job_id, db_site.slug)
    except Exception:
        pass


def _output_artifact_item_count(job: ScrapeJob) -> int:
    """[wave-37 W37-3a] Count real records in the job's output artifact.

    The universal execution evidence (any content type): the record-array
    the runner wrote, read through the artifacts store with a direct-path
    fallback. Unreadable/missing/empty → 0 (never invents evidence).
    """
    if not job.output_file:
        return 0
    out: Any = None
    try:
        import json

        import src.artifacts as artifacts

        out = json.loads(artifacts.read_text(job.output_file))
    except Exception:
        try:
            import json

            with open(job.output_file) as f:
                out = json.load(f)
        except Exception:
            return 0
    if not isinstance(out, dict):
        return 0
    for value in out.values():
        if isinstance(value, list):
            return len(value)
    return 0


def _output_file_rows(locator: str) -> list:
    """[wave-55 GAP-1] The record rows the file ``locator`` names, else ``[]``.

    The read chain `_output_file_product_count` uses — File Master key first,
    local path fallback — and the same row selection: a known record key
    (`_RESCUE_ROW_KEYS`), else the first top-level list of dicts (the rule
    `_prune_output_to_schema` / `_rename_output_keys` operate on). Anything
    unreadable, or a payload with no record rows, is ``[]``.
    """
    if not locator:
        return []
    data: Any = None
    try:
        import src.artifacts as artifacts

        data = json.loads(artifacts.read_text(locator))
    except Exception:
        try:
            with open(locator, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return []
    return _output_file_rows_from_payload(data)


def _output_file_product_count(locator: str) -> int:
    """[wave-55 C4] How many real rows does the file `locator` names hold?

    The single source of the COMPLETED ``product_count``: the file
    ``job.output_file`` points at is read (`_output_file_rows`) and its
    record rows are counted with the ground-truth override's own row
    predicate, so every arm that writes a count ends up describing the same
    bytes (prod 966 recorded pc=14 over a 2-row artifact; prod 896 carried
    10 / 548 / 618). Anything unreadable — or a payload with no record rows —
    returns 0: the caller keeps the credited count rather than zeroing a
    productive job.
    """
    return _override_count_items(_output_file_rows(locator))


def _output_file_rows_parsed(locator: str) -> tuple[bool, list]:
    """[wave-58 3a] One read, two verdicts: ``(parses, rows)``.

    ``_output_file_product_count`` returns 0 for "unreadable" AND for
    "readable, zero rows" — indistinguishable, which is exactly why its
    COMPLETED caller keeps the credited count on a 0 (never zero a
    productive job). The FAILED arm needs the distinction the other way: a
    READABLE empty artifact is positive evidence of zero rows and the
    credited count must fall to 0 (an inflated pc over an artifact that
    demonstrably holds nothing is the same lie as a deflated one), while an
    UNREADABLE file is no evidence at all and the credited count stays.
    Deriving "parses" and "count" from ONE read (critique S5) so the two
    verdicts can never disagree across two reads of a flaky locator. Same
    read chain as `_output_file_rows` (File Master key first, local path
    fallback), same row selection.
    """
    if not locator:
        return False, []
    data: Any = None
    try:
        import src.artifacts as artifacts

        payload = artifacts.read_text(locator)
        if payload:
            data = json.loads(payload)
    except Exception:
        data = None
    if data is None:
        try:
            with open(locator, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return False, []
    if not isinstance(data, (dict, list)):
        return True, []
    return True, _output_file_rows_from_payload(data)


def _output_file_rows_from_payload(data: Any) -> list:
    """The row selection of `_output_file_rows`, on an already-parsed
    payload (the wave-58 FAILED arm reuses the exact same rule).

    [wave-55 GAP-1c] A --discover-only artifact holds URL stubs, not records —
    the router's own reader refuses it (`_items_from_output_file(
    skip_discovery=True)`), so this one must too: no row count, no MISSING-CORE
    stamp off a payload that never extracted a field.
    """
    if isinstance(data, dict):
        try:
            from agents.nodes.route_after_testing import _is_discovery_output

            if _is_discovery_output(data):
                return []
        except Exception:
            pass
    rows: Any = None
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for key in _RESCUE_ROW_KEYS:
            value = data.get(key)
            if isinstance(value, list) and value:
                rows = value
                break
        if rows is None:
            for value in data.values():
                if isinstance(value, list) and value and isinstance(value[0], dict):
                    rows = value
                    break
    return rows or []


def _output_file_parses(locator: str) -> bool:
    """[wave-58 3a] Does the file ``locator`` names hold readable JSON?"""
    return _output_file_rows_parsed(locator)[0]


def _reconcile_failed_product_count(job: ScrapeJob) -> None:
    """[wave-58 3a] A FAILED row's ``product_count`` describes its final
    bytes — both directions, on BOTH finalize paths (`_finalize_job` and
    `_finalize_job_failed`, critique S4). Readable artifact with rows → the
    row count wins; readable and EMPTY → 0 (the artifact demonstrably holds
    nothing); unreadable → the credited count stays (no evidence, no
    invention). Best-effort by contract: never lets a count correction
    un-fail a row."""
    if not job.output_file:
        return
    try:
        _parses, _rows = _output_file_rows_parsed(job.output_file)
    except Exception as exc:
        logger.warning("Job %s: failed-count parse check failed: %s",
                       job.pk, exc)
        return
    if not _parses:
        return
    try:
        _file_rows = _override_count_items(_rows)
    except Exception as exc:
        logger.warning("Job %s: failed-count row count failed: %s",
                       job.pk, exc)
        return
    if _file_rows != int(job.product_count or 0):
        logger.warning(
            "Job %s: FAILED product_count %s → %s — the row count of %s",
            job.pk, job.product_count, _file_rows, job.output_file,
        )
        job.product_count = _file_rows
        try:
            # Own field, own save: callers' F4-guarded saves keep their exact
            # update_fields contracts (test_f4_db_hardening pins the literal).
            job.save(update_fields=["product_count"])
        except Exception as exc:
            logger.warning("Job %s: failed-count save failed: %s", job.pk, exc)


def _missing_core_stamp(job, schema_fields=None) -> str:
    """[wave-55 GAP-1] ``[MISSING-CORE price: 10/10 rows empty]``, "" when none.

    The finalize half of the M1 fix: the router's coverage gate remaps a null
    core column before it ships, but a run that reaches finalize anyway (an
    exhausted cascade, a mid-flight kill) landed COMPLETED with zero record of
    why. Reads the file ``job.output_file`` names (the C4 read chain, so the
    stamp describes the same bytes the count does) and judges it with the
    router's own ``null_core_columns`` — the router and the row can never
    disagree about which column died. The judged set is the SAME derivation
    the router's gate uses (``core_judged_set``: the job's own schema
    intersected with the registry core), so a requested optional field the
    site never publishes can never be stamped here after the gate let it
    through as a medium remap issue.
    """
    if not getattr(job, "output_file", ""):
        return ""
    try:
        from agents.nodes.route_after_testing import (
            _is_dead_product,
            null_core_columns,
        )

        from src.field_mapping import core_judged_set
    except Exception:
        return ""
    rows = _output_file_rows(job.output_file)
    live = [r for r in rows if isinstance(r, dict) and not _is_dead_product(r)]
    if not live:
        return ""
    judged = core_judged_set(
        schema_fields or [], job.page_type or "product")
    core = null_core_columns(
        rows, job.page_type or "product", core_field_names=judged)
    if not core:
        return ""
    total = len(live)
    return " ".join(f"[MISSING-CORE {f}: {total}/{total} rows empty]" for f in core)


# ═══════════════════════════════════════════════════════════════════════════
# [wave-55 R6b] Finalize data gates — audit M3 / M13 / M15 + the COMPLETED bar.
#
# The audit's inventory is the evidence: 1208 schylling shipped
# `"price": "$3.99"` (string), 1176 clothbase `'$200.00'` with currency None,
# 1196 senser a Max Mara coat at `price 1.0` COMPLETED, 1212 chacos 10 rows =
# 3 products, 1191 houseoffraser 10 rows / 7 titles across `#colcode=`
# variants. Nothing at the stamp judged any of it — `_finalize_job` read the
# artifact only to count it. Both COMPLETED stamps run these gates now, after
# the schema prune, so the gated rows ARE the shipped bytes.
# ═══════════════════════════════════════════════════════════════════════════

# [M13] A price below this floor — in the row's OWN currency, no FX — is a
# parse artifact, not a product price. Deliberately blunt: the constant is the
# whole mechanism, and raising it is an owner knob, never a currency
# conversion. A typed numeric zero stays data (job 468's real $0.00 samples).
MIN_PLAUSIBLE_PRICE = 0.5

# The currency symbols a price string may carry. One list so the residue strip
# and the token test cannot drift apart.
_CURRENCY_SYMBOLS = "$£€¥₹"


def _group_corroborated(raw: str, residue: str) -> bool:
    """Does a currency token FOLLOW the digits?

    [wave-55 GAP-D] The dot-group reading needs locale evidence, and a token
    anywhere in the string is not it: de-DE writes ``19.990 €`` for 19990 while
    a US site writes ``$19.990`` for 19.99 with a stray digit, so
    ``'$19.990'`` was minting 19990.0 on the strength of its own leading
    symbol — the audit's M13 failure mode (~3 orders off), landing precisely
    when a currency is present, which is always. Only the POSTFIXED shapes the
    SEK/PLN/HUF fleet ships corroborate — ``1.295 kr``, ``1.299 €`` — where a
    unit word after the number is a thousands grouping by construction. A
    leading symbol is decoration, and a leading word still leaves the dot tail
    unreadable, so both drop rather than guess.
    """
    stripped = str(raw).strip()
    digits = [i for i, ch in enumerate(stripped) if ch.isdigit()]
    if not digits:
        return False
    tail = stripped[digits[-1] + 1:]
    if residue:
        # a letter label corroborates only when it trails the number
        return bool(tail.strip("0123456789., \xa0" + _CURRENCY_SYMBOLS))
    return any(sym in tail for sym in _CURRENCY_SYMBOLS)


# [M15] A single title group over this share of the rows — or an aggregate
# duplicate-title share over it — reads as colour/fragment variant collapse.
VARIANT_COLLAPSE_RATIO = 0.6


def _parse_price_string(text: str) -> float | None:
    """[wave-55 R6b M3] A record price that shipped as a string → float.

    ``'$3.99'`` → 3.99, ``'$200.00'`` → 200.0, ``'1,299.00'`` and
    ``'1.299,00'`` → 1299.0 (both separators: the last one is the decimal),
    ``'1,299'`` → 1299.0, ``'1 299 kr'`` / ``'49,99 zł'`` / ``'3 490 Ft'`` /
    ``'Ex VAT £12.99'`` are fine (round-10 GAP-1: a short digit-free suffix is
    a currency/unit label — the audit's own fleet ships SEK/PLN/HUF).
    Anything the separators cannot resolve without guessing at the locale is
    None — ``'1.2'``, ``'1.2345'``, ``'19.990'`` (a lone 3-digit dot tail is
    either a 3-decimal price or a group one thousand times larger, and
    [wave-55 GAP-D] only a currency token AFTER the digits — ``'1.295 kr'``,
    ``'1.299 €'`` — says which; a leading ``'$'``/``'£'`` proves nothing, so
    ``'$19.990'`` and ``'kr 1.299'`` drop too), ``'Save 20%'`` — and the
    caller drops the row rather than ship a guessed number.
    """
    import re

    raw = str(text).replace("\xa0", " ").strip()
    kept = re.sub(r"[^0-9.,]", "", raw)
    if not kept.strip(".,"):
        return None
    # Whatever is left once the digits/separators/symbols go must be a short
    # currency/unit label — 'kr', 'zł', 'Ft', 'ExVAT', 'USD' — not prose. A
    # digit-free, percent-free residue of a dozen characters or fewer is a
    # label; longer is a sentence, and a '%' is a retail annotation
    # ('Save 20%'). The class is ``[^\W\d_]`` — Unicode letters, so ``\w``-in-
    # Python-3 admits 'ł' where an ``[A-Za-z]`` sketch would drop the PLN shape.
    residue = re.sub(rf"[\s0-9.,{_CURRENCY_SYMBOLS}]", "", raw)
    if residue and (
        "%" in residue or not re.fullmatch(r"[^\W\d_]{1,12}", residue, re.UNICODE)
    ):
        return None
    dot, comma = kept.rfind("."), kept.rfind(",")
    if dot >= 0 and comma >= 0:
        dec = "." if dot > comma else ","
        kept = kept.replace("," if dec == "." else ".", "")
        whole, _, frac = kept.partition(dec)
        if not frac or not (whole + frac).isdigit():
            return None
        return float(f"{whole}.{frac}")
    if dot < 0 and comma < 0:
        return float(kept) if kept.isdigit() else None
    sep = "." if dot >= 0 else ","
    whole, _, tail = kept.partition(sep)
    if not whole and tail.isdigit() and len(tail) == 2:
        return float(f"0.{tail}")  # '.99' — the retail convention
    if not whole.isdigit() or not tail.isdigit():
        return None
    if len(tail) == 2:
        return float(f"{whole}.{tail}")  # decimal
    if len(tail) == 3:
        # [round-10 GAP-2 + wave-55 GAP-D] A group reading, or a 1000x
        # corruption? The dot form is also a legitimate 3-decimal price
        # ('19.990' → 19.99 in the locale that writes decimals with a dot), so
        # take it as a thousands group only when the string is unambiguous: a
        # short non-zero head AND — on the dot form — a currency token that
        # FOLLOWS the digits. The comma form is the shape the audit's own
        # fleet ships and stays as the round-9 pin chose.
        group = (
            len(whole) in (1, 2, 3)
            and not whole.startswith("0")
            and (sep == "," or _group_corroborated(raw, residue))
        )
        return float(f"{whole}{tail}") if group else None
    return None


def _normalize_price(value) -> float | None:
    """[wave-55 R6b M3] A record price as shipped → float, None when absent.

    A typed number passes straight through (a bool is not a price); a string
    goes through `_parse_price_string`; anything else is absence. `price` is
    never *edited* here — the gate decides from the returned value and writes
    the repair itself, so a `None` from an absent field can never be confused
    with a repaired one.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return _parse_price_string(value)
    return None


def _user_wants_price_symbols(job) -> bool:
    """[wave-81 D6, live-caught on job 745] Did the user's instruction ask to
    KEEP the currency symbol in the price? The finalize PRICE-GATE's
    string→number repair arm must not silently undo a lane-3 patch the user
    explicitly requested. Checks the rerun prompt (job.notes) and the
    field guidance; a bare "symbol" mention counts only beside a price or
    currency mention. Byte-compat: jobs without such an instruction repair
    exactly as before."""
    texts = [str(getattr(job, "notes", "") or "")]
    field_notes = getattr(job, "field_notes", None)
    if isinstance(field_notes, dict):
        texts.extend(str(v) for v in field_notes.values())
    for text in texts:
        low = text.lower()
        if "currency symbol" in low:
            return True
        if "symbol" in low and ("price" in low or "currency" in low):
            return True
    return False


def _price_is_absent(value) -> bool:
    """[round-10 GAP-7] Absence is null, "" — or a digit-free string.

    Delegates to `src.field_mapping.price_string_is_absent` [wave-55 GAP-C]:
    one absence definition, so the gate and the null-column predicate can
    never disagree about whether 'Book an appointment' is a price.
    """
    from src.field_mapping import price_string_is_absent

    return price_string_is_absent(value)


def _gate_output_rows(
    rows: list, keep_price_symbols: bool = False
) -> tuple[list, list[str], bool]:
    """[wave-55 R6b M3 + M13] The price gates over one record list.

    Returns ``(kept_rows, note_rows, changed)``. A string price is repaired IN
    the kept row when the digits resolve; a row whose price cannot be parsed,
    or whose price sits below the plausibility floor, is DROPPED from the
    artifact — the note on the job row is the dropped-reason record, because
    the job row is the only surface the operator reads once the workspace is
    gone. A price with no currency is flagged, never silently passed and never
    fatal. [round-10 GAP-7] A digit-free price string ('Book an appointment')
    is a null price spelled in prose — it is not this gate's verdict either:
    the MISSING-CORE coverage stamp and the bar's wall carve-out own it, so a
    site is not failed for how its producer spelled 'no price'. ``changed`` is
    True when the artifact must be rewritten — repairs mutate the kept dicts
    in place, so a list identity/equality check cannot see them.
    """
    kept: list = []
    notes: list[str] = []
    changed = False
    repaired = dropped_string = dropped_floor = currency_missing = 0
    kept_symbols = 0
    unpriced = 0
    for row in rows:
        if not isinstance(row, dict):
            kept.append(row)  # not a record — another reader's problem
            continue
        raw = row.get("price")
        numeric = _normalize_price(raw)
        # [wave-56b F9] Zero and null are not prices: the floor's `!= 0`
        # exempted them and the notes never said how many shipped — job 589
        # retained 92 zero-price + 214 null-price rows behind a disclosure
        # that understated retained bad prices ~8x. Count what the gate
        # keeps unpriced; the MISSING-CORE stamp owns the verdict (GAP-7),
        # this gate owns the honesty about what it retained.
        if numeric is None and isinstance(raw, str) and not _price_is_absent(raw):
            dropped_string += 1  # a price that claimed digits, unparseably
            changed = True
            continue
        if numeric is not None and numeric != 0 and numeric < MIN_PLAUSIBLE_PRICE:
            dropped_floor += 1
            changed = True
            continue
        # [wave-56b critique fix] Counted AFTER the drop arms so a row the
        # gate drops (unparseable price string) is not double-counted as
        # both "dropped" and "retained unpriced".
        if "price" in row and (numeric is None or numeric == 0):
            unpriced += 1
        if numeric is not None and isinstance(raw, str):
            # [wave-81 D6, live-caught on job 745] When the user EXPLICITLY
            # asked to keep the currency symbol in the price, the string IS
            # the deliverable — the string→number repair would silently undo
            # the lane-3 patch the writer just made. Keep the string.
            if keep_price_symbols:
                kept_symbols += 1
            else:
                row["price"] = numeric
                repaired += 1
                changed = True
        if (
            numeric is not None
            and not str(row.get("currency") or "").strip()
            and not (keep_price_symbols and isinstance(raw, str))
        ):
            # symbol retained inside the price string ⇒ not a currency-miss
            currency_missing += 1
        kept.append(row)
    if kept_symbols:
        notes.append(
            f"[PRICE-GATE] kept {kept_symbols} price string(s) with the "
            "currency symbol per the user's instruction")
    if repaired:
        notes.append(
            f"[PRICE-GATE] {repaired} row(s) repaired: string price normalised "
            "to a number")
    if dropped_string:
        notes.append(
            f"[PRICE-GATE] {dropped_string} row(s) dropped: price not "
            "parseable as a number")
    if dropped_floor:
        notes.append(
            f"[PRICE-GATE] {dropped_floor} row(s) dropped: price below the "
            f"{MIN_PLAUSIBLE_PRICE} floor")
    if unpriced:
        # No "MISSING-CORE" wording here: that token is the coverage stamp's
        # reserved marker on the operator surface (a job that never asked for
        # price must never read as MISSING-CORE-stamped).
        notes.append(
            f"[PRICE-GATE] {unpriced}/{len(kept)} row(s) retained at a zero "
            "or null price — disclosed, not counted as priced")
    if currency_missing:
        notes.append(
            f"[CURRENCY-MISSING] {currency_missing}/{len(kept)} row(s) carry a "
            "price with no currency")
    return kept, notes, changed


def _variant_collapse_note(rows: list, title_key: str = "title") -> str:
    """[wave-55 R6b M15] The duplicate-title disclosure, "" when all distinct.

    Prod 1212 shipped 10 rows for 3 products (SFCC colourways) and prod 1191
    10 rows / 7 titles across ``#colcode=`` fragments — both read as a richer
    haul than they were. Two triggers, one note: a single title group over
    `VARIANT_COLLAPSE_RATIO` of the rows (the audit's literal wording), or the
    aggregate duplicate-title share over it (which is what catches a
    multi-product collapse where no one title dominates). Under the threshold
    a duplicate is still disclosed — never silently passed — just not called a
    collapse. [wave-73] ``title_key`` is the schema-resolved title-ish key —
    the 1772-class job whose rows carry ``product name`` must disclose on the
    key it actually ships, not on a literal ``title`` it was never asked for.
    """
    from collections import Counter

    titles = [str(r.get(title_key) or "").strip().casefold()
              for r in rows if isinstance(r, dict)]
    titles = [t for t in titles if t]
    total = len(titles)
    if total < 2:
        return ""
    counts = Counter(titles)
    distinct = len(counts)
    if distinct == total:
        return ""
    dup_share = 1 - distinct / total
    detail = f"{total} rows / {distinct} distinct titles ({dup_share:.0%} duplicated)"
    if (max(counts.values()) / total) > VARIANT_COLLAPSE_RATIO \
            or dup_share > VARIANT_COLLAPSE_RATIO:
        return (f"[VARIANT-COLLAPSE] {detail} — colour/fragment variant rows "
                "are presented as distinct products")
    return f"[DUPLICATE-TITLES] {detail}"


# ═══════════════════════════════════════════════════════════════════════════
# [wave-73] The schema-aware COMPLETED bar (Row 92b: jobs 1790/1772)
# ═══════════════════════════════════════════════════════════════════════════

# The standing bar reads literal ``title`` + ``price`` — but a partner job
# whose schema IS the request body (the api carve-out returns the mapping
# identity deliberately) ships rows keyed by THAT schema: ``current_price``,
# ``product name``, ``description`` ... The bar killed real hauls because the
# keys it demanded were never in the contract. The resolver below maps the
# job's declared fields to the title-ish / price-ish keys, and row-ness is
# judged through them; jobs whose schema already says ``title``/``price`` (or
# that declare nothing) resolve to CANONICAL mode — byte-for-byte today's bar.

# [wave-73 S6 hardening] Text values that are structurally present but carry
# no information: a row whose only populated declared fields are these is the
# junk shape the bar exists to fail ({current_price: 0.0, description: "-",
# id: "0", remarks: "In Stock"} passed every strip-only check).
_PLACEHOLDER_TEXT_VALUES = frozenset({
    "", "-", "--", "—", "–", "n/a", "n.a.", "na", "null", "none", "nil",
    "tbd", "tba", "unknown", "in stock", "instock", "out of stock",
    "sold out", "available", "unavailable", "backordered",
    "pre-order", "preorder", "true", "false", "yes", "no", "0", "0.0",
})
_CHALLENGE_TEXT_MARKERS = (
    "just a moment", "access denied", "attention required",
    "pardon our interruption", "are you a robot", "verify you are",
    "captcha", "unusual traffic", "checking your browser",
    "enable javascript", "request blocked", "bot verification",
)
# Secondary/old-price spellings are NOT the bar's price: a schema that only
# declares ``previous_price`` has no selling price to demand.
_SECONDARY_PRICE_TOKENS = (
    "previous", "old", "was", "rrp", "list", "original", "msrp",
    "compare", "strike",
)
_TITLE_NAME_EXACT_CHIPS = frozenset({
    "name", "product name", "product_name", "item name", "item_name",
    "full name", "product title", "producttitle",
})


def _text_has_substance(value) -> bool:
    """[wave-73 S6] The text-side realness rule: length ≥ 2, not a
    placeholder from the denylist, no challenge-page marker. A lone "0", a
    "-", an "In Stock" — the constructed false-pass's whole wardrobe — is
    not substance."""
    s = str(value if value is not None else "").strip()
    if len(s) < 2:
        return False
    c = s.casefold()
    if c in _PLACEHOLDER_TEXT_VALUES:
        return False
    return not any(m in c for m in _CHALLENGE_TEXT_MARKERS)


def _schema_bar_keys(declared, analysis=None) -> dict:
    """[wave-73] Which declared output keys are the bar's title-ish /
    price-ish, and what row form judges them.

    ``declared`` is the job's shipped key list (post-mapping keys when the
    wave-36 mapping resolved, else the intake chips verbatim); ``analysis``
    is the content analyzer's artifact (``content_analysis``) whose
    ``fields[chip].selector`` map is the in-graph evidence of what maps to
    what. Resolution per role: literal key → alias table (ALIAS_FIELDS,
    reversed) → chip heuristics (``current_price`` beats ``previous_price``;
    ``rrp``/``was-price`` are NOT the selling price) → the artifact's
    selector hints (a chip named ``charge`` whose source is
    ``JSON-LD Product.offers.price`` is price-ish).

    Modes: ``canonical`` (declared empty, or both roles resolved to the
    literal ``title``/``price``) keeps today's bar byte-for-byte; ``both``
    (a renamed title-ish AND price-ish) demands substantive title + numeric
    price under the resolved keys — 1772's shape; ``any`` (one role or
    neither resolved) demands ≥1 real non-bookkeeping declared value —
    1790's shape. Bookkeeping fields (url/src_url/scraped_at/status_code)
    never resolve to a role and are excluded from the declared list.
    """
    clean: list[str] = []
    for f in declared or []:
        s = str(f or "").strip()
        try:
            from src.content_types import BOOKKEEPING_FIELDS

            if s and s not in BOOKKEEPING_FIELDS:
                clean.append(s)
        except Exception:
            if s:
                clean.append(s)
    if not clean:
        return {"title": "title", "price": "price", "declared": [],
                "mode": "canonical"}
    try:
        from src.field_mapping import ALIAS_FIELDS as _ALIASES

        title_aliases = {k for k, v in _ALIASES.items() if v == "title"}
        price_aliases = {k for k, v in _ALIASES.items() if v == "price"}
    except Exception:
        title_aliases, price_aliases = set(), set()
    low = {c.casefold(): c for c in clean}

    def _artifact_hint(kind: str):
        try:
            fields = (analysis or {}).get("fields") or {}
        except Exception:
            return None
        pattern = (r"(?:^|[./_\-])(?:name|title|headline)$"
                   if kind == "title" else r"(?:^|[./_\-])price$")
        for chip, spec in fields.items():
            key = str(chip or "").strip()
            if key not in low:
                continue
            selector = str((spec or {}).get("selector") or "").casefold()
            if re.search(pattern, selector):
                return low[key]
        return None

    def _resolve(kind: str):
        literal = "title" if kind == "title" else "price"
        if literal in low:
            return low[literal]
        aliases = title_aliases if kind == "title" else price_aliases
        for c in clean:
            if c.casefold() in aliases:
                return c
        if kind == "title":
            for c in clean:
                cf = c.casefold()
                if "title" in cf or cf in _TITLE_NAME_EXACT_CHIPS:
                    return c
        else:
            cands = [c for c in clean
                     if "price" in c.casefold() or "cost" in c.casefold()]
            preferred = [c for c in cands
                         if not any(t in c.casefold()
                                    for t in _SECONDARY_PRICE_TOKENS)]
            if preferred:
                return preferred[0]
            if cands:
                return cands[0]
        return _artifact_hint(kind)

    title_key, price_key = _resolve("title"), _resolve("price")
    if title_key == "title" and price_key == "price":
        mode = "canonical"
    elif title_key and price_key:
        mode = "both"
    elif title_key or price_key:
        mode = "any"
    else:
        mode = "canonical"
    return {"title": title_key, "price": price_key, "declared": clean,
            "mode": mode}


def _row_has_any_real_declared_value(row: dict, declared, price_key) -> bool:
    """[wave-73 ``any`` form] One real non-bookkeeping declared value.

    The resolved price-ish key must carry a numeric value > 0 (a lone typed
    zero is NOT enough when it is the schema's only candidate — S6's
    ``current_price: 0.0``); every other declared field must carry text with
    substance (``_text_has_substance``)."""
    try:
        from src.content_types import BOOKKEEPING_FIELDS
    except Exception:
        BOOKKEEPING_FIELDS = ()
    for f in declared or []:
        if f in BOOKKEEPING_FIELDS:
            continue
        value = row.get(f)
        if price_key and f == price_key:
            price = _normalize_price(value)
            if price is not None and price > 0:
                return True
        elif _text_has_substance(value):
            return True
    return False


def _job_declared_fields(job) -> list[str]:
    """[wave-73] The job's declared output keys: the mapping-resolved keys
    when the wave-36 mapping fired (they are the shipped key order), else the
    intake chips verbatim. The resolver consumes this — both stamp paths
    agree on it."""
    try:
        from src.field_mapping import resolved_fields_from_mapping

        blob = (job.field_mapping
                if isinstance(getattr(job, "field_mapping", None), dict)
                else None)
        resolved = resolved_fields_from_mapping(blob)
        if resolved:
            return [str(f) for f in resolved]
    except Exception:
        pass
    return [str(f).strip() for f in (getattr(job, "target_fields", None) or [])
            if f and str(f).strip()]


def _uniform_haul_reason(rows, page_type, bar_keys) -> str:
    """[wave-73 S6 uniformity] N rows repeating ONE declared-value tuple is
    one record, not N — a substance-passing repeat the row rule cannot see.

    Only the ``any`` form consults it (the ``both`` form's duplicate share is
    M15's disclosure, never a kill), only over the rows the bar already
    counted real, and only on the non-bookkeeping declared projection — the
    URLs differ; the record is the same. Needs ≥3 rows and a unanimous tuple."""
    try:
        from src.content_types import BOOKKEEPING_FIELDS
    except Exception:
        BOOKKEEPING_FIELDS = ()
    real = _real_item_bar_rows(rows, page_type, bar_keys=bar_keys)
    if len(real) < 3:
        return ""
    declared = [f for f in (bar_keys or {}).get("declared") or []
                if f not in BOOKKEEPING_FIELDS]
    if not declared:
        return ""
    seen: set = set()
    for row in real:
        if not isinstance(row, dict):
            return ""
        seen.add(tuple(
            str(row.get(f) if row.get(f) is not None else "").strip()
            for f in declared))
    if len(seen) == 1:
        return (
            f"[COMPLETED-BAR] {len(real)} row(s) repeat one identical "
            "declared-value tuple — one record, not "
            f"{len(real)}")
    return ""


def _bar_content_type(page_type: str | None) -> str:
    """The content type a job's ``page_type`` denotes — the bar's domain.

    ``product_list``/``product_navigation`` are page types OF the product
    content type, so the discriminator is the registry's mapping, not the
    page-type string: a product job cannot escape the price bar by its scope.
    Falls back to ``product`` for an unknown page type, as the registry does.
    """
    try:
        from src.content_types import get_content_type

        cfg = get_content_type((page_type or "product").strip().lower())
        if cfg and getattr(cfg, "name", None):
            return cfg.name
    except Exception:
        pass
    return "product"


def _real_item_bar_rows(
    rows, page_type: str | None = None, bar_keys: dict | None = None
) -> list:
    """[wave-55 R6b] The standing COMPLETED bar, as a row list.

    A real product row carries a real title and a non-empty numeric price.
    Currency is deliberately a *flag* (M3), not a bar element: a priced row
    with no currency is disclosed on the job row, and a run of them is not the
    thing that kills an otherwise real extraction. A typed numeric zero is
    data (job 468) and passes. [round-10 GAP-3] Every other content type is
    judged by its own registry notion of a real row — ``output_filter_fields``
    (the core fields minus the ones every row carries) with the wave-49
    ``_field_has_value`` rule — because a serp result, an article and a forum
    thread never carry a price, and a product's price floor failed every
    honest non-product run.

    [wave-73] ``bar_keys`` (``_schema_bar_keys``) generalizes the product
    reading to the job's own schema: ``both`` mode demands the resolved
    title-ish (substantive) + price-ish (numeric) under those keys; ``any``
    mode demands ≥1 real non-bookkeeping declared value (the price-ish key
    must be > 0, everything else substantive); ``canonical`` — or missing,
    malformed, or role-less keys — is the literal reading above, untouched.
    """
    domain = _bar_content_type(page_type)
    keys = bar_keys if isinstance(bar_keys, dict) else {}
    mode = keys.get("mode") or "canonical"
    title_key = keys.get("title")
    price_key = keys.get("price")
    declared = keys.get("declared")

    def _nonproduct_row_is_real(row: dict) -> bool:
        try:
            from src.content_types import (
                _field_has_value,
                has_substantive_field,
                output_filter_fields,
            )

            fields = [f for f in output_filter_fields(domain) if f]
            if fields:
                return any(_field_has_value(row.get(f)) for f in fields)
            return has_substantive_field(row)
        except Exception:
            return True  # registry unavailable: never fail a domain unreadable

    out: list = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        if domain == "product":
            if mode == "both" and title_key and price_key:
                if not _text_has_substance(row.get(title_key)):
                    continue
                if _normalize_price(row.get(price_key)) is None:
                    continue
            elif mode == "any" and declared:
                if not _row_has_any_real_declared_value(
                        row, declared, price_key):
                    continue
            else:
                # canonical — byte-for-byte the wave-55 reading
                if not str(row.get("title") or "").strip():
                    continue
                if _normalize_price(row.get("price")) is None:
                    continue
        elif not _nonproduct_row_is_real(row):
            continue
        out.append(row)
    return out


def _price_wall(rows, bar_keys: dict | None = None) -> bool:
    """[wave-55 R6b] Every row titled and item-positioned, no price anywhere —
    the 1219 honest site wall, not a junk haul.

    A row that gives up a title or a price but not both is NOT a wall: that is
    the junk shape the bar exists to fail (a defaulted category row with a
    price and no name, or a titled row whose price never parsed). [round-10
    GAP-7] 'No price' includes the digit-free string spelling — the same site
    must not fail because its producer wrote 'Book an appointment' instead of
    ``null``. [wave-73] ``bar_keys`` generalizes the title/price keys to the
    job's resolved schema (canonical default keeps the literal reading).
    """
    if not rows:
        return False
    keys = bar_keys if isinstance(bar_keys, dict) else {}
    title_key = keys.get("title") or "title"
    price_key = keys.get("price") or "price"
    for row in rows:
        if not isinstance(row, dict):
            return False
        if not _price_is_absent(row.get(price_key)):
            return False
        if not str(row.get(title_key) or "").strip():
            return False
        if not _rescue_row_shaped(row):
            return False
    return True


def _completed_bar_reason(
    rows, pre_count: int = 0, page_type: str | None = None,
    bar_keys: dict | None = None,
) -> str:
    """[wave-55 R6b] Why the standing bar fails this artifact, "" when it is met.

    COMPLETED requires >=1 real row (`_real_item_bar_rows`); zero good rows is
    an honest FAIL — the wave-18 rule, never credit ``product_count == 0``.
    Two carve-outs, deliberate: a uniform price wall (`_price_wall`, rows on
    disk that are otherwise real with every price null) is the verdict the
    MISSING-CORE stamp already records and census OQ13(b) leaves to the owner,
    and it is a PRODUCT wall — no other content type has a price to wall
    against. [round-10 GAP-3] A non-product run is judged by its own domain
    (``_bar_content_type``) and its failure names the domain's core, never a
    price gate that never ran. ``rows`` is the POST-gate list, so
    ``pre_count`` carries the rows the price gate removed; all-gate-dropped is
    a bar failure, not a wall.

    [wave-73] ``bar_keys`` switches the product verdict to the job's own
    schema: the failure names the declared fields the rows were judged
    against (never a title+price demand a title-less contract never made),
    and a unanimous declared-value tuple across the real rows is the
    uniform-haul kill — one record shipped N times.
    """
    keys = bar_keys if isinstance(bar_keys, dict) else {}
    mode = keys.get("mode") or "canonical"
    title_key = keys.get("title")
    price_key = keys.get("price")
    declared = keys.get("declared")
    domain = _bar_content_type(page_type)
    if rows is None or not rows:
        if pre_count:
            if mode == "any" and declared:
                return (
                    f"[COMPLETED-BAR] all {pre_count} row(s) failed the row "
                    f"gates - no row with a real value for any declared "
                    f"field ({', '.join(declared[:6])})")
            return (
                f"[COMPLETED-BAR] all {pre_count} row(s) failed the price gate "
                "- no row with a real title + numeric price survives")
        return ""  # empty/unreadable: the zero-item ladder arm owns this
    if _real_item_bar_rows(rows, page_type, bar_keys=keys):
        if mode == "any":
            reason = _uniform_haul_reason(rows, page_type, keys)
            if reason:
                return reason
        return ""
    if domain == "product" and _price_wall(rows, bar_keys=keys):
        return ""
    if domain != "product":
        try:
            from src.content_types import get_content_type

            cfg = get_content_type(page_type or "product")
            core = ", ".join(getattr(cfg, "core_fields", []) or []) or domain
        except Exception:
            core = domain
        return (
            f"[COMPLETED-BAR] 0 of {len(rows)} row(s) carry any {domain} core "
            f"field ({core})")
    if mode != "canonical":
        if mode == "any" and declared:
            return (
                f"[COMPLETED-BAR] 0 of {len(rows)} row(s) carry a real value "
                f"for any declared field ({', '.join(declared[:6])})")
        return (
            f"[COMPLETED-BAR] 0 of {len(rows)} row(s) carry a real "
            f"{title_key or 'title'} + numeric {price_key or 'price'}")
    priced = [r for r in rows if isinstance(r, dict)
              and not _price_is_absent(r.get("price"))]
    return (
        f"[COMPLETED-BAR] 0 of {len(rows)} row(s) carry a real title + numeric "
        f"price"
        + (f"; {len(priced)} row(s) carry a price but no title" if priced else ""))


def _read_output_payload(locator: str):
    """The payload ``locator`` names, its record key, and those rows.

    The same selection AND the same refusals as `_output_file_rows` (the C4
    read chain) — a ``--discover-only`` artifact holds URL stubs, not records,
    and no gate may judge a payload that never extracted a field — keeping the
    container so the gates can write the gated rows back under the key they
    came from. ``None`` when nothing readable is there.
    """
    data: Any = None
    try:
        import src.artifacts as artifacts

        data = json.loads(artifacts.read_text(locator))
    except Exception:
        try:
            with open(locator, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
    if isinstance(data, list):
        return data, None, [r for r in data if isinstance(r, dict)]
    if not isinstance(data, dict):
        return None
    try:
        from agents.nodes.route_after_testing import _is_discovery_output

        if _is_discovery_output(data):
            return None
    except Exception:
        pass
    for key in _RESCUE_ROW_KEYS:
        value = data.get(key)
        if isinstance(value, list) and value:
            return data, key, [r for r in value if isinstance(r, dict)]
    for key, value in data.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            return data, key, [r for r in value if isinstance(r, dict)]
    return None


def _write_output_payload(locator: str, container, key, rows: list) -> bool:
    """[wave-55 R6b] Put the gated rows back under the key they came from.

    Same dual lane `_rename_output_keys` documents: a real local file is
    written DIRECTLY (routing it through ``artifacts.*`` would store it in the
    FM under the raw path and leave the local file stale). Best-effort — a
    write accident must not move a finalize verdict.
    """
    import src.artifacts as artifacts

    if key is not None and isinstance(container, dict):
        container[key] = rows
    else:
        # A bare top-level array: `rows` is a filtered copy of it, so splice
        # the gated rows back in place or the write re-ships the original.
        container[:] = rows
    if os.path.isfile(locator):
        try:
            with open(locator, "w", encoding="utf-8") as fh:
                json.dump(container, fh, indent=2, ensure_ascii=False)
            return True
        except OSError:
            return False
    try:
        artifacts.write_json(locator, container)
        return True
    except Exception:
        try:
            with open(locator, "w", encoding="utf-8") as fh:
                json.dump(container, fh, indent=2, ensure_ascii=False)
        except Exception:
            return False
        return True


def _apply_finalize_row_gates(job, locator: str) -> tuple[list | None, list[str], int]:
    """[wave-55 R6b] M3 + M13 + M15 over the artifact ``locator`` names.

    Reads with the C4 chain, gates the rows, writes the payload back when the
    gates changed it, and returns ``(post_gate_rows, note_rows, pre_gate_count)``
    — the caller both judges the bar on these rows and lets `_output_file_
    product_count` re-read the same bytes, so `product_count` and the shipped
    artifact can never disagree (the wave-55 C4 invariant). An unreadable
    payload is a no-op: the zero-item arms own that case, and a read failure
    must never zero a productive job.
    """
    if not locator:
        return None, [], 0
    payload = _read_output_payload(locator)
    if payload is None:
        return None, [], 0
    container, key, rows = payload
    pre_count = len(rows)
    if not rows:
        return [], [], 0
    kept, notes, changed = _gate_output_rows(
        rows, keep_price_symbols=_user_wants_price_symbols(job)
    )
    # [wave-73] M15 discloses on the title-ish key the schema actually ships.
    try:
        _m15_title_key = _schema_bar_keys(_job_declared_fields(job)).get(
            "title") or "title"
    except Exception:
        _m15_title_key = "title"
    collapse = _variant_collapse_note(kept, title_key=_m15_title_key)
    if collapse:
        notes.append(collapse)
    if changed:
        _write_output_payload(locator, container, key, kept)
        logger.warning(
            "Job %s: finalize gates rewrote %s — %d/%d row(s) kept",
            job.id, locator, len(kept), pre_count)
    return kept, notes, pre_count


def finalize_from_artifacts(job_id: int, fallback_message: str) -> str:
    """[wave-37 W37-3a] Resolve the final status from on-disk evidence.

    Prod 593 died AFTER execution wrote real items but BEFORE the COMPLETED
    write; the generic failure finalize then lied about the run. Evidence
    order: (1) real records in the job's output artifact (universal; count
    = actual records, never the stale counter, steps closed like the
    success path); (2) real JobListing rows (jobs-domain dashboard table);
    (3) otherwise the honest failure path with the original cause. Only a
    RUNNING row is ever touched — parked/resumable (browser_unavailable,
    captcha/akamai) and already-terminal rows keep their status.
    """
    job = ScrapeJob.objects.filter(pk=job_id).first()
    if job is None:
        return ""
    if job.status != ScrapeJob.STATUS_RUNNING:
        return job.status
    items = _output_artifact_item_count(job)
    if items <= 0:
        items = JobListing.objects.filter(scrape_job=job).count()
    if items > 0:
        # [wave-55 C4-e] DB truth before the stamp: no execution Step start in
        # ANY attempt = no production window, so the artifact is test-phase or
        # a prior attempt's (`_run_graph_job` stamps RUNNING without clearing
        # `output_file`, so a re-driven job carries the old file). Same honest
        # terminal the main stamp takes.
        if _execution_started_epoch(job) is None:
            logger.warning(
                "Job %d: finalize_from_artifacts — %d record(s) on disk but no "
                "execution step ever started; finalized FAILED (artifact is "
                "test-phase or a prior attempt's)",
                job_id, items,
            )
            # [wave-58 3a] reconcile_count=False: this arm's whole verdict is
            # that the artifact is NOT this run's evidence — re-reading it to
            # re-credit the count would un-do the refusal.
            _finalize_job_failed(
                job_id, fallback_message, reconcile_count=False)
            return ScrapeJob.STATUS_FAILED
        # [wave-55 C4] This IS a second COMPLETED stamp (soft-time-limit
        # kills, called mid-graph and mid-resume) — `_finalize_job` never runs
        # for it, so the same artifact recorded 5 here and 4 on the main path
        # (raw `len(first list value)` vs the ground-truth row counter). Apply
        # the same file-derived correction the single stamp applies.
        # [wave-55 R6b] And the same data gates, BEFORE that count: a gate
        # that only ran on `_finalize_job` would let the kill path ship exactly
        # the rows the main path just cleaned. The bar below owns the verdict.
        try:
            _gated, _gate_notes, _pre = _apply_finalize_row_gates(
                job, job.output_file)
            # [wave-73] The bar judges this job's own schema (the kill path
            # has no final_state — the declared fields come from the job row).
            _bar_keys = _schema_bar_keys(_job_declared_fields(job))
        except Exception as _gate_exc:
            logger.warning("Job %d: finalize row gates failed: %s",
                           job_id, _gate_exc)
            _gated, _gate_notes, _pre, _bar_keys = None, [], 0, None
        if _bar := _completed_bar_reason(
                _gated, _pre, page_type=job.page_type, bar_keys=_bar_keys):
            logger.warning("Job %d: finalize_from_artifacts — %s", job_id, _bar)
            # [wave-58 3a] reconcile_count=False: the bar zeroed the credit on
            # purpose (pc counts GOOD rows; the artifact's raw rows are junk).
            _finalize_job_failed(
                job_id, f"{fallback_message} {_bar}".strip(),
                reconcile_count=False)
            return ScrapeJob.STATUS_FAILED
        if _gate_notes:
            # [round-10 GAP-4] `notes` is a column nothing renders — the job
            # row's read surface is error_message, which job_detail.html prints
            # as the Data caveat panel on a COMPLETED row. Both columns get the
            # same text.
            job.notes = ((job.notes or "") + "\n" + "\n".join(_gate_notes)).strip()
            job.error_message = (
                (job.error_message or "") + "\n" + "\n".join(_gate_notes)).strip()
            logger.warning("Job %d: %s", job_id, " | ".join(_gate_notes))
        try:
            _file_rows = _output_file_product_count(job.output_file)
        except Exception:
            _file_rows = 0
        if _file_rows:
            items = _file_rows
        job.status = ScrapeJob.STATUS_COMPLETED
        job.product_count = items
        job.completed_at = timezone.now()
        # [wave-55 GAP-1] This stamp never runs the router's coverage gate, so
        # a null core column reaches COMPLETED here with no record of why —
        # say it on the row (the audit's 1219 shape, mid-flight-kill variant).
        # [wave-55 GAP-1c] Schema-scoped exactly like `_finalize_job`'s stamp —
        # a job that never asked for price is not missing price, and the two
        # COMPLETED stamps must not disagree about that. Same two-source resolve
        # (persisted mapping blob → target_fields / Site.output_schema); this
        # path has no graph state, so the DB schema is the only second source.
        try:
            from scraper.models import Site as _StampSite
            from src.content_types import schema_field_names
            from src.field_mapping import resolved_fields_from_mapping

            _stamp_site = _StampSite.objects.filter(
                url=(job.url or "").rstrip("/")
            ).first()
            _stamp_os = (_stamp_site.output_schema or {}) if _stamp_site else {}
            _stamp_blob = (
                job.field_mapping
                if isinstance(getattr(job, "field_mapping", None), dict)
                else None
            )
            _stamp_schema = (
                resolved_fields_from_mapping(_stamp_blob)
                or schema_field_names(job.target_fields or [], _stamp_os)
            )
        except Exception as _schema_exc:
            logger.warning(
                "Job %d: missing-core schema resolve failed: %s",
                job_id, _schema_exc,
            )
            _stamp_schema = []
        try:
            _mc = _missing_core_stamp(job, _stamp_schema or None)
        except Exception as _mc_exc:
            logger.warning("Job %d: missing-core stamp failed: %s", job_id, _mc_exc)
            _mc = ""
        if _mc:
            job.error_message = f"{job.error_message or ''}\n{_mc}".strip()
            logger.warning("Job %d: %s", job_id, _mc)
        job.save(update_fields=[
            "status", "product_count", "completed_at", "error_message", "notes",
        ])
        logger.warning(
            "Job %d: finalize_from_artifacts — %d record(s) on disk after a "
            "mid-flight kill; finalized COMPLETED from evidence (was RUNNING)",
            job_id, items,
        )
        _close_open_steps(job)
        _publish_job_status(job_id, ScrapeJob.STATUS_COMPLETED)
        return job.status
    _finalize_job_failed(job_id, fallback_message)
    return ScrapeJob.STATUS_FAILED


# [wave-14 job-133] Process-death honesty. When a prefork CHILD is SIGKILLed
# (container OOM / hard time_limit), no Python ever runs again in that child —
# the task body's own except-block cannot fire, and with acks_late=False there
# is no redelivery, so the job row stays RUNNING until the 30-min watchdog
# *guesses* from silence. The ``task_failure`` signal fires in the worker
# PARENT, which is exactly the survivor that receives WorkerLostError /
# TimeLimitExceeded. (``worker_lost`` is not a Celery 5.x signal, and
# ``Task.on_failure`` runs in the dying child — both dead ends.)
try:
    from billiard.exceptions import TimeLimitExceeded as _BilliardTimeLimitExceeded
    from billiard.exceptions import WorkerLostError as _BilliardWorkerLostError

    _PROCESS_DEATH_EXCUSES: tuple[type[BaseException], ...] = (
        _BilliardWorkerLostError,
        _BilliardTimeLimitExceeded,
    )
except Exception:  # pragma: no cover — billiard is a hard celery dependency
    _PROCESS_DEATH_EXCUSES = ()

_TASK_FAILURE_SENDERS = {
    "scraper.tasks.run_scrape_task",
    "scraper.tasks.resume_scrape_task",
}

# [wave-96 B1] Auto-rescue scope: ONLY the main scrape task's deaths. C1 —
# resume_scrape_task deaths stay finalize-FAILED: approval-continuation
# re-entry is owned by the dedicated stuck-approved watchdog, its rows carry
# approval-specific state a plain re-dispatch would bypass, and rescraping a
# mid-approval row risks a silent rebuild where an interrupt resume was owed.
_WORKER_LOST_RESCUE_SENDER = "scraper.tasks.run_scrape_task"
# [wave-96 C6] Machine-grepable tokens — message-only (no failure_class DB
# column); they compose with site_history._OUTAGE_TOKENS ("workerlost" hits
# the lowercased "WorkerLostError" in the detail). They are written ONLY
# when the rescue is enabled and the death matched the shape (rescued OR
# poison-cap-refused); WORKER_LOST_RESCUE=0 writes today's message without
# any token.
_WORKER_LOST_RESCUE_TOKEN = "[WORKER-LOST-OOM]"
_WORKER_LOST_FAILURE_CLASS_TOKEN = "failure_class=worker_oom"
# C2 floor = JOB_EXEC_LOCK_TTL_S (300, defined below) + 60: strictly above
# the exec-lock TTL so the dead child's SETNX key has expired before the
# re-entry attempts acquire (run_scrape_task refuses while held).
_WORKER_LOST_RESCUE_FLOOR_S = 360


def _worker_lost_rescue_enabled() -> bool:
    """[wave-96 C6] Kill switch: ``WORKER_LOST_RESCUE=0`` restores the
    wave-14 behavior byte-for-byte (no rescue, no tokens anywhere). Read at
    call time so operators can flip it without a redeploy."""
    return os.environ.get("WORKER_LOST_RESCUE", "1") != "0"


def _worker_lost_rescue_max() -> int:
    """[wave-96 B1] Poison-job cap: rescue at most N times per job (default
    1). Shares ``redispatch_count`` with the provider resumer's
    PROVIDER_REDRIVE_MAX — verified conservative-correct: any automatic
    re-drive already consumed counts against this budget, and a job that
    OOMs every run can loop at most once."""
    try:
        return int(os.environ.get("WORKER_LOST_RESCUE_MAX", "1"))
    except (TypeError, ValueError):
        return 1


def _worker_lost_rescue_countdown(job_id: int) -> int:
    """[wave-96 C2] ``360 + (job_id % 10) * 30`` → 360-630s. The modulo
    jitter is deterministic per job (testable, no randomness source) and
    desynchronizes a same-tick N-way OOM re-peak: three victims rescued in
    the same tick would otherwise all re-enter at t+360 and re-form the
    exact 3-way peak that killed them."""
    return _WORKER_LOST_RESCUE_FLOOR_S + (int(job_id) % 10) * 30


def _rescue_or_refuse_worker_lost(job, detail: str) -> None:
    """[wave-96 B1] Auto-rescue (or honestly refuse) one WorkerLost death of
    the main scrape task.

    Mirrors the provider-park resumer's claim pattern: one rowcount UPDATE
    flips RUNNING→PENDING (redispatch_count+1, completed_at=None per the
    W93.1-5 latch discipline, error_message stamped with the
    [WORKER-LOST-OOM] / failure_class=worker_oom tokens — no DB column, the
    tokens ARE the message) and only the winning caller re-publishes through
    the keystone ``dispatch_scrape_job`` with the C2 countdown.

    Exec lock: the dead child's owner token (``pid:uuid``, minted inside
    run_scrape_task, never persisted) is unknowable in the worker parent, so
    ``JobExecutionLock.release(job_id, owner=...)`` cannot be called
    correctly here — the rescue leans on the C2 countdown floor instead
    (360s > the 300s TTL): the key has self-expired before re-entry tries
    acquire, so the refuse path cannot bounce the rescued row.
    """
    if (job.redispatch_count or 0) >= _worker_lost_rescue_max():
        # Poison cap exhausted — the operator-facing honest terminal. The
        # tokens are DELIBERATE here (unlike the kill-switch path): this is
        # the "this job OOMed before" signal.
        message = (
            f"{_WORKER_LOST_RESCUE_TOKEN} "
            f"{_WORKER_LOST_FAILURE_CLASS_TOKEN} Worker child process died "
            f"mid-job ({detail}). Automatic rescue refused — rescue budget "
            f"exhausted (redispatch_count={job.redispatch_count} of "
            f"{_worker_lost_rescue_max()}): this job OOMed before; free "
            f"worker memory or raise WORKER_LOST_RESCUE_MAX, then re-drive "
            f"manually."
        )
        logger.error(
            "Job %s: %s rescue budget exhausted — finalize FAILED",
            job.id,
            _WORKER_LOST_RESCUE_TOKEN,
        )
        _finalize_job_failed(job.id, message, close_steps=True)
        return
    rescued_msg = (
        f"{_WORKER_LOST_RESCUE_TOKEN} "
        f"{_WORKER_LOST_FAILURE_CLASS_TOKEN} Worker child process died "
        f"mid-job ({detail}); auto-rescued once."
    )
    claimed = ScrapeJob.objects.filter(
        pk=job.id, status=ScrapeJob.STATUS_RUNNING
    ).update(
        status=ScrapeJob.STATUS_PENDING,
        redispatch_count=F("redispatch_count") + 1,
        # [wave-93.1 W93.1-5] a non-terminal re-stamp promotes a fresh
        # episode — the stale terminal stamp must not latch the row.
        completed_at=None,
        error_message=rescued_msg,
    )
    if not claimed:
        # Cancel stamps CANCELLED / the watchdog stamps FAILED BEFORE revoke
        # — whoever flipped the row in the death→rescue window owns it now;
        # rescue only rows still RUNNING at claim time.
        logger.warning(
            "Job %s: %s rescue claim lost — row left to its new owner",
            job.id,
            _WORKER_LOST_RESCUE_TOKEN,
        )
        return
    countdown = _worker_lost_rescue_countdown(job.id)
    logger.warning(
        "Job %s: %s %s — worker child died mid-job (%s); auto-rescue "
        "re-dispatch in %ds (past the exec-lock TTL + jitter)",
        job.id,
        _WORKER_LOST_RESCUE_TOKEN,
        _WORKER_LOST_FAILURE_CLASS_TOKEN,
        detail,
        countdown,
    )
    try:
        dispatch_scrape_job(job.id, rescrape=_reuse_eligible(job), countdown=countdown)
    except Exception as exc:
        # dispatch_scrape_job already reverted its task-id stamp: the row is
        # PENDING + "" — the recoverable "never dispatched" signature the
        # wave-15 sweep keys on. Say so loudly; no further mutation here.
        logger.error(
            "Job %s: %s rescue publish failed (%s) — row left PENDING with "
            "the recoverable never-dispatched signature",
            job.id,
            _WORKER_LOST_RESCUE_TOKEN,
            exc,
        )


@task_failure.connect
def _on_task_process_death(
    sender=None, task_id=None, args=None, exception=None, **_extra: Any
) -> None:
    """Mark the job FAILED the moment the worker parent reports child death."""
    if not _PROCESS_DEATH_EXCUSES or not isinstance(
        exception, _PROCESS_DEATH_EXCUSES
    ):
        return  # everything else is finalized by the task body itself
    if getattr(sender, "name", None) not in _TASK_FAILURE_SENDERS:
        return
    try:
        job = None
        if args:
            try:
                job = ScrapeJob.objects.filter(pk=int(args[0])).first()
            except (TypeError, ValueError):
                job = None
        if job is None and task_id:
            job = ScrapeJob.objects.filter(celery_task_id=task_id).first()
        if job is None or job.status != ScrapeJob.STATUS_RUNNING:
            # Not ours, already finalized, or waiting on a human (WAITING_
            # APPROVAL jobs are continued by a NEW resume task after approval,
            # so a dead child there strands nothing — don't clobber that row).
            # Idempotent if the watchdog marked it first.
            return
        exitcode = getattr(exception, "exitcode", None)
        detail = f"{type(exception).__name__}: {exception}"
        if exitcode is not None:
            detail += f" (exitcode={exitcode})"
        if (
            _worker_lost_rescue_enabled()
            and isinstance(exception, _BilliardWorkerLostError)
            and getattr(sender, "name", None) == _WORKER_LOST_RESCUE_SENDER
        ):
            # [wave-96 B1] Shape gate (C1) passed: a WorkerLost death of the
            # MAIN scrape task with the kill switch off. The RUNNING-only
            # guard above is what makes this race-safe with cancel/watchdog
            # (both stamp terminal BEFORE revoke) — kept strictly as-is.
            _rescue_or_refuse_worker_lost(job, detail)
            return
        message = (
            f"Worker child process died mid-job ({detail}). This class means "
            f"the celery worker's child was SIGKILLed — almost always container "
            f"memory pressure (OOM) or the {_RUN_TASK_TIME_LIMIT}s hard time "
            f"limit. No Python ran after the kill, so no phase could finalize. "
            f"Failed by the task-failure handler; acks_late=False means no "
            f"redelivery — re-drive manually."
        )
        logger.error("Job %s: process-death finalize — %s", job.id, detail)
        _finalize_job_failed(job.id, message, close_steps=True)
    except Exception:
        logger.exception("task_failure handler could not finalize job")


# ═══════════════════════════════════════════════════════════════════════════
# [wave-56b F8] One job, one LIVE execution
# ═══════════════════════════════════════════════════════════════════════════
# Jobs 582 + 584 (2026-10-10): a redelivered / re-published copy of a running
# scrape task passed the DB-row claim (the same-id reclaim arm matches ANY
# redelivery of the same task id — alive original or not) and ran a SECOND
# graph instance against the same workspace: two writers, one
# scraper_draft.py, slot lost. A row's status column cannot say "an execution
# is alive right now"; a renewing lock can.
JOB_EXEC_LOCK_TTL_S = 300
JOB_EXEC_LOCK_RENEW_S = 90


class JobExecutionLock:
    """SETNX-with-TTL lock keyed by job id. Default backend is REDIS — the
    celery broker — because settings.py defines no CACHES and Django's
    default LocMemCache is per-process memory in prefork children: a lock
    stored there is invisible to the second pool child, which is exactly the
    dual-run shape this class exists to prevent (jobs 582/583/584 were two
    pids on ONE worker). ``add`` is atomic SET NX EX: exactly one live
    execution holds the key. A crashed owner's key expires after the TTL so
    honest reclaim and the watchdog's liveness ladder keep working; the
    heartbeat renew keeps a live run's key fresh. Every backend failure
    refuses — without exclusivity proof, no execution. Tests inject any
    duck-typed store with add/get/delete."""

    def __init__(self, cache=None, ttl_s: int = JOB_EXEC_LOCK_TTL_S):
        self._cache = cache
        self._ttl = int(ttl_s)

    @property
    def cache(self):
        if self._cache is None:
            self._cache = _RedisSetnxStore.from_broker_url()
        return self._cache

    @staticmethod
    def _key(job_id) -> str:
        return f"scraper:job-exec-lock:{job_id}"

    def acquire(self, job_id, owner: str) -> bool:
        try:
            return bool(self.cache.add(self._key(job_id), owner, self._ttl))
        except Exception:
            return False

    def renew(self, job_id, owner: str) -> bool:
        try:
            current = self.cache.get(self._key(job_id))
        except Exception:
            # [wave-67 L1] A backend blip must not read as "superseded":
            # re-raise so the heartbeat warns and retries next beat. A frozen
            # broker cannot expire the key behind our back — expiry math
            # resumes when it recovers, so the key is still ours or provably
            # vacant (reclaimed then).
            raise
        if current == owner:
            # Owner-only delete+add: the ms-scale window beats a non-atomic
            # stomp, and a lost renew is logged loudly by the caller.
            self.cache.delete(self._key(job_id))
            return self.acquire(job_id, owner)
        if current is None:
            # [wave-67 L1] Vacant (TTL lapse, eviction, broker restart):
            # reclaim if still alone. Prod 1371 died of the opposite — a
            # vanished key left the live run unprotected and re-enterable.
            # NX semantics mean a rival that raced in first wins the key and
            # this returns False → definitive supersession for the caller.
            return self.acquire(job_id, owner)
        return False

    def release(self, job_id, owner: str) -> None:
        try:
            if self.cache.get(self._key(job_id)) == owner:
                self.cache.delete(self._key(job_id))
        except Exception:
            return

    def is_held(self, job_id) -> bool:
        try:
            return self.cache.get(self._key(job_id)) is not None
        except Exception:
            return False


# [wave-68-bonus] _RedisSetnxStore moved verbatim to ``scraper.redis_store``
# (neutral home importable by micro_lane + browser_http without a tasks
# import cycle); re-exported here under the same name — every existing
# binding keeps working (resume lock :1201, T1 receipts, Q1 watchdog).
# Celery-level deadline for a scrape job. The dominant job-level failure is
# LLM-phase hangs (code_generation / product_analysis): the per-phase
# _AGENT_INVOKE_TIMEOUT abandons its daemon thread on timeout, but the thread
# KEEPS RUNNING, so only a process-level kill reclaims it (and the worker slot).
# soft_time_limit → SoftTimeLimitExceeded (task can catch + finalize the job);
# time_limit → Celery SIGKILLs the worker (reclaims the abandoned thread + any
# leaked resources). [wave-22 A1] The values are REAL settings now
# (settings.py:CELERY_TASK_*_TIME_LIMIT, env-overridable) — previously the
# getattr fallbacks here were the only values ever in force because settings
# never defined the attributes (prod 365/370/371/372 died at the silent 3h
# default). Defaults (3.6h / 3.7h) clear EXECUTION_MAX_TIMEOUT (9600s) plus
# the worst observed pre-exec window plus finalize grace [job-68 theiconic
# died at exactly 2h mid-code-tester under the old 2h default; job-315
# citybeach needs ~110 min total].
from django.conf import settings as _settings  # noqa: E402

from scraper.redis_store import _RedisSetnxStore  # noqa: E402

_RUN_TASK_SOFT_TIME_LIMIT = int(_settings.CELERY_TASK_SOFT_TIME_LIMIT)
_RUN_TASK_TIME_LIMIT = int(_settings.CELERY_TASK_TIME_LIMIT)


# ═══════════════════════════════════════════════════════════════════════════
# Dispatch keystone — the ONLY sanctioned way to publish run_scrape_task
# ═══════════════════════════════════════════════════════════════════════════

# [wave-15 1.2] How long a PENDING row with no task id may sit before the
# redispatch sweep (and the /health stranded gauge, which imports this)
# considers it abandoned. Floor chosen ABOVE the worst legitimate queue wait:
# [wave-74 T3] the same-site serializer legitimately holds a CLAIMED
# (RUNNING, celery-stamped — invisible to this sweep) row while a same-slug
# sibling runs, for up to SAME_SITE_HOLD_MAX_RETRIES (default 180) x the 60s
# retry countdown ≈ 3h, so a naive 15-min floor would "recover" healthy
# queued work into a double dispatch.
PENDING_CLAIM_MINUTES = 15
# [wave-15 1.2] Redispatch attempts before a poison row is failed honestly
# instead of looping forever (precedent: Approval.resume_attempts).
PENDING_REDISPATCH_CAP = 2
# [wave-15 R1] How long a claimed-but-never-started row may sit before the
# stuck-job watchdog fails it on first sighting (see cleanup_stuck_jobs).
PRE_GRAPH_FAIL_GRACE_SECONDS = 300
# [wave-67 Q5] Pre-graph auto re-drives before the honest fast-fail wins
# (2-strikes: a dispatch path that never reaches the graph is systemic).
PRE_GRAPH_REDRIVE_CAP = 2


def _same_site_hold_budget() -> int:
    """[wave-74 C2] Per-call hold budget for the same-site serializer, with
    the same parse guard ``_rearm_budget`` applies to its env knob: a
    malformed ``SAME_SITE_HOLD_MAX_RETRIES`` falls back to the documented
    180 default instead of crashing the hold. The hold is the COMMON
    dispatch path under slug scope (siblings run 20-100 min), so a typo'd
    env value would have converted every same-site dispatch of the day into
    a ValueError crash loop."""
    raw = os.getenv("SAME_SITE_HOLD_MAX_RETRIES", "180")
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "SAME_SITE_HOLD_MAX_RETRIES=%r is not an integer — using the "
            "180-retry default",
            raw,
        )
        return 180


def dispatch_scrape_job(job_id: int, countdown: int = 0, **kwargs) -> str:
    """Publish ``run_scrape_task`` with a client-generated task id, stamped on
    the job row BEFORE the publish.

    Every dispatch site (views.py ×4, api/writers.py, the scrape command, the
    redispatch sweep) MUST go through this helper. Two properties it buys:

    * ``celery_task_id=""`` strictly means "never dispatched". The old
      publish-then-stamp order left "" also covering "queued, waiting for a
      slot" — and permanently so if the web process died between publish and
      save. The redispatch sweep (1.2) and /health stranded gauge (1.3)
      discriminate on "", so they are only sound with this order.
    * The task id the worker sees equals the id on the row, which is what
      lets the entry claim's same-id arm (1.1) tell "a crashed worker
      re-entering its own task" apart from "a second, different dispatch".

    If the broker publish raises, the stamp is reverted so the row keeps the
    recoverable "" signature, then the exception propagates to the caller.

    Maintenance lock: when the admin lock is ON, nothing is stamped and
    nothing is published — the row keeps the pristine "never dispatched"
    signature and simply waits. ``resume_maintenance_held_jobs`` drains
    those rows when the lock is lifted. Returning "" is safe for every
    caller: the return value has always been advisory.

    [wave-96 B1/BL2] ``countdown`` is a PUBLISH OPTION, not a task kwarg: it
    is bound as an explicit parameter here (so it never reaches ``kwargs``),
    and forwarded into both ``apply_async`` branches as a celery publish
    option when > 0. A naive ``countdown=`` kwarg would land inside
    ``run_scrape_task``'s signature and TypeError at execution — stranding
    the row PENDING with a stamped id, invisible to the wave-15 sweep.
    Default 0 publishes exactly as before: every existing call site is
    unchanged.
    """
    from .models import MaintenanceLock

    if MaintenanceLock.is_enabled():
        logger.warning(
            "Job %d: maintenance lock is ON — staying PENDING (never dispatched)",
            job_id,
        )
        return ""
    _countdown = int(countdown or 0)
    _publish_opts: dict = {"countdown": _countdown} if _countdown > 0 else {}
    task_id = str(uuid4())
    # [wave-67 Q3] Micro-lane route decided at this mandated choke point:
    # url_list with a known, tiny seed list AND a fresh micro-worker
    # heartbeat → "micro"; every miss (mode, unknown count, oversize, dead
    # heartbeat) → "" = main queue, today's behavior. Static task_routes
    # cannot see the payload, so the mapping lives here where the job row is
    # at hand and the consumer guard is testable.
    _route = ""
    try:
        _job_row = (
            ScrapeJob.objects.filter(pk=job_id)
            .only("id", "url", "input_mode")
            .first()
        )
        _route = route_queue_for_job(
            (_job_row.input_mode if _job_row else None),
            _url_list_seed_count(_job_row),
        )
    except Exception as _route_exc:  # routing must never block a dispatch
        logger.warning("Job %d: micro-lane route skipped: %s", job_id, _route_exc)
        _route = ""
    ScrapeJob.objects.filter(pk=job_id).update(
        celery_task_id=task_id, queue_name=_route
    )
    try:
        if _route:
            run_scrape_task.apply_async(
                args=(job_id,), kwargs=kwargs, task_id=task_id, queue=_route,
                **_publish_opts,
            )
        else:
            run_scrape_task.apply_async(
                args=(job_id,), kwargs=kwargs, task_id=task_id,
                **_publish_opts,
            )
    except Exception:
        ScrapeJob.objects.filter(pk=job_id, celery_task_id=task_id).update(
            celery_task_id="", queue_name=""
        )
        raise
    return task_id


def _url_list_seed_count(job: ScrapeJob | None) -> int | None:
    """[wave-67 Q3] Seed count for the micro-lane predicate, DB-side.

    ``Site.input_urls`` is the row-mirror of the FM's input_urls.json
    (kept in sync by the model's save hook), so no file I/O lands on the
    dispatch path. No usable site/list → None → route main (degrade).
    """
    if job is None or (job.input_mode or "") != "url_list":
        return None
    try:
        from .models import Site

        site = Site.objects.filter(slug=_generate_slug(job.url or "")).first()
        urls = (site.input_urls if site else None) or []
        return len(urls) if urls else None
    except Exception as exc:
        logger.debug("Job %s: seed count unavailable: %s", job.id, exc)
        return None


def _reuse_eligible(job: ScrapeJob) -> bool:
    """[wave-55 H4] The reuse gate re-derived at re-dispatch time.

    The intake/API lanes decide reuse from the same two facts — a complete
    Site and an unchanged config vs the newest prior completed run — but that
    decision lives only in the publish kwargs, and nothing on the row records
    it. A held or abandoned row re-dispatched with a hardcoded False would be
    silently reverted to the full-pipeline build, so both lanes re-derive
    here instead. Fail-open to a full build: a broken reuse gate must cost
    pipeline time, never a job.
    """
    try:
        from agents.nodes.check_tracker import config_unchanged_since_prior

        from .models import Site

        site = Site.objects.filter(slug=_generate_slug(job.url or "")).first()
        if site is None or site.status != "complete":
            return False
        return config_unchanged_since_prior(
            job.url, job.input_mode or "", job.search_criteria or "",
            job.target_fields or [],
        )
    except Exception as exc:
        logger.warning(
            "Job %d: reuse gate errored (%s) → full build", job.id, exc
        )
        return False


def resume_maintenance_held_jobs() -> list[int]:
    """Drain every row the maintenance lock held back: PENDING rows with the
    pristine "never dispatched" signature. Called by the toggle view when an
    admin lifts the lock, so queued work resumes without anyone re-clicking.
    Rows already dispatched/running/terminal are untouched — the signature
    "" is what makes "held" decidable. Returns the job ids drained."""
    held = list(
        ScrapeJob.objects.filter(
            status=ScrapeJob.STATUS_PENDING, celery_task_id=""
        ).order_by("created_at")
    )
    for job in held:
        dispatch_scrape_job(job.id, rescrape=_reuse_eligible(job))
    held_ids = [job.id for job in held]
    if held_ids:
        logger.warning(
            "Maintenance lock lifted: resumed %d held job(s): %s",
            len(held_ids), held_ids,
        )
    return held_ids


@contextlib.contextmanager
def _invocation_scope(job: ScrapeJob):
    """[wave-40 T11] Bracket one task generation in the invocation registry.

    (Named for the registry, NOT ``_task_liveness`` — that name already
    belongs to the wave-30 celery-liveness probe further down this module,
    and a collision would silently shadow this contextmanager.)


    Registered at TASK START so every in-flight generation is counted —
    including soft-limit deaths raised in this task thread — and unregistered
    in the caller's outermost finally, AFTER finalize. The token rides a
    ContextVar, which is what lets ``_maybe_delete_workspace`` clear this
    generation's own entry at delete time without ever clearing an ABANDONED
    walk that shares the same ``(slug, job_id)``.
    """
    slug = _generate_slug(job.url or "")
    token = invocation_registry.register(slug, job.id)
    try:
        yield token
    finally:
        invocation_registry.unregister(slug, job.id, token)


def _exec_heartbeat_loop(job_id, owner: str, lock, stop: threading.Event,
                         lease_ev: threading.Event) -> None:
    """[wave-67 L1] Renew the execution lock until stopped.

    A DEFINITIVE loss (foreign owner / lost reclaim race) sets *lease_ev* —
    the process-global event the tool wrappers check — and exits: a
    superseded run must hard-exit at the next tool boundary, not keep
    writing (prod 1371's zombie overwrote a VERIFIED draft mid-test). Backend
    blips warn and retry: ``renew`` re-raises them, and a frozen broker
    cannot expire the key behind our back.
    """
    while not stop.wait(JOB_EXEC_LOCK_RENEW_S):
        try:
            ok = lock.renew(job_id, owner=owner)
        except Exception:
            logger.warning(
                "Job %d: exec-lock renew backend error — retrying next beat",
                job_id,
            )
            continue
        if ok:
            continue
        lease_ev.set()
        logger.error(
            "Job %d: execution lease LOST (expired/superseded) — zombie "
            "hard-exit armed at the next tool boundary", job_id,
        )
        return


# [wave-67 T1] Worker-child liveness telemetry. The exec-lock renew loop above
# stays at its L1-reviewed 90s cadence; this is a SEPARATE 60s heartbeat whose
# consumer is the queue watchdog (Q1, Stage 3): it reads lease/heartbeat STATE
# (the Redis key below), never SessionLog stamps. TTL 180s = 3 missed beats.
WORKER_ALIVE_INTERVAL_S = 60
WORKER_ALIVE_TTL_S = 180


def _worker_alive_key(job_id: int) -> str:
    return f"scraper:worker-alive:{job_id}"


def _write_worker_alive(job_id: int) -> None:
    """Best-effort Redis liveness write — a dead broker must never kill the
    beat (the exec-lock renew loop owns lease semantics; this is telemetry)."""
    try:
        store = _RedisSetnxStore.from_broker_url()
        store._client_ref.set(
            _worker_alive_key(job_id),
            f"{timezone.now().isoformat()}|pid={os.getpid()}",
            ex=WORKER_ALIVE_TTL_S,
        )
    except Exception as exc:
        logger.debug(
            "Job %d: worker-alive key write failed (telemetry only): %s",
            job_id, exc,
        )


def _worker_alive_recent(job_id: int) -> bool:
    """[wave-67 Q5] True when the T1 beat key is live — i.e. a worker child
    exists RIGHT NOW (the first beat is synchronous at claim, so a child
    between claim and graph start is visible here even though celery's
    inspect may not see it). Redis-dead → False (no evidence ≠ live)."""
    try:
        store = _RedisSetnxStore.from_broker_url()
        return bool(store._client_ref.exists(_worker_alive_key(job_id)))
    except Exception:
        return False


def _child_rss_kb() -> str:
    """[wave-96 B2] Child RSS (kB) from /proc/self/status ``VmRSS`` — the
    beat runs inside the child, so this is the scrape process's own working
    set, and the [WORKER-ALIVE] lines become a free per-job RSS series (the
    measurement that makes the A1b/A2 memory tuning empirical post-deploy).
    Tolerant by design: /proc absent (non-Linux, hardened container) or an
    unparsable line degrades to "?" and the beat still fires. Log-only — no
    downstream parser exists; keep the ``child alive (pid`` substring."""
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return str(int(line.split()[1]))
    except Exception:
        pass
    return "?"


def _worker_alive_loop(job_id: int, stop: threading.Event) -> None:
    """Emit a ``[WORKER-ALIVE]`` beat every 60s while the job runs: first
    beat synchronous at t=0 (stamps the receipt moment, mirroring
    _start_heartbeat's convention), then one line per interval until stopped."""
    while True:
        logger.info(
            "Job %d: [WORKER-ALIVE] child alive (pid %d, rss %s)",
            job_id,
            os.getpid(),
            _child_rss_kb(),
        )
        _write_worker_alive(job_id)
        if stop.wait(WORKER_ALIVE_INTERVAL_S):
            return


def _log_silent_gap(job: ScrapeJob) -> None:
    """[wave-67 T1] Log the claim→graph silent-gap boundary. Fired right
    AFTER the graph's started_at stamp — before it the gap is still open."""
    if not getattr(job, "claimed_at", None):
        return
    gap_s = (timezone.now() - job.claimed_at).total_seconds()
    logger.info(
        "Job %d: [GRAPH-START] claim→graph silent gap %.1fs",
        job.id, gap_s,
    )


def _browser_preflight_at_claim_enabled() -> bool:
    """[wave-96 B5] Kill switch: ``BROWSER_PREFLIGHT_AT_CLAIM=0`` restores
    the pre-B5 claim path byte-for-byte (no /health GET, no claim-time
    park). Read at call time so operators can flip it without a redeploy."""
    return os.environ.get("BROWSER_PREFLIGHT_AT_CLAIM", "1") != "0"


@shared_task(
    bind=True,
    max_retries=1,
    soft_time_limit=_RUN_TASK_SOFT_TIME_LIMIT,
    time_limit=_RUN_TASK_TIME_LIMIT,
)
def run_scrape_task(self, job_id: int, rescrape: bool = False, force_full: bool = False) -> None:
    """Celery entry-point: execute the full scrape graph for *job_id*.

    ``force_full`` (Full re-run button) implies rescrape semantics AND wipes
    the stale workspace + analysis archive so every phase regenerates.
    """
    job = ScrapeJob.objects.get(pk=job_id)

    # [wave-67 Q4] Admission gate — park-not-kill for walled sites. Sits
    # BEFORE the exec-lock/claim on purpose: a convicted row never occupies
    # a claim slot (the doomed census: 7/160 jobs, avg 191min queue each).
    # Degrades to "proceed as today" on every ambiguity.
    if _admission_gate(job, rescrape=rescrape):
        return  # parked — resume_parked_jobs owns the re-drive

    # Record this task's id so external monitors (e.g. the regression monitor)
    # can revoke+terminate it on a per-phase timeout — otherwise a DB-only
    # "cancel" leaves the celery task running as a zombie, clogging the worker.
    # [wave-15 1.1] Claim-by-rowcount replaces the old read-then-judge dedup
    # guard: two workers racing the same dispatch both READ PENDING and both
    # ran. The atomic UPDATE lets exactly one claimant win; a loser sees
    # claimed=0 and returns. The same-id arm is what makes celery's own
    # redelivery (self.retry republishes with the SAME task id; worker-level
    # redelivery re-executes the same message) reclaim its own row instead of
    # being dropped as a "duplicate". WAITING_APPROVAL rows are excluded:
    # they are continued by resume_scrape_task, which owns their RUNNING
    # write — and the stuck-approved watchdog + auto-approver manage that
    # state deliberately.
    # [wave-14 job-133] The claim sets celery_task_id atomically WITH the
    # status, so a skipped duplicate can no longer steal the stamp from the
    # live task — the watchdog used to inspect a task that runs nowhere,
    # conclude "absent", and revoke the healthy run (false corpse).
    # [wave-56b F8] Liveness gate BEFORE the row claim: the same-id reclaim
    # arm below matches ANY redelivery of this task id — alive original or
    # not (jobs 582/584 ran two graph instances on one workspace that way).
    # A live execution renews its lock; a dead one's key self-expires within
    # JOB_EXEC_LOCK_TTL_S, so honest reclaim still works.
    _exec_token = f"{os.getpid()}:{uuid4().hex[:8]}"
    _exec_lock = JobExecutionLock()
    if not _exec_lock.acquire(job_id, owner=_exec_token):
        logger.warning(
            "Job %d: execution lock held by a live run — skipping duplicate "
            "dispatch (status=%s)", job_id, job.status,
        )
        return
    _task_id = getattr(self.request, "id", "") or ""
    _claim_pred = Q(status=ScrapeJob.STATUS_PENDING)
    # [wave-67 T1] claimed_at rides the ATOMIC claim UPDATE — this is the
    # true task receipt; started_at lags it by the claim→graph gap (8-51min
    # observed), which the queue watchdogs need to see as data.
    # [wave-93.1 W93.1-5] completed_at=None: a re-dispatched row that still
    # carries the PRIOR episode's stamp (the prod-2647 latch: pending +
    # completed_at set renders inprogress forever) enters this episode clean.
    _claim_values = {
        "status": ScrapeJob.STATUS_RUNNING,
        "claimed_at": timezone.now(),
        "completed_at": None,
    }
    if _task_id:  # eager / always_eager test runs have no real task id
        _claim_pred |= Q(status=ScrapeJob.STATUS_RUNNING, celery_task_id=_task_id)
        _claim_values["celery_task_id"] = _task_id
    claimed = (
        ScrapeJob.objects.filter(pk=job_id)
        .filter(_claim_pred)
        .exclude(status=ScrapeJob.STATUS_WAITING_APPROVAL)
        .update(**_claim_values)
    )
    if not claimed:
        _exec_lock.release(job_id, owner=_exec_token)
        logger.warning(
            "Job %d: skipping duplicate dispatch (status=%s)", job_id, job.status
        )
        return
    # The claim UPDATE wrote behind the instance — refresh so the sibling
    # check and _run_graph_job see the claimed row, not a stale PENDING one.
    job.refresh_from_db(fields=["status", "celery_task_id"])

    # ── [wave-96 B5] Claim-time browser-service pre-flight ────────────────
    # Park-not-burn on a hard-dead gateway (the Nov-24 24h-refused wedge
    # queued jobs that fed a dead service for 8.5h). Sits AFTER the winning
    # claim — a parked row must never occupy a claim slot twice — and BEFORE
    # the same-site serializer hold. ONE browser_service_healthy() GET
    # (HEALTH_TIMEOUT_S=6 inside the helper; ~10-50ms healthy, ≤6s worst
    # case against 20-40min jobs: noise).
    #   healthy / degraded+browsable → proceed, byte-identical from here.
    #   refused / timeout / 503 / degraded-not-browsable (a definitive
    #   False) → park the row on STATUS_BROWSER_UNAVAILABLE — the beat
    #   resumer reverses parks when /health recovers, bounded by
    #   PARKED_TIME_BUDGET_S=7200 — and release the exec lock. The release
    #   is LOAD-BEARING [R2-C2]: park_job_for_browser_service does NOT touch
    #   the lock, and a missed release means the resumer's re-dispatch
    #   refuses at acquire and the row strands forever — invisible to the
    #   wave-15 sweep AND cleanup_stuck_jobs.
    if _browser_preflight_at_claim_enabled():
        from agents.tools.browser_http import (  # function-level like cancel_scrape
            browser_service_healthy,
            park_job_for_browser_service,
        )

        try:
            _gw_healthy = browser_service_healthy()
        except Exception as exc:
            # Fail-open. The helper's own contract swallows Exception today
            # (verified-R1: every path returns a bool), so this arm is
            # defense-in-depth against a future contract change — a
            # pre-flight bug must never take down healthy-job starts. Park
            # decisions happen ONLY on a definitive False verdict.
            logger.warning(
                "Job %d: [BROWSER-PREFLIGHT] /health probe errored (%s) — "
                "proceeding (fail-open)",
                job_id,
                exc,
            )
            _gw_healthy = True
        if not _gw_healthy:
            park_job_for_browser_service(
                job_id,
                "[BROWSER-PREFLIGHT] browser_service /health unhealthy at "
                "claim time (refused/timeout/503/degraded-not-browsable) — "
                "parked for the beat resumer",
            )
            # [R2-C2] Same owner token the claim minted above.
            _exec_lock.release(job_id, owner=_exec_token)
            logger.warning(
                "Job %d: [BROWSER-PREFLIGHT] browser_service dead at claim — "
                "parked (browser_unavailable), exec lock released; the beat "
                "resumer re-drives it when /health recovers",
                job_id,
            )
            return

    # Same-site serialization, slug-scoped [wave-74 T3, jobs 1827/1828]:
    # workspace/{slug}/ is shared by every job of the same host (_generate_slug
    # is host-only), so a sibling RUNNING or WAITING_APPROVAL on the same slug
    # must gate this dispatch — concurrent writes race and _finalize_job's
    # rmtree would destroy the sibling's artifacts. The old filter keyed on
    # exact-URL equality, so 1827+1828 (both amazon.in, different URLs,
    # minutes apart) passed it, shared workspace/amazon-in/, and 1828 probed
    # + shipped 1827's row. Split-status handling:
    #   RUNNING → patient hold (per-call retry budget below; the watchdog
    #     reaps a crashed RUNNING sibling, so the hold cannot outlive death).
    #   WAITING_APPROVAL → honest immediate fail (the watchdog NEVER reaps
    #     WAITING_APPROVAL — holding against an approval park would auto-fail
    #     fresh dispatches ~3h later anyway).
    #   PENDING → no hold (livelock: neither row would ever claim first).
    #   Empty slug (unparseable URL) → no hold: the Site model exempts "" from
    #     slug uniqueness, so serialization would couple unrelated jobs.
    _my_slug = _generate_slug(job.url or "")
    _hold_siblings = (
        ScrapeJob.objects.filter(
            status__in=(ScrapeJob.STATUS_RUNNING, ScrapeJob.STATUS_WAITING_APPROVAL),
        ).exclude(pk=job.id).only("id", "url", "status")
        if _my_slug else ScrapeJob.objects.none()
    )   # empty slug (unparseable URL): model exempts "" from uniqueness -> no hold
    _siblings = [
        row for row in _hold_siblings
        if _generate_slug(row.url or "") == _my_slug
    ]
    # [wave-75-early — live e2e 2026-11-22, jobs 727/728] Smallest-id-wins
    # arbitration. Two same-slug tasks consumed in the same instant each find
    # the OTHER's claimed-RUNNING row and both hold — a mutual deadlock that
    # burns the full 3h budget and double-fails the pair (sequential tests
    # can't produce it; the race needs both rows RUNNING before either task
    # reaches this scan). Rule: hold only behind an ELDER RUNNING sibling
    # (id < mine); younger siblings yield to me, so the eldest always
    # proceeds and N-way bursts serialize instead of deadlocking. Also fixes
    # the nondeterministic sibling pick: the elder id is now deterministic.
    _elder_run = min(
        (row.id for row in _siblings if row.status == ScrapeJob.STATUS_RUNNING),
        default=None,
    )
    if _elder_run is not None and _elder_run < job.id:
        _hold_budget = _same_site_hold_budget()
        logger.info(
            "Job %d: same-site serializer holding for slug '%s' (elder sibling "
            "job %d is RUNNING; per-call hold budget %d x 60s)",
            job.id, _my_slug, _elder_run,
            _hold_budget,
        )
        # per-call budget: the decorator default is max_retries=1
        # (tasks.py:1868-1870) — passing it per call is what makes the hold
        # patient instead of a ~60s fail-fast. ~180 x 60s ~= 3h, matching the
        # documented hold budget (tasks.py:1585-1591, de-staled by this task).
        # [wave-56b critique fix] self.retry raises Retry past the finally
        # below — release before raising so the retry can actually run.
        _exec_lock.release(job_id, owner=_exec_token)
        # [wave-74 C2] Once this retry is parked in celery's ETA scheduler the
        # child is invisible to ``inspect.active()`` — but the row is still
        # RUNNING with started_at=None and zero SessionLog rows: EXACTLY the
        # stuck-job watchdog's pre-graph candidate shape, and every
        # cleanup_stuck_jobs tick past the 300s grace would re-drive (then
        # fast-fail) a merely-patient dispatch. The T1 worker-alive beat is
        # the only live signal the Q5 belt can see — write it BEFORE raising,
        # mirroring the first synchronous beat at claim.
        _write_worker_alive(job_id)
        try:
            raise self.retry(
                countdown=60,
                max_retries=_hold_budget,
            )
        except MaxRetriesExceededError:
            # Once the per-call hold budget is spent, self.retry RAISES
            # instead of republishing. That raise escapes past
            # _run_graph_job's try/except and is not a process-death excuse,
            # so nothing else would finalize the row — it used to strand
            # claimed-RUNNING forever, which also blocked
            # _do_schedule_next_site's auto-scheduling. Fail honestly here.
            _finalize_job_failed(
                job_id,
                "Same-site requeue exhausted: another job for the same site "
                f"(slug '{_my_slug}') is still RUNNING after every 60s retry. "
                "Failed honestly by the dispatch guard instead of stranding "
                "the row.",
            )
            return
    _wait_sibling = next(
        (row for row in _siblings if row.status == ScrapeJob.STATUS_WAITING_APPROVAL),
        None,
    )
    if _wait_sibling is not None:
        # WAITING_APPROVAL: never reaped by the watchdog (tasks.py:5544-5545);
        # holding against an approval park burns the queue for days — honest
        # immediate fail with a durable note instead.
        _exec_lock.release(job_id, owner=_exec_token)
        _note = (f"[SAME-SITE-HOLD] another job for site '{_my_slug}' "
                 f"(job {_wait_sibling.id}) is waiting for approval; resubmit after "
                 "approving or failing that job")
        logger.warning("Job %d: %s", job.id, _note)
        _finalize_job_failed(job_id, _note)
        return

    # [wave-56b F8] Heartbeat keeps the execution lock honest: a live run
    # renews every JOB_EXEC_LOCK_RENEW_S; process death stops the renew and
    # the key self-expires (reclaim stays possible). The finally below
    # releases on EVERY exit path — pass, soft-limit finalize, exception.
    # [wave-67 L1] A definitive renewal loss arms the lease-lost event: the
    # tool wrappers then hard-exit this run at its next tool boundary.
    _hb_stop = threading.Event()
    _lease_ev = lease_watch.arm_execution_lease()
    _hb_thread = threading.Thread(
        target=_exec_heartbeat_loop,
        args=(job_id, _exec_token, _exec_lock, _hb_stop, _lease_ev),
        name=f"job-exec-lock-{job_id}", daemon=True,
    )
    _hb_thread.start()
    # [wave-67 T1] 60s worker-child liveness beats (separate from the 90s
    # exec-lock renew — L1-reviewed cadence stays untouched).
    _wa_stop = threading.Event()
    _wa_thread = threading.Thread(
        target=_worker_alive_loop,
        args=(job_id, _wa_stop),
        name=f"job-worker-alive-{job_id}", daemon=True,
    )
    _wa_thread.start()
    try:
        # [wave-40 T11] Registered for the whole generation — `_run_graph_job`
        # ends in _finalize_job, i.e. the workspace disposal runs INSIDE this
        # block, while this generation's token is still current. The
        # post-mortem arms below (soft-limit / exception) never touch the
        # workspace, so they need no entry.
        with _invocation_scope(job):
            # [wave-79] The lane router replaces the direct graph call: lane
            # 1/2 executors run pre-graph (no writer, no tester); everything
            # else — and every RERUN_TRIAGE=off row — takes today's graph
            # path. The Layer-1 LLM call rides the usage-recording scope.
            _route_job_lane(job, rescrape=rescrape, force_full=force_full)
    except SoftTimeLimitExceeded:
        # [wave-37 W37-3a] The soft-limit kill lands mid-graph; finalize from
        # on-disk evidence so a run that already wrote real items is not
        # marked FAILED (prod 593: every step done, count=10, marked failed).
        logger.error("Job %d: SoftTimeLimitExceeded — artifact-evidence finalize", job_id)
        finalize_from_artifacts(job_id, "Soft time limit exceeded mid-graph")
    except Exception as exc:
        logger.exception("Scrape job %d failed: %s", job_id, exc)
        # F4: the original failure is often a dead DB connection (postgres
        # OOM restart). Saving on the same dead connection re-raises and the
        # task dies with the job stranded RUNNING (prod 284/332/333).
        # _finalize_job_failed recycles connections and guards every save so
        # the row always finalizes.
        _finalize_job_failed(job_id, str(exc))
    finally:
        _wa_stop.set()
        _wa_thread.join(timeout=5)
        _hb_stop.set()
        _hb_thread.join(timeout=5)
        lease_watch.disarm_execution_lease(_lease_ev)
        _exec_lock.release(job_id, owner=_exec_token)


# ═══════════════════════════════════════════════════════════════════════════
# Graph execution core
# ═══════════════════════════════════════════════════════════════════════════


PIPELINE_PHASES = [
    "accessibility_check",
    "site_analysis",
    "browser_traverse",
    "product_analysis",
    "scraper_analysis",
    "code_generation",
    "code_review",
    "testing",
    "field_confirmation",
    "execution",
    "cleanup",
    "skill_learning",
    "dagster_converter",
    "store_job_listings",
]


def _seed_pipeline_steps(job: ScrapeJob) -> None:
    # dagster_converter is opt-in ([dagster-opt-in]): no Step row for jobs that
    # didn't ask for it, so the pipeline UI never shows a permanently-pending
    # phase that will never run. _finalize_job's close-lingering-steps loop is
    # step-status based, so a missing row is harmless there too.
    phases = PIPELINE_PHASES
    if not job.dagster_enabled:
        phases = [p for p in PIPELINE_PHASES if p != "dagster_converter"]
    for phase in phases:
        Step.objects.get_or_create(job=job, phase=phase)


def _emit_running_transition(job: ScrapeJob) -> None:
    """Partner event for the RUNNING transition (async_api.yaml JobInprogress).
    Best-effort inside the save transaction — emit's dedupe (inprogress)
    keeps resume paths exactly-once."""
    try:
        from scraper.events import emit as _emit

        _emit(job, "job.inprogress", {"internal_status": job.status}, dedupe_key="inprogress")
    except Exception as exc:
        logger.warning("job %s: inprogress emit: %s", job.id, exc)


def _run_graph_job(job: ScrapeJob, rescrape: bool = False, force_full: bool = False,
                   triage_lane: str | None = None) -> None:
    """Build the graph, stream events, and handle interrupts."""
    _seed_pipeline_steps(job)
    service = LangGraphService()
    graph = service.build_graph()

    # ── Transition to RUNNING ──────────────────────────────────────────
    # [wave-55 H2 job-1222] The stamp used to be unconditional. The watchdog's
    # pre-graph fast-fail failed the row 5.3 ms before this save landed and
    # the save resurrected it over the verdict: 30 min of RUNNING behind a
    # task that had already been SIGKILLed. The conditional UPDATE is the same
    # atomic-claim shape run_scrape_task uses — only a non-terminal row may be
    # stamped, so a verdict that lands inside the claim→graph window stands.
    # Store thread id on the model if the field exists (added in Phase 10).
    thread_id = service.get_thread_id(job.id)
    _started_at = timezone.now()
    stamped = (
        ScrapeJob.objects.filter(pk=job.pk)
        .exclude(status__in=_TERMINAL_JOB_STATUSES)
        .update(
            status=ScrapeJob.STATUS_RUNNING,
            started_at=_started_at,
            graph_thread_id=thread_id,
            redrive_count=0,  # [wave-67 Q5] graph reached — pre-graph counter done
            # [wave-93.1 W93.1-5] a stale prior-episode stamp must not ride
            # into this one (the prod-2647 latch shape).
            completed_at=None,
        )
    )
    if not stamped:
        job.refresh_from_db(fields=["status", "started_at"])
        logger.error(
            "Job %d: not resurrecting failed job (status=%s) — finalized while "
            "the worker was building the graph; abandoning the run",
            job.id,
            job.status,
        )
        return
    job.status = ScrapeJob.STATUS_RUNNING
    job.started_at = _started_at
    job.graph_thread_id = thread_id
    _publish_job_status(job.id, ScrapeJob.STATUS_RUNNING)
    _emit_running_transition(job)
    # [wave-67 T1] the claim→graph silent-gap boundary — logged now that the
    # gap has closed (the claimed_at write happened behind this instance).
    try:
        job.refresh_from_db(fields=["claimed_at"])
        _log_silent_gap(job)
    except Exception:
        pass  # telemetry only — never blocks the graph

    config = service.get_config(job.id)
    # [wave-22 A3] task-scoped job budget: every phase wall clock clamps to
    # what is left of this deadline (graph._effective_timeout). Stamped HERE
    # — per task, not per job — so an approval-resumed job (a NEW task)
    # gets a fresh clock by construction instead of insta-failing on a
    # created_at-based one.
    config["configurable"]["task_deadline"] = (
        time.time() + _RUN_TASK_SOFT_TIME_LIMIT
    )
    initial_state = _build_initial_state(job)
    if rescrape:
        initial_state["rescrape"] = True
    if force_full:
        # Implies rescrape (check_tracker's force_full arm lives inside the
        # rescrape gate) + the archive wipe / no-selective-reuse behavior.
        initial_state["rescrape"] = True
        initial_state["force_full"] = True
    # [wave-79] Thread the triage stamp into graph state (needed by wave 81's
    # lane-3 arming; declared in agents/state.py so langgraph keeps it).
    _tri = triage_lane or job.triage_lane
    if _tri:
        initial_state["triage_lane"] = _tri

    # ── Attach RedisLogHandler for system log streaming ────────────────
    from .log_handler import RedisLogHandler

    syslog_handler = RedisLogHandler()
    syslog_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)-5s [%(name)s] %(message)s", datefmt="%H:%M:%S"
        )
    )
    RedisLogHandler.set_job_id(job.id)
    root_logger = logging.getLogger()
    _saved_root_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(syslog_handler)

    # ── Stream graph events ─────────────────────────────────────────────
    try:
        service.stream_graph(graph, initial_state, config, job)
    except Exception as exc:
        from langgraph.errors import GraphInterrupt

        if isinstance(exc, GraphInterrupt):
            logger.info("Job %d: graph interrupted, waiting for human input", job.id)
            job.status = ScrapeJob.STATUS_WAITING_APPROVAL
            job.save(update_fields=["status"])
            _publish_job_status(job.id, ScrapeJob.STATUS_WAITING_APPROVAL)
            return
        raise
    finally:
        RedisLogHandler.clear_job_id()
        root_logger.setLevel(_saved_root_level)
        root_logger.removeHandler(syslog_handler)
        syslog_handler.close()

    # ── Check if the graph ended at an interrupt (stream_events may
    #    exit without raising). ───────────────────────────────────────────
    if _graph_is_interrupted(graph, config):
        logger.info("Job %d: graph paused at interrupt, waiting for approval", job.id)
        job.status = ScrapeJob.STATUS_WAITING_APPROVAL
        job.save(update_fields=["status"])
        _publish_job_status(job.id, ScrapeJob.STATUS_WAITING_APPROVAL)
        return

    _finalize_job(job)


# ═══════════════════════════════════════════════════════════════════════════
# Resume task (human-in-the-loop)
# ═══════════════════════════════════════════════════════════════════════════


@shared_task(
    bind=True,
    soft_time_limit=_RUN_TASK_SOFT_TIME_LIMIT,
    time_limit=_RUN_TASK_TIME_LIMIT,
)
def resume_scrape_task(self, job_id: int, human_response: Any) -> None:
    """Resume a graph that was interrupted for human approval.

    *human_response* is the value to pass to ``Command(resume=...)``.  It
    typically mirrors the ``Approval.response_data`` that the user approved
    or a dict like ``{"choice": "Yes"}``.

    [wave-56b F8] This task drives the graph INLINE — build_graph(), no
    run_scrape_task hop — so the dispatch path's execution lock did not
    cover it: a redelivered resume of a WAITING_APPROVAL row passed the
    status check and ran a second graph instance on the same checkpoint
    (the 582/583/584 dual-run shape, one approval later). Same lock, same
    fail-closed rule: without exclusivity proof, no execution.
    """
    _exec_token = f"{os.getpid()}:{uuid4().hex[:8]}"
    _exec_lock = JobExecutionLock()
    if not _exec_lock.acquire(job_id, owner=_exec_token):
        logger.warning(
            "Job %d: execution lock held by a live run — skipping duplicate "
            "resume dispatch", job_id,
        )
        return
    # [wave-67 L1] The resume drives the graph INLINE and can outlive the
    # 300s TTL many times over — without a heartbeat its lock self-expires
    # mid-flight and the resume becomes re-enterable (1371's shape, one
    # approval later). Same heartbeat + lease-loss arm as dispatch.
    _lease_ev = lease_watch.arm_execution_lease()
    _hb_stop = threading.Event()
    _hb_thread = threading.Thread(
        target=_exec_heartbeat_loop,
        args=(job_id, _exec_token, _exec_lock, _hb_stop, _lease_ev),
        name=f"job-exec-lock-resume-{job_id}", daemon=True,
    )
    _hb_thread.start()
    # [wave-67 T1] same 60s liveness beats for the resume generation.
    _wa_stop = threading.Event()
    _wa_thread = threading.Thread(
        target=_worker_alive_loop,
        args=(job_id, _wa_stop),
        name=f"job-worker-alive-resume-{job_id}", daemon=True,
    )
    _wa_thread.start()
    job = ScrapeJob.objects.get(pk=job_id)
    try:
        _resume_scrape_locked(job_id, job, human_response)
    finally:
        _wa_stop.set()
        _wa_thread.join(timeout=5)
        _hb_stop.set()
        _hb_thread.join(timeout=5)
        lease_watch.disarm_execution_lease(_lease_ev)
        _exec_lock.release(job_id, owner=_exec_token)


def _resume_scrape_locked(job_id: int, job: ScrapeJob, human_response: Any) -> None:
    """Drive the resumed graph. The caller holds the job execution lock and
    releases it on every exit path."""
    if job.status == ScrapeJob.STATUS_RUNNING:
        logger.warning(
            "Job %d: skipping duplicate resume dispatch (status=%s)", job_id, job.status
        )
        return

    service = LangGraphService()
    graph = service.build_graph()
    config = service.get_config(job.id)
    # [wave-22 A3] FRESH task-scoped deadline on resume — this is a new task
    # with its own soft limit; reusing the original run's clock would resume
    # the job with ~0s of budget.
    config["configurable"]["task_deadline"] = (
        time.time() + _RUN_TASK_SOFT_TIME_LIMIT
    )

    # ── Attach RedisLogHandler for system log streaming ────────────────
    from .log_handler import RedisLogHandler

    syslog_handler = RedisLogHandler()
    syslog_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)-5s [%(name)s] %(message)s", datefmt="%H:%M:%S"
        )
    )
    RedisLogHandler.set_job_id(job.id)
    root_logger = logging.getLogger()
    _saved_root_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(syslog_handler)

    # [wave-40 T11] Registered for the whole resume generation — finalize
    # (below) runs INSIDE this block, before the token is unregistered.
    with _invocation_scope(job):
        try:
            from langgraph.types import Command

            # [wave-55 H2] Same guard as _run_graph_job's stamp: build_graph()
            # ran above, so a verdict that landed in this window must not be
            # overwritten by the resume's RUNNING write.
            resumed = (
                ScrapeJob.objects.filter(pk=job.pk)
                .exclude(status__in=_TERMINAL_JOB_STATUSES)
                .update(
                    status=ScrapeJob.STATUS_RUNNING,
                    claimed_at=timezone.now(),
                    # [wave-93.1 W93.1-5] same latch discipline as the dispatch
                    # claim: a stale prior-episode stamp never survives a
                    # non-terminal re-stamp.
                    completed_at=None,
                )
            )
            if not resumed:
                job.refresh_from_db(fields=["status"])
                logger.error(
                    "Job %d: not resurrecting failed job (status=%s) on resume "
                    "— abandoning the resume",
                    job.id,
                    job.status,
                )
                return
            job.status = ScrapeJob.STATUS_RUNNING
            _publish_job_status(job.id, ScrapeJob.STATUS_RUNNING)
            logger.warning(
                "resume INVOKE job=%s recursion_limit=%s", job.id, config.get("recursion_limit")
            )
            # LangGraph v1: interrupts accumulate in the checkpoint across the
            # pipeline. When the user approves a specific gate, we must resume ONLY
            # that gate's interrupt — not all pending ones (stale interrupts from
            # earlier nodes would get the wrong response). The Approval carries the
            # interrupt_id; we resume as {interrupt_id: response} for a targeted
            # resume. If interrupt_id is missing (old approval), fall back to
            # resuming all pending with the same value (the dict approach).
            snapshot = graph.get_state(config)
            all_interrupt_ids = []
            for task in getattr(snapshot, "tasks", []):
                for intr in (getattr(task, "interrupts", None) or []):
                    # LangGraph's Interrupt exposes `.id` (the resume key).
                    # `interrupt_id` is a deprecated alias removed in V2 — avoid it.
                    iid = getattr(intr, "id", None)
                    if iid:
                        all_interrupt_ids.append(str(iid))

            # Find the interrupt_id of the gate the user actually approved. Pick
            # the most-recently-resolved approval whose interrupt_id is STILL
            # pending — this skips approvals whose interrupt was already consumed
            # by an earlier resume (stale) and handles a rapid double-approve
            # (two approvals before either resume fires): each resume targets the
            # one still left pending.
            target_iid = ""
            try:
                pending_set = set(all_interrupt_ids)
                approved_qs = Approval.objects.filter(
                    job_id=job_id, status=Approval.STATUS_APPROVED
                ).exclude(interrupt_id="").order_by("-resolved_at")
                for a in approved_qs:
                    if a.interrupt_id in pending_set:
                        target_iid = a.interrupt_id
                        break
            except Exception as exc:
                # Was a bare `pass` — silently turned every target-iid lookup
                # failure into a non-targeted resume, making stuck interrupts
                # impossible to diagnose. Log it so the fallback is visible.
                logger.warning(
                    "Job %d: target interrupt_id lookup failed, falling back "
                    "to non-targeted resume: %s",
                    job_id,
                    exc,
                )

            if target_iid and target_iid in all_interrupt_ids:
                # Targeted resume: only the approved interrupt.
                logger.info(
                    "Job %d: targeted resume interrupt_id=%s (%d total pending)",
                    job.id, target_iid, len(all_interrupt_ids),
                )
                resume_value = {target_iid: human_response}
            elif len(all_interrupt_ids) > 1:
                # Fallback: resume all pending with the same value.
                logger.info(
                    "Job %d: no target interrupt_id — resuming all %d pending",
                    job.id, len(all_interrupt_ids),
                )
                resume_value = {iid: human_response for iid in all_interrupt_ids}
            else:
                resume_value = human_response

            graph.invoke(Command(resume=resume_value), config)
        except Exception as exc:
            from langgraph.errors import GraphInterrupt, GraphRecursionError

            if isinstance(exc, GraphInterrupt):
                logger.info("Job %d: interrupted again after resume", job.id)
                LangGraphService._check_and_create_approval(graph, config, job)
                job.status = ScrapeJob.STATUS_WAITING_APPROVAL
                job.save(update_fields=["status"])
                _publish_job_status(job.id, ScrapeJob.STATUS_WAITING_APPROVAL)
                return

            if isinstance(exc, GraphRecursionError):
                logger.warning(
                    "Job %d: GraphRecursionError after resume -> pausing for approval",
                    job.id,
                )
                LangGraphService.create_recursion_approval(job, str(exc))
                _publish_job_status(job.id, ScrapeJob.STATUS_WAITING_APPROVAL)
                return

            if isinstance(exc, SoftTimeLimitExceeded):
                # [wave-37 W37-3a] A resume that dies mid-flight is the same 593
                # shape — finalize from on-disk evidence, not a blind FAILED.
                logger.error(
                    "Job %d: SoftTimeLimitExceeded in resume — artifact-evidence finalize",
                    job_id,
                )
                finalize_from_artifacts(job_id, "Soft time limit exceeded mid-resume")
                return

            logger.exception("Job %d resume failed: %s", job_id, exc)
            job.status = ScrapeJob.STATUS_FAILED
            job.error_message = str(exc)[-4000:]  # tail: keep the exception, not the banner
            job.completed_at = timezone.now()
            job.save(update_fields=["status", "error_message", "completed_at"])
            _publish_job_status(job.id, ScrapeJob.STATUS_FAILED)
            return
        finally:
            RedisLogHandler.clear_job_id()
            root_logger.setLevel(_saved_root_level)
            root_logger.removeHandler(syslog_handler)
            syslog_handler.close()

        # Check for post-resume interrupt (stream_events may not raise).
        if _graph_is_interrupted(graph, config):
            logger.info("Job %d: interrupted again after resume", job.id)
            LangGraphService._check_and_create_approval(graph, config, job)
            job.status = ScrapeJob.STATUS_WAITING_APPROVAL
            job.save(update_fields=["status"])
            _publish_job_status(job.id, ScrapeJob.STATUS_WAITING_APPROVAL)
            return

        _finalize_job(job)


# ═══════════════════════════════════════════════════════════════════════════
# State initialisation
# ═══════════════════════════════════════════════════════════════════════════


def _llm_field_map_adapter(
    unresolved: list[str], page_type: str, registry_block: str = "",
    site_context: str = "",
) -> dict:
    """[wave-36 §1b] One-shot small-LLM mapping leg — SINGLE attempt, by design
    bypassing the ClassifiedRetryChatOpenAI 6-attempt ladder (round-1 F6: the
    ladder's worst case is ≈2 min on the job-start critical path). Returns
    ``{chip: {target, confidence, rationale}}`` or {} on ANY failure — the
    resolver falls through to fuzzy/verbatim."""
    try:
        import json as _json

        from agents.llm import get_field_map_llm
        from agents.nodes.url_judge import _strip_fences

        llm = get_field_map_llm(temperature=0.0, timeout=20)
        system = (
            "You map user-requested data fields to canonical field names for "
            "a web-scraping output contract.\nCanonical fields for this "
            f"content type:\n{registry_block}\n"
            "For EACH user field, return the canonical target it describes. "
            "If it is a genuine domain-specific field with no canonical "
            'equivalent, return the literal string "CUSTOM" (the field will '
            "be kept under its own name). Never invent a field name that is "
            "not listed and not CUSTOM.\n"
            "Respond with ONLY a JSON object (no markdown, no backticks), "
            "exactly this shape:\n"
            '{"<user field>": {"target": "<canonical-or-CUSTOM>", '
            '"confidence": 0.0-1.0, "rationale": "short"}}'
        )
        human = f"USER FIELDS: {unresolved!r}\nCONTENT TYPE: {page_type}\n"
        if site_context:
            human += f"SITE: {site_context}\n"
        resp = llm.invoke([("system", system), ("human", human)])
        text = getattr(resp, "content", "") or ""
        data = _json.loads(_strip_fences(text))
        out: dict = {}
        if isinstance(data, dict):
            for chip, entry in data.items():
                if isinstance(entry, dict) and entry.get("target"):
                    out[str(chip)] = {
                        "target": str(entry.get("target")),
                        "confidence": entry.get("confidence") or 0.5,
                        "rationale": str(entry.get("rationale") or "")[:200],
                    }
        return out
    except Exception as exc:
        logger.info(
            "field-mapping LLM leg unavailable (%s) — fuzzy/verbatim fallback",
            exc,
        )
        return {}


def _persist_field_mapping(job: ScrapeJob, blob: dict) -> None:
    """Stamp the resolved contract on the job row — the finalize prune reads
    the SAME blob the pipeline enforced (plan §1b). Emits the silent-but-
    logged ``[FIELD-MAP]`` audit row (job.notes + SessionLog; surfaced at
    /jobs/<id>/api/) — the 658 signal must never again be invisible."""
    job.field_mapping = blob
    try:
        job.save(update_fields=["field_mapping"])
    except Exception as exc:
        logger.warning("Job %s: field_mapping persist failed: %s", job.id, exc)
    try:
        mapping = blob.get("mapping") or {}
        n_can = sum(
            1 for e in mapping.values()
            if isinstance(e, dict)
            and e.get("target") not in (None, "CUSTOM")
            and e.get("source") != "verbatim"
        )
        n_custom = sum(
            1 for e in mapping.values()
            if isinstance(e, dict) and e.get("target") == "CUSTOM"
        )
        n_verb = sum(
            1 for e in mapping.values()
            if isinstance(e, dict) and e.get("source") == "verbatim"
        )
        per_chip = "; ".join(
            f"{chip}→{e.get('target_key') or e.get('target')}"
            f" ({e.get('source')})"
            for chip, e in mapping.items() if isinstance(e, dict)
        )
        warnings = blob.get("warnings") or []
        _fm = blob.get("field_map_model")
        _fm_txt = (
            " — model={model} ({source})".format(
                model=((_fm or {}).get("model") or "(env small)"),
                source=(_fm or {}).get("source") or "env",
            )
            if _fm
            else ""
        )
        row = (
            f"[FIELD-MAP] {n_can} canonical / {n_custom} custom / "
            f"{n_verb} verbatim — {per_chip}"
            + _fm_txt
            + (f" — WARNINGS: {'; '.join(warnings)}" if warnings else "")
        )
        try:
            job.notes = (job.notes or "") + f"\n{row[:1800]}"
            job.save(update_fields=["notes"])
        except Exception:
            pass
        try:
            from agents.graph import _session_seq_alloc

            from scraper.models import SessionLog

            # [wave-55 H9b] allocated under the job lock — count() collides
            # with the graph's own writers for this job.
            with _session_seq_alloc(job.id) as alloc:
                SessionLog.objects.create(
                    job_id=job.id,
                    role=SessionLog.ROLE_SYSTEM,
                    agent="check_tracker",
                    content=row[:4000],
                    seq=alloc(),
                )
        except Exception:
            pass
    except Exception as exc:
        logger.info("Job %s: field-map audit row skipped: %s", job.id, exc)


def _resolve_field_mapping(
    job: ScrapeJob,
) -> tuple[dict, list[str], dict]:
    """[wave-36 §1b] Resolve intake chips → the record contract. Returns
    ``(blob, resolved_fields, rekeyed_field_notes)``.

    Identity (empty blob, raw chips, raw notes) when: the kill-switch is off,
    the job is partner-API authored (``created_via == "api"`` — the request
    body IS the partner's contract, round-2 M4), there are no chips, or the
    resolution is a no-op (resolved set == raw set, no warnings). NEVER
    raises. Hash reuse (F3) and the per-site cache (F6) make re-drives free;
    ``job_update`` chip edits clear the blob so the hash mismatch re-resolves.
    """
    raw_chips = [str(c).strip() for c in (job.target_fields or [])]
    raw_notes = dict(getattr(job, "field_notes", None) or {})

    def _identity():
        return {}, list(job.target_fields or []), raw_notes

    try:
        from src.field_mapping import (
            content_hash_for,
            mapping_enabled,
            rekey_field_notes,
            rename_map_from_mapping,
            resolve_mapping,
            resolved_fields_from_mapping,
        )
    except Exception as exc:
        logger.warning("field_mapping module unavailable (identity): %s", exc)
        return _identity()

    if (getattr(job, "created_via", "") or "") == "api":
        return _identity()
    if not mapping_enabled() or not raw_chips:
        return _identity()

    try:
        page_type = job.page_type or "product"
        want_hash = content_hash_for(raw_chips, page_type)

        existing = (
            job.field_mapping
            if isinstance(getattr(job, "field_mapping", None), dict)
            else None
        )
        if existing and existing.get("content_hash") == want_hash:
            resolved = resolved_fields_from_mapping(existing)
            if resolved:
                return (
                    existing, resolved,
                    rekey_field_notes(
                        raw_notes, existing.get("mapping") or existing,
                    ),
                )

        # Site cache: same contract resolved for this site before (F6).
        site = None
        cache: dict = {}
        cached_blob = None
        try:
            from scraper.site_match import find_site

            # [wave-76 G1] find_site: a drifted-URL re-run must still hit the
            # per-site cache — the URL-exact lookup missed and re-paid the
            # resolver (LLM leg) for an identical chip contract.
            site = find_site(job.url)
            if site is not None and isinstance(
                getattr(site, "field_mapping_cache", None), dict
            ):
                cache = dict(site.field_mapping_cache)
                cached_blob = cache.get(want_hash)
        except Exception:
            site = None
        if isinstance(cached_blob, dict):
            resolved = resolved_fields_from_mapping(cached_blob)
            if resolved:
                _persist_field_mapping(job, cached_blob)
                return (
                    cached_blob, resolved,
                    rekey_field_notes(
                        raw_notes, cached_blob.get("mapping") or cached_blob,
                    ),
                )

        mapping, warnings = resolve_mapping(
            raw_chips, page_type,
            llm_fn=_llm_field_map_adapter,
            site_context=job.url or "",
        )
        resolved_names: list[str] = []
        for entry in mapping.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("target") == "CUSTOM":
                resolved_names.append(
                    str(entry.get("target_key")
                        or entry.get("target"))
                )
            elif entry.get("target"):
                resolved_names.append(str(entry["target"]))
        if not resolved_names or (
            set(resolved_names) == set(raw_chips) and not warnings
        ):
            return _identity()  # no-op contract → legacy byte-compat

        # [wave-68 D6.4] field-map has no [MODEL] row (utility consumer, not a
        # react agent) — the resolved model rides the audit blob instead, so a
        # post-hoc "which model mapped the fields?" is answerable.
        try:
            from agents.llm import resolve_agent_model

            _fm_model, _fm_source = resolve_agent_model("field-map")
        except Exception:
            _fm_model, _fm_source = "", "env"
        blob = {
            "mapping": mapping,
            "resolved_fields": resolved_names,
            "content_hash": want_hash,
            "warnings": warnings,
            "field_map_model": {"model": _fm_model, "source": _fm_source},
        }
        try:
            if site is not None:
                cache[want_hash] = blob
                site.field_mapping_cache = cache
                site.save(update_fields=["field_mapping_cache"])
        except Exception as exc:
            logger.info("field_mapping site cache write skipped: %s", exc)
        _persist_field_mapping(job, blob)
        logger.info(
            "Job %d: field mapping resolved — %d chip(s), %d warning(s), "
            "%d rename(s)", job.id, len(mapping), len(warnings),
            len(rename_map_from_mapping(mapping)),
        )
        return blob, resolved_names, rekey_field_notes(raw_notes, mapping)
    except Exception as exc:
        logger.warning(
            "Job %s: field mapping resolve failed (identity): %s", job.id, exc,
        )
        return _identity()


def _build_initial_state(job: ScrapeJob) -> dict[str, Any]:
    """Build the initial ``ScrapeState`` from a ``ScrapeJob`` instance.

    Every key in ``ScrapeState`` is provided so the graph starts with a
    fully-defined state.  Keys that are annotated with reducers
    (``messages``, ``agent_logs``) use empty containers that the reducers
    handle correctly.
    """
    site_input_urls: list[str] = []
    output_schema: dict[str, Any] = {}
    site_type = ""
    try:
        from scraper.site_match import find_site

        # [wave-76 G1] find_site: a drifted-URL re-run must still load the
        # Site row's input_urls/output_schema/site_type (the URL-exact
        # lookup missed → empty config → silent under-extraction).
        db_site = find_site(job.url)
        if db_site:
            if db_site.input_urls:
                site_input_urls = list(db_site.input_urls)
            if db_site.output_schema:
                output_schema = db_site.output_schema
            if db_site.site_type:
                site_type = db_site.site_type
    except Exception as exc:
        logger.warning("Could not load Site for %s: %s", job.url, exc)

    page_type = job.page_type or "product"
    search_criteria = job.search_criteria or ""

    content_type_config: dict[str, Any] = {}
    try:
        from src.content_types import get_content_type, resolve_page_type

        # Derive canonical (content_type_name, input_mode) from page_type so
        # navigation/list page types route correctly even if job.input_mode
        # was not set when the job was created (backward compatibility).
        resolved_content_type, resolved_input_mode = resolve_page_type(page_type)
        # Prefer explicit job.input_mode if it matches a valid mode, else use
        # the mode derived from page_type.
        if job.input_mode and job.input_mode in (
            "url_list",
            "list_page",
            "navigation",
            "search_term",
        ):
            input_mode = job.input_mode
        else:
            input_mode = resolved_input_mode

        ct = get_content_type(page_type)
        if ct:
            content_type_config = ct.output_schema
            if not output_schema:
                output_schema = ct.output_schema
            if not site_type:
                site_type = ct.site_type
    except Exception:
        input_mode = job.input_mode or "url_list"

    # url_list fallback: when the Site row has no input_urls persisted (the
    # common case — Site.input_urls is empty for most sites), load them from the
    # production scrapers/{slug}/input_urls.json the user pre-populated. Without
    # this, url_list jobs run with 0 URLs and silently under-extract (the
    # "1 of N coverage gap" was actually "given ~0-1 URLs"). [data integrity]
    if not site_input_urls and input_mode == "url_list":
        try:
            import src.artifacts as artifacts

            _slug = _generate_slug(job.url)
            _iu_key = artifacts.scrapers_key(_slug, "input_urls.json")
            if artifacts.exists(_iu_key):
                _data = artifacts.read_json(_iu_key)
                _urls = [u for u in (_data.get("urls") or []) if isinstance(u, str) and u]
                if _urls:
                    site_input_urls = _urls
                    logger.info(
                        "Loaded %d input_urls from production file for %s "
                        "(Site.input_urls empty)",
                        len(_urls), _slug,
                    )
        except Exception as _exc:
            logger.warning("input_urls file fallback failed for %s: %s", job.url, _exc)

    sample_url = job.product_url or ""
    skip_product = False

    # If the user provided a custom schema (target_fields), make it AUTHORITATIVE:
    # override the content_type_config so every downstream stage (content_type_context,
    # normalize_fields, validate_coverage) uses the user's fields, not the registry
    # defaults. This prevents the pipeline from defaulting to product fields (title,
    # price, availability) when the user asked for something different.
    _target_fields = list(job.target_fields or [])
    if _target_fields and content_type_config:
        content_type_config = dict(content_type_config)
        content_type_config["fields"] = [
            {"name": str(f), "label": str(f), "type": "text", "required": True}
            for f in _target_fields
        ]

    # Nested schema tree (only when the user supplied a nested JSON Schema).
    # Drives recursive output pruning + is surfaced to code_writer so it emits
    # nested extraction. None for manual field-chip / flat-schema / legacy jobs.
    _nested_schema = None
    if job.schema_text:
        try:
            from src.schema_validation import parse_nested_schema
            _nested_schema = parse_nested_schema(job.schema_text)
        except Exception as exc:
            logger.warning("Job %s: nested schema parse failed: %s", job.id, exc)
            _nested_schema = None

    # [wave-36 §1a/§1b] Two-vocabulary seeding: the resolver maps raw chips →
    # canonical names (alias → one-shot LLM → fuzzy → verbatim; identity for
    # partner-API jobs and when disabled). target_fields stays chip-verbatim
    # for skip-economics — NEVER repurposed (check_tracker contract diff).
    try:
        _mapping_blob, _resolved_seed, _mapped_notes = _resolve_field_mapping(
            job
        )
    except Exception as exc:
        logger.warning("Job %s: resolver seam failed (identity): %s",
                       job.id, exc)
        _mapping_blob = {}
        _resolved_seed = list(job.target_fields or [])
        _mapped_notes = dict(getattr(job, "field_notes", None) or {})

    return {
        "job_id": job.id,
        "url": job.url,
        "sample_url": sample_url,
        "product_url": sample_url,
        "currency": job.currency or "",
        "sample_only": not job.full_extraction,
        "rescrape": False,
        "skip_approvals": bool(job.skip_approvals),
        "dagster_enabled": bool(job.dagster_enabled),
        "page_type": page_type,
        "input_mode": input_mode,
        "site_type": site_type,
        "content_type_config": content_type_config,
        "search_criteria": search_criteria,
        "output_schema": output_schema,
        "nested_schema": _nested_schema,
        # Intake-UI knobs (advisory; surfaced to product_analyzer / code_writer).
        "target_fields": list(job.target_fields or []),
        # [wave-36 §1a] Two-vocabulary seeding (computed above the return):
        # resolved identity-or-persisted, target chip-verbatim.
        "resolved_fields": _resolved_seed,
        "field_mapping": _mapping_blob,
        # W27-4: per-field instructions — rendered as "### Field guidance" in
        # the product_analyzer + code_writer prompts. [wave-36 F4] re-keyed
        # through the mapping so they match the RESOLVED record keys.
        "field_notes": _mapped_notes,
        "scope": job.scope or "",
        "scope_value": job.scope_value or "",
        "user_notes": "\n".join(
            ln
            for ln in (job.notes or "").splitlines()
            if "[SCOPE-SHORTFALL]" not in ln
        ),
        "site_slug": _generate_slug(job.url),
        "site_name": "",
        "site_status": "new",
        "skip_site_analysis": False,
        "skip_product_analysis": skip_product,
        "skip_code_generation": False,
        "site_analysis_retries": 0,
        "content_analysis_retries": 0,
        "product_analysis_retries": 0,
        "test_retry_count": 0,
        "reanalyze_count": 0,
        "execution_status": "",
        "output_file": "",
        "item_count": 0,
        "product_count": 0,
        "scraping_method": "",
        "platform": "",
        "fields_extracted": [],
        "input_urls": site_input_urls,
        "error_message": "",
        "messages": [],
        "agent_logs": [],
    }


# ═══════════════════════════════════════════════════════════════════════════
# Job finalisation
# ═══════════════════════════════════════════════════════════════════════════


def _prune_output_to_schema(
    output_file: str, allowed: set[str], schema_nested: dict | None = None,
    order: list[str] | None = None,
) -> bool:
    """Drop any per-record key not in ``allowed`` from the output JSON; when
    ``schema_nested`` (a nested tree from ``parse_nested_schema``) is present,
    also inner-prune nested objects/arrays to the schema's children.

    ``order`` (W27-5) — the user's field order; keys emit in that order first
    (bookkeeping appended). See ``prune_record_to_schema``.

    Operates on the first top-level key whose value is a list of dicts (the
    records — e.g. ``products``/``jobs``); top-level ``site``/``metadata`` are
    left intact. Rewrites the artifact. Returns True if any keys were dropped.
    This is the deterministic, LLM-independent schema guarantee.

    ``output_file`` is now a File Master key (post-finalize); falls back to a
    local path for the workspace-phase case.
    """
    import src.artifacts as artifacts
    from src.content_types import prune_record_to_schema

    data = None
    try:
        data = artifacts.read_json(output_file)
    except Exception:
        try:
            with open(output_file, encoding="utf-8") as fh:
                data = json.load(fh)
        except (json.JSONDecodeError, OSError, FileNotFoundError):
            return False
    if data is None:
        return False
    pruned = False
    for key, val in list(data.items()):
        if isinstance(val, list) and val and isinstance(val[0], dict):
            before = [list(rec.keys()) for rec in val]
            # W27-5: both branches route through prune_record_to_schema so the
            # user's field order (order=) is honored on every prune path.
            data[key] = [
                prune_record_to_schema(rec, allowed, schema_nested, order=order)
                for rec in val
            ]
            # C5 fix: detect change across ALL records, not just the first.
            # W27-5: ordered comparison — a pure reorder is also a change
            # worth rewriting (key-set equality would swallow it).
            if any(list(rec.keys()) != pre for rec, pre in zip(data[key], before)):
                pruned = True
            break  # only the records list
    if pruned:
        try:
            artifacts.write_json(output_file, data)
        except Exception:
            try:
                with open(output_file, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, ensure_ascii=False)
            except Exception:
                pass
        logger.info("schema prune: trimmed output records to %d allowed fields", len(allowed))
    return pruned


def _rename_output_keys(output_file: str, blob: dict | None) -> bool:
    """[wave-36 §1a] Record-key normalization at finalize: rename record keys
    raw→resolved per the persisted mapping (rename-then-keep — the 658
    name-loss fix). First top-level list-of-dicts only (site/metadata intact),
    like ``_prune_output_to_schema``. Identity when the blob carries no
    renames. Returns True when the file changed."""
    import src.artifacts as artifacts
    from src.field_mapping import rename_map_from_mapping

    rename = rename_map_from_mapping(blob)
    if not rename or not output_file:
        return False
    # [wave-36] A real local file (workspace-phase output) is read/written
    # DIRECTLY — routing it through artifacts.* would silently store it in the
    # FM under the raw path and leave the local file stale.
    _is_local = os.path.isfile(output_file)
    data = None
    if _is_local:
        try:
            with open(output_file, encoding="utf-8") as fh:
                data = json.load(fh)
        except (json.JSONDecodeError, OSError):
            return False
    else:
        try:
            data = artifacts.read_json(output_file)
        except Exception:
            try:
                with open(output_file, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (json.JSONDecodeError, OSError, FileNotFoundError):
                return False
    if not isinstance(data, dict):
        return False
    changed = False
    for key, val in data.items():
        if isinstance(val, list) and val and isinstance(val[0], dict):
            for rec in val:
                if not isinstance(rec, dict):
                    continue
                for raw, resolved in rename.items():
                    if raw in rec:
                        rec[resolved] = rec.pop(raw)
                        changed = True
            break  # only the records list
    if changed:
        if _is_local:
            try:
                with open(output_file, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, ensure_ascii=False)
            except OSError:
                return False
        else:
            try:
                artifacts.write_json(output_file, data)
            except Exception:
                try:
                    with open(output_file, "w", encoding="utf-8") as fh:
                        json.dump(data, fh, indent=2, ensure_ascii=False)
                except Exception:
                    return False
        logger.info(
            "field-mapping rename: %d record key(s) normalized", len(rename),
        )
    return changed


def _finalize_was_cancelled(final_state: dict[str, Any]) -> bool:
    """F3: did the graph end because the user cancelled a human gate?

    Mirrors decisions.is_cancel semantics (decision None, legacy Cancel/
    Abort labels, or reject) against final_state['human_response'] — the
    value every cancel path writes (route_from_human_approval's
    cancel_values check, check_tracker's _handle_failed/_handle_complete).
    """
    try:
        from agents.decisions import is_cancel
    except Exception:
        return False
    response = final_state.get("human_response")
    if not isinstance(response, dict):
        return False
    return is_cancel(response)


def _diagnose_no_execution(site_slug: str, job_id: int) -> str:
    """Job-74 class: say WHY a job reached finalize without ever executing.

    The catch-all below fires for two very different failures, and the old
    message called both "testing cascade exhausted": (a) the cascade actually
    exhausted (job-73 madewell), and (b) a draft that PASSED testing with real
    items but execution never ran at all (job-74 thenile cycle 1: tester PASS
    0.85, 5/5 fields, then the pipeline surfaced at cleanup with no
    execution_status — an approval/interrupt-resume gap, not a scraper
    defect). Diagnosing (b) as (a) sent the RCA down the wrong path.

    Reads the test report from wherever it survived: the F7 failure archive
    (cleanup archives it for every non-SUCCESS job), the FM site folder, or
    the workspace. Best-effort — falls back to the generic message.
    """
    import json as _json
    import os as _os

    try:
        import src.artifacts as artifacts

        candidates: list[Any] = []
        if site_slug:
            candidates.append(
                artifacts.scrapers_key(site_slug, "analysis", f"test_report-{job_id}.json")
            )
            candidates.append(artifacts.scrapers_key(site_slug, "test_report.json"))
        root = _os.environ.get("PROJECT_ROOT", "/app")
        if site_slug:
            candidates.append(
                _os.path.join(root, "workspace", site_slug, "test_report.json")
            )
        for key in candidates:
            try:
                if hasattr(artifacts, "exists") and not str(key).startswith("/"):
                    if not artifacts.exists(key):
                        continue
                    report = artifacts.read_json(key)
                else:
                    if not _os.path.isfile(str(key)):
                        continue
                    with open(str(key), encoding="utf-8", errors="replace") as f:
                        report = _json.load(f)
            except Exception:
                continue
            if not isinstance(report, dict):
                continue
            assessment = str(report.get("overall_assessment") or "").upper()
            try:
                confidence = float(report.get("confidence_score") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if assessment == "PASS":
                # [W26-8/prod-410] the old text claimed an interrupt/resume
                # gap — false for 410, where the ROUTER's exhausted-cascade
                # arm chose cleanup. Point at the [CASCADE] rows instead.
                return (
                    f"Tested PASS (confidence={confidence:.2f}) but execution "
                    "never ran — the router ended the job after testing "
                    "(exhausted-cascade / evidence arm); see the [CASCADE] "
                    "rows for the arm that fired"
                )[:2000]
            # [wave-22 B5] A non-PASS report IS the exhausted-cascade case —
            # but the pipeline already KNOWS why it failed; quote the latest
            # report's verdict and its first HIGH-severity issue instead of
            # the canned sentence (338's headline hid a full verdict that
            # named the exact extraction defect).
            _first_high = ""
            for _issue in report.get("issues") or []:
                if (
                    isinstance(_issue, dict)
                    and str(_issue.get("severity", "")).lower() == "high"
                    and (_issue.get("message") or _issue.get("description"))
                ):
                    _first_high = str(
                        _issue.get("message") or _issue.get("description")
                    )
                    break
            # Keep the historical job-77 phrase as the prefix (downstream
            # greps and the job-77 test pin it), then append the REAL verdict.
            _verdict = (
                "Pipeline ended before execution (testing cascade exhausted "
                "without a passing run) — latest test verdict: "
                f"{assessment or 'UNJUDGED'} (confidence={confidence:.2f})."
            )
            # [wave-93.4 P1 §2e] Complaint class BEFORE the issue sentence
            # (master BUILDER NOTES item 6 — the BETWEEN placement): a
            # 2000-char truncation can never cut the class. Gated on the
            # kill-switch HELPER (lazy import — house style :353/:437), not
            # stamp presence: a stamped report with the switch off renders
            # the legacy text byte-identically. The clause vocabulary
            # (wall/infra/harness/code/mapping, writer-fixable, checkpoint
            # banked, digits) contains no site_history non-wall/outage token
            # and sits OUTSIDE the discriminator's issue-text window, so
            # Class A wall-evidence classification is unchanged.
            try:
                from agents.nodes.route_after_testing import (
                    complaint_routing_enabled,
                )

                if complaint_routing_enabled():
                    _cc_term = (
                        report.get("complaint_classes")
                        if isinstance(report, dict)
                        else None
                    )
                    if isinstance(_cc_term, dict) and _cc_term.get(
                        "primary_class"
                    ):
                        _verdict += (
                            f" Complaint class: {_cc_term['primary_class']}"
                            f" (writer-fixable: "
                            f"{'yes' if _cc_term.get('has_fixable_issues') else 'no'};"
                            f" checkpoint banked: "
                            f"{_cc_term.get('checkpoint_urls', 'n/a')} URLs)"
                        )
            except Exception:
                pass
            if _first_high:
                _verdict += f" First high-severity issue: {_first_high}"
            return _verdict[:2000]
    except Exception:
        pass
    return (
        "Pipeline ended before execution (testing cascade exhausted "
        "without a passing run)"
    )[:2000]


def _output_file_has_zero_items(output_file: str) -> bool:
    """Jobs 309/310: True when the execution output parses but holds 0 records.

    Content-type-agnostic: any top-level list-of-dicts counts (products/jobs/
    articles/…), and a bare top-level array counts too. Deliberately
    conservative — any read/parse problem returns False (the job then takes
    the normal ladder) so we never fail a job on OUR OWN read error, only on
    a demonstrably empty extraction.
    """
    if not output_file:
        return False
    try:
        import json as _json
        import os as _os

        path = output_file
        if not _os.path.isabs(path):
            path = _os.path.join(_os.environ.get("PROJECT_ROOT", "/app"), path)
        if not _os.path.isfile(path):
            return False
        with open(path, encoding="utf-8", errors="replace") as f:
            data = _json.load(f)
    except Exception:
        return False
    if isinstance(data, list):
        return len([r for r in data if isinstance(r, dict)]) == 0
    if not isinstance(data, dict):
        return False
    for v in data.values():
        if isinstance(v, list):
            if any(isinstance(r, dict) for r in v):
                return False
    # No list-of-dicts anywhere (or all empty) → zero records.
    return True


def _output_banned_abort(output_file: str) -> dict | None:
    """[wave-93 F1] ``metadata.banned_abort`` + ``rows_banked`` from the run's
    output artifact, else None. Reads the SAME file the ladder's zero-items
    arm reads (job.output_file; relative paths resolve against PROJECT_ROOT).
    Exception-safe: any read/parse problem returns None — a banned_abort
    verdict is only ever stamped on evidence WE can actually read.
    """
    if not output_file:
        return None
    try:
        import json as _json
        import os as _os

        path = output_file
        if not _os.path.isabs(path):
            path = _os.path.join(_os.environ.get("PROJECT_ROOT", "/app"), path)
        if not _os.path.isfile(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            data = _json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    meta = data.get("metadata")
    ba = meta.get("banned_abort") if isinstance(meta, dict) else None
    if not isinstance(ba, dict):
        return None
    # [wave-93 R-N1 P0] rows_banked counts SUBSTANTIVE rows only — the row
    # quality predicate: a dict row is substantive iff it has a truthy
    # ``title`` (the field every content domain's real extraction set carries;
    # error rows carry ``remarks`` and no/empty title). The trip write is
    # UNFILTERED (templates append ``_error_item`` / no-title block rows
    # BEFORE the trip check), so the old raw dict count let a zero-real-row
    # trip read rows_banked=5 → the finalize arm below flipped it COMPLETED —
    # the exact false-success class this wave prevents. Artifact shape is
    # unchanged; only this reader's count is filtered.
    def _row_is_substantive(row: object) -> bool:
        return isinstance(row, dict) and bool(row.get("title"))

    rows = 0
    if isinstance(data, list):  # defensive: bare-array shape
        rows = len([r for r in data if _row_is_substantive(r)])
    else:
        for v in data.values():
            if isinstance(v, list):
                rows = max(rows, len([r for r in v if _row_is_substantive(r)]))
    out = dict(ba)
    out["rows_banked"] = rows
    return out


_BANNED_ABORT_NOTE_MARK = "Partial harvest: blocked after"


def _apply_banned_abort_flag(job, ba: dict) -> None:
    """[wave-93 F7] Persist the structured partial-harvest flag on the job
    row — the wave-72 flag-channel precedent (``fields_unavailable`` /
    ``field_notes`` JSONFields, models.py:237/:251 — NO migration):
    ``job.notes`` gains a LEADING ``Partial harvest: …`` line (the note the
    UI/job detail renders first) and ``field_notes["banned_abort"]`` carries
    the structured dict. The /intake chips read fields_unavailable; this
    dict rides the sibling channel (job-visible via API/admin today — the
    chips do not render field_notes keys, so no UI change is invented here).
    Idempotent: the leading line is never duplicated.
    """
    try:
        consecutive = int(ba.get("consecutive_bans") or 0)
        rows = int(ba.get("rows_banked") or 0)
        last_url = str(ba.get("last_url") or "")
        last_status = int(ba.get("last_status") or 0)
        line = (
            f"{_BANNED_ABORT_NOTE_MARK} {consecutive} consecutive bans "
            f"({rows} rows banked; last={last_url}"
            + (f", last_status={last_status}" if last_status else "")
            + ")"
        )
        notes = job.notes or ""
        if _BANNED_ABORT_NOTE_MARK not in notes:
            job.notes = f"{line}\n{notes}".strip()
        merged = dict(getattr(job, "field_notes", None) or {})
        merged["banned_abort"] = {
            "consecutive_bans": consecutive,
            "last_url": last_url,
            "last_status": last_status,
            "rows_banked": rows,
        }
        job.field_notes = merged
        job.save(update_fields=["notes", "field_notes"])
        logger.warning(
            "Job %s: banned_abort partial flag stamped (rows_banked=%d, "
            "consecutive_bans=%d, last=%s)",
            job.id, rows, consecutive, last_url[:120],
        )
    except Exception as exc:
        logger.warning("banned_abort flag stamp failed: %s", exc)


def _final_status_ladder(
    final_state: dict,
    *,
    already_terminal: bool,
    was_cancelled: bool,
    error_message: str,
    output_file: str,
    diagnose_no_execution=None,
    rescue_count: int = 0,
    rescue_file: str = "",
    execution_started: bool = True,
    banned_abort: dict | None = None,
) -> tuple[str, str]:
    """The finalize status decision, as a pure function. [wave-19 T1.5]

    Returns ``(status, diagnostic)``: ``status`` is "" when the caller must
    leave the job untouched (``already_terminal``); ``diagnostic`` is a NEW
    failure reason for an otherwise-empty error_message (never-executed /
    zero-items arms), "" when the job's existing error_message already tells
    the story.

    The wave-19 ordering: the arms that PROVE the pipeline broke (explicit
    FAILED status, never executed, zero-item output) outrank a carried
    error_message — because by the time we get here the commonest
    error_message is a STALE interrupt-era note (323/D3): validate_coverage's
    missing-file interrupt set it, a later recovery answered it, execution
    extracted real items, and the old ladder's ``elif job.error_message:``
    killed the productive run anyway. A productive execution now outranks the
    note; the caller scrubs the stale note on COMPLETED.

    The wave-40 ordering is authority order: cancel > real-items rescue >
    execution verdict > diagnostics. The rescue arm (T9) upgrades a
    FAILED/zero verdict to COMPLETED only when the caller hands in job-scoped
    evidence (``_real_items_evidence``: ``rescue_count`` good rows in
    ``rescue_file``, this job's started_at window + draft provenance) while
    the state claims zero items. Structural invariants: never fires for a
    cancelled job, and a COMPLETED row must never end with 0 items — so a
    zero credit is impossible (``rescue_count > 0`` is the arm's first
    clause). ``input_mode`` arrives inside the state dict ``_finalize_job``
    already passes down. ``rescue_file`` is load-bearing, not decorative —
    the arm credits nothing without the pointer to the output that carried
    the rows (see ``_rescue_fires``).
    """
    if already_terminal:
        return "", ""
    if was_cancelled:
        # F3: a user Cancel ends the graph with no error_message and no FAILED
        # execution_status — the old ladder blessed it COMPLETED with 0
        # products (prod jobs 263/266/327).
        return ScrapeJob.STATUS_CANCELLED, ""
    # [wave-40 T9] Job-scoped real-items evidence outranks a stale failure
    # verdict. `_rescue_fires` is the single statement of the binding
    # invariant (count > 0, evidence file known, state claims zero, min count
    # held). Never fires for cancelled jobs (the arm above already returned);
    # never credits a zero.
    if _rescue_fires(final_state, rescue_count, rescue_file,
                     execution_started=execution_started):
        return ScrapeJob.STATUS_COMPLETED, ""
    # [wave-93 F1] Execution-lane ban-breaker trip: completion-preserving
    # partial harvest. The draft measured N consecutive bans mid-production
    # and exited 2 with a partial artifact — the old ladder read only the
    # rc!=0 -> FAILED verdict and converted a healthy-site transient burst on
    # a small catalog into a bare FAILED. Here the arm reads the run's OWN
    # output evidence (``banned_abort`` is `_output_banned_abort`'s read of
    # the artifact the run wrote, rows included): rows > 0 → COMPLETED with
    # the structured flag (the caller stamps it); rows == 0 → FAILED with the
    # sentinel in the diagnostic so ops see WHY. Cancelled/rescue keep
    # precedence (both arms above returned already).
    if banned_abort is not None:
        if int(banned_abort.get("rows_banked") or 0) > 0:
            return ScrapeJob.STATUS_COMPLETED, ""
        try:
            from agents.constants import ban_abort_token as _ban_tok

            _diag = _ban_tok(
                int(banned_abort.get("consecutive_bans") or 0),
                str(banned_abort.get("last_url") or ""),
                last_status=int(banned_abort.get("last_status") or 0),
            )
        except Exception:
            _diag = (
                "BAN-ABORT: blocked after "
                f"{int(banned_abort.get('consecutive_bans') or 0)} consecutive "
                f"bans (last={banned_abort.get('last_url') or ''})"
            )
        return ScrapeJob.STATUS_FAILED, _diag
    if final_state.get("execution_status") == "FAILED":
        return ScrapeJob.STATUS_FAILED, ""
    if not final_state.get("execution_status") and not output_file:
        # Job 304: the testing-cascade FAIL route lands on cleanup from a
        # conditional edge (no state-update channel). Any job that reaches
        # finalize without EVER executing did not succeed; say so.
        if diagnose_no_execution is not None:
            try:
                return ScrapeJob.STATUS_FAILED, diagnose_no_execution()
            except Exception:
                pass
        return ScrapeJob.STATUS_FAILED, "Pipeline never executed (no execution status, no output)"
    if output_file and _output_file_has_zero_items(output_file):
        # Jobs 309/310 (pillowtalk e2e): an execution that RUNS but extracts
        # nothing is a failure of the job's purpose, not a success with an
        # empty file.
        return ScrapeJob.STATUS_FAILED, "Execution produced 0 items (output file contains no records)"
    if error_message:
        if final_state.get("execution_status") and output_file:
            # [2026-11-05 F6] A state that CLAIMS a productive execution but
            # whose execution Step never STARTED (marltons L360 / bonprix L369
            # "Tested PASS … execution never ran"; prod eurokos hollow) is the
            # hollow-credit class — never bless it COMPLETED. The caller
            # computes execution_started from the DB, not the state, so the
            # claim cannot vouch for itself.
            if not execution_started:
                return (
                    ScrapeJob.STATUS_FAILED,
                    "PASS verdict without an execution Step",
                )
            # Productive execution (ran, and its output held real records —
            # the zero-items arm above already failed on empty) + a carried
            # error: the error is interrupt-era residue, not a verdict. The
            # job's purpose was served; the caller scrubs the note.
            return ScrapeJob.STATUS_COMPLETED, ""
        # No productive evidence contradicts it — the recorded error stands.
        return ScrapeJob.STATUS_FAILED, ""
    # [2026-11-05 F6] Same guard on the fallthrough: output held real records
    # (the arms above would have failed it otherwise) but no execution Step
    # ever started — the rows are unattributable; say so honestly.
    if not execution_started:
        return (ScrapeJob.STATUS_FAILED, "PASS verdict without an execution Step")
    return ScrapeJob.STATUS_COMPLETED, ""


# ═══════════════════════════════════════════════════════════════════════════
# [wave-40 T8] Job-scoped real-items evidence — the evidence layer under the
# finalize rescue ladder. `_real_items_evidence` + `_rescue_min_count` are
# consumed by `_finalize_job`/`_final_status_ladder` (wave-40 T9).
# ═══════════════════════════════════════════════════════════════════════════

# Top-level record keys a content-type output may use besides the job's own
# output_key (mirrors the key list `_scraper_has_real_items`'s file scan uses).
_RESCUE_ROW_KEYS = ("products", "jobs", "articles", "results", "items",
                    "threads", "pages")

# output_%Y-%m-%d_%H%M%S[_%f]_{pid}.json — the optional middle field is the
# templates' 6-digit %f stamp (e.g. 000001), not a sub-second claim.
_RESCUE_OUTPUT_NAME_PATTERN = (
    r"^output_(?P<date>\d{4}-\d{2}-\d{2})_(?P<clock>\d{6})"
    r"(?:_(?P<micro>\d{6}))?_(?P<pid>\d+)\.json$"
)


def _rescue_min_count(input_mode: str) -> int:
    """Minimum real rows a rescue must prove, by input mode.

    Identical to the wave-37 adaptive ladder rule: url_list/list_page jobs
    extract from user-supplied URLs — 1 rich row IS a success — while
    navigation/search_term jobs need 3+ to prove discovery worked.
    """
    return 1 if (input_mode or "").strip() in ("url_list", "list_page") else 3


def _rescue_fires(
    final_state: dict, rescue_count: int, rescue_file: str = "",
    *, execution_started: bool = True,
) -> bool:
    """[wave-40 T9 r1] The SINGLE statement of the rescue invariant.

    The binding business rule lives here and nowhere else — the ladder arm
    and `_finalize_job`'s side-effect block both call this, so the two can
    never drift. The rescue upgrades a FAILED/zero verdict to COMPLETED only
    when ALL of:

    - the state carries an ``execution_status`` — run_execution produced a
      verdict, so production actually ran. [wave-55 C4] A state without one
      means execution never happened (skipped, or the graph died before it):
      there is no production output to attribute and stamping the test
      phase's rows COMPLETED is the prod-1225 lie (code_generation FAILED +
      execution SKIPPED + COMPLETED pc=9);
    - ``execution_started`` — the ``execution`` Step actually STARTED.
      [wave-55 C4] The verdict above is a prompt-authored string, and graph.py
      writes ``execution_status: "FAILED"`` from several fast-fail arms
      (writer timeout, tester wall-clock death, discovery auth wall, …) with
      ``goto="cleanup"`` and no execution Step behind it; the caller passes
      ``_execution_started_epoch(job) is not None`` so the DB, not the state,
      decides whether a production window exists.
    - ``rescue_count > 0`` — this job demonstrably produced real rows; a
      zero credit is structurally impossible;
    - ``rescue_file`` is truthy — nothing is credited without a pointer to
      the output that carried the rows;
    - the state claims ZERO items — a productive run is never re-judged;
    - the count clears the input mode's minimum (`_rescue_min_count`).

    Net effect: a COMPLETED row can never end with ``product_count == 0``.
    Cancelled jobs are excluded by the ladder's cancel arm, which runs first.
    """
    state = final_state or {}
    if not str(state.get("execution_status") or "").strip():
        return False  # [wave-55 C4] execution never ran — see the docstring
    if not execution_started:
        return False  # [wave-55 C4] no execution Step start = no production window
    return (
        rescue_count > 0
        and bool(rescue_file)
        and int(state.get("product_count") or 0) == 0
        and rescue_count >= _rescue_min_count(
            state.get("input_mode") or "navigation")
    )


def _output_name_epoch(name: str) -> float | None:
    """``output_%Y-%m-%d_%H%M%S[_%f]_{pid}.json`` → UTC epoch, else None.

    The filename IS the write time: the File Master /list endpoint returns keys
    without mtimes, so an FM key's own name is the only freshness signal it
    has. Both the ``_%f`` and the no-``%f`` shapes are matched.
    """
    import re

    match = re.match(_RESCUE_OUTPUT_NAME_PATTERN, name or "")
    if not match:
        return None
    from datetime import datetime as _datetime
    from datetime import timezone as _dttz

    try:
        stamp = _datetime.strptime(
            f"{match.group('date')}_{match.group('clock')}", "%Y-%m-%d_%H%M%S"
        )
    except ValueError:
        return None
    return stamp.replace(tzinfo=_dttz.utc).timestamp()


# [wave-55 H5] A file younger than this relative to the kept-5 set belongs to
# the same run era. Pruning inside the era is how prod 1186/1198 lost their
# own output and were served another job's 10-row artifact.
FM_PRUNE_GRACE_SECONDS = 300


def _prunable_output_keys(
    keys: list[str],
    own_name: str = "",
    protected: set[str] | None = None,
    grace_seconds: int = FM_PRUNE_GRACE_SECONDS,
) -> list[str]:
    """Which of ``keys`` the keep-newest-5 prune may delete. [wave-55 H5]

    The bare keep-5 rule orphans a job's ``output_file`` as soon as 5 newer
    outputs land for the same slug — the File Master keys are slug-scoped, so
    the file it names is this job's, and the job page then falls back to
    another run's artifact. A key is prunable only when ALL of:

    - it sits outside the newest 5 by name order (unchanged);
    - it is not the finalizing job's own output (``own_name``, key or name);
    - no live or recently-terminal sibling resolves through it (``protected``);
    - its name-epoch is more than ``grace_seconds`` older than the oldest KEPT
      key — a file near-in-time to the kept set is the same era.

    A name with no parseable stamp carries no era claim, so the grace rule
    cannot protect it and the bare keep-5 order still governs it.
    """
    ordered = sorted(keys)
    if len(ordered) <= 5:
        return []
    candidates, kept = ordered[:-5], ordered[-5:]
    kept_epochs = [
        e for e in (_output_name_epoch(k.split("/")[-1]) for k in kept)
        if e is not None
    ]
    floor = (min(kept_epochs) - grace_seconds) if kept_epochs else None
    own = os.path.basename(own_name or "")
    protected = protected or set()
    doomed = []
    for key in candidates:
        name = key.split("/")[-1]
        if own and name == own:
            continue
        if name in protected:
            continue
        if floor is not None:
            epoch = _output_name_epoch(name)
            if epoch is not None and epoch >= floor:
                continue
        doomed.append(key)
    return doomed


def _era_protected_output_names(slug: str) -> set[str]:
    """Output basenames a live or recently-terminal sibling still points at.

    [wave-55 H5] The keep-5 prune is slug-scoped, so it can delete a file a
    non-terminal sibling — or one that finished inside the grace window —
    still resolves through its own run window. Terminal-and-old rows are not
    protected: their window is closed and the job page reports the pruned
    output honestly.
    """
    if not slug:
        return set()
    cutoff = timezone.now() - timezone.timedelta(seconds=FM_PRUNE_GRACE_SECONDS)
    rows = (
        ScrapeJob.objects.filter(
            Q(site_folder=slug) | Q(site_folder=f"scrapers/{slug}")
        ).filter(
            Q(completed_at__gte=cutoff) | ~Q(status__in=_TERMINAL_JOB_STATUSES)
        )
        .exclude(output_file="")
        .values_list("output_file", flat=True)
    )
    return {os.path.basename(v) for v in rows if v}


def _prune_fm_outputs(job, site_slug: str) -> None:
    """Keep-newest-5 prune over ``scrapers/{slug}/output_*.json``, bounded.

    The inline loop this replaces pruned purely by name order, so a busy site
    deleted the file the just-finalized job (and its siblings) still point at.
    The plan is `_prunable_output_keys`'s; every failure here skips the prune
    rather than deleting blind.
    """
    if not site_slug:
        return
    try:
        import src.artifacts as artifacts

        outs = [
            k for k in artifacts.list_keys(f"scrapers/{site_slug}/")
            if k.split("/")[-1].startswith("output_") and k.endswith(".json")
        ]
        # M5/R2: partner-job outputs are exempt (spec: fetchable via the
        # sync API forever). Unowned/legacy files keep pruning.
        try:
            from scraper.api.output_index import partner_owned_keys

            protected = partner_owned_keys(site_slug)
        except Exception:
            protected = set()
        outs = [k for k in outs if k not in protected]
        doomed = _prunable_output_keys(
            outs,
            own_name=job.output_file or "",
            protected=_era_protected_output_names(site_slug),
        )
        for old in doomed:
            try:
                artifacts.delete(old)
            except Exception:
                pass
        if doomed:
            logger.info(
                "Job %d: pruned %d old output(s) from FM (kept newest 5, "
                "%d protected)",
                job.id, len(doomed), len(outs) - len(doomed),
            )
    except Exception as exc:
        logger.warning("Job %d: FM output prune skipped: %s", job.id, exc)


def _parse_iso_epoch(value) -> float | None:
    """ISO-8601 timestamp → UTC epoch seconds, else None. [wave-49 F3]

    Generated outputs stamp ``datetime.isoformat()`` strings. A ``Z`` suffix
    becomes ``+00:00``; a naive stamp (no tzinfo) is read as UTC — the
    templates stamp ``timezone.now()`` (aware), but hand-written payloads may
    not be.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime as _datetime
    from datetime import timezone as _dttz

    try:
        stamp = _datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_dttz.utc)
    return stamp.timestamp()


def _payload_freshness_epoch(payload: object, output_key: str) -> float | None:
    """Best in-payload write timestamp of one output file, else None.

    [wave-49 F3] Preference: ``site.scraped_at`` (every generated template
    stamps it at write time — http_navigation/api/navigation/playwright),
    else the newest row-level ``scraped_at`` across the known output keys.
    The in-payload stamp outranks the filename in BOTH directions — a fresh
    payload with an old name admits (prod-770's same-run publish), a stale
    payload with a fresh name excludes (the job-468 phantom bleed).
    """
    if not isinstance(payload, dict):
        return None
    site = payload.get("site")
    if isinstance(site, dict):
        epoch = _parse_iso_epoch(site.get("scraped_at"))
        if epoch is not None:
            return epoch
    newest = None
    keys = [output_key] + [k for k in _RESCUE_ROW_KEYS if k != output_key]
    for key in keys:
        value = payload.get(key)
        if not isinstance(value, list):
            continue
        for row in value:
            if not isinstance(row, dict):
                continue
            epoch = _parse_iso_epoch(row.get("scraped_at"))
            if epoch is not None and (newest is None or epoch > newest):
                newest = epoch
    return newest


def _rescue_dead_row(row: dict) -> bool:
    """Dead-row predicate — `route_after_testing._is_dead_product`, imported so
    the rescue can never drift from the router's definition (redirect/404/410
    status codes + soft-404 markers). If that module is unimportable, the same
    two checks run off agents.constants — which owns BOTH constants (T8 r1
    moved SOFT_404_MARKERS there so this tier is genuinely reachable,
    `route_after_testing` importing it back); if even that fails the row is
    KEPT — a rescue slightly over-counting a real file beats a decode hiccup
    discarding the whole file.
    """
    try:
        from agents.nodes.route_after_testing import _is_dead_product

        return bool(_is_dead_product(row))
    except Exception:
        pass
    try:
        from agents.constants import DEAD_STATUS_CODES, SOFT_404_MARKERS

        if row.get("status_code", 200) in DEAD_STATUS_CODES:
            return True
        remarks = (row.get("remarks") or "").lower()
        return any(marker in remarks for marker in SOFT_404_MARKERS)
    except Exception:
        return False


def _rescue_row_shaped(row: dict) -> bool:
    """[wave-55 C3] The item-shape floor the router applies to ground truth,
    mirrored here so the rescue's row counter cannot drift from it.

    ``route_after_testing._row_url_has_path`` is the definition; the local
    fallback keeps the floor alive if that module is ever unimportable (same
    belt as `_rescue_dead_row`). A row with no URL key at all is not this
    floor's verdict — it fails OPEN, so a content type that carries no URL
    (or a shape problem) never blinds the rescue.
    """
    try:
        from agents.nodes.route_after_testing import _row_url_has_path

        return bool(_row_url_has_path(row))
    except Exception:
        pass
    url = row.get("url") or row.get("product_url") or ""
    if not url:
        return True
    try:
        from src.discovery_quality import row_url_is_item_shaped

        return bool(row_url_is_item_shaped(url))
    except Exception:
        return True


def _good_rows(data: object, fields: list[str], output_key: str) -> list[dict]:
    """Rows of one output payload that qualify as real items.

    Same predicate chain as the wave-37 rescue guard
    (`route_after_testing._scraper_has_real_items`, :623-646, with the job-118
    schema union the caller folds into ``fields``): the payload's top-level
    list under ``output_key`` (then the known content-type keys), minus dead
    rows, keeping rows that carry at least one filter/schema field — or, when
    the job declares none, any substantive (non-bookkeeping) field. A
    ``metadata.phase == "discovery"`` payload (job-76's URL stubs) is never
    extraction truth. [wave-55 C3] rows also carry the item-shape floor: a
    nav/listing URL (job 1200's category pages, 1068's collection paths) is
    not a real item even with a defaulted price on it, so it must not count
    toward the rescue. Any shape problem degrades to [] — never raises.
    """
    try:
        if isinstance(data, list):
            # Bare top-level array — the shape `_output_file_has_zero_items`
            # also admits.
            rows = [r for r in data if isinstance(r, dict)]
        elif isinstance(data, dict):
            metadata = data.get("metadata")
            if isinstance(metadata, dict) and metadata.get("phase") == "discovery":
                return []
            rows = []
            for key in [output_key] + [k for k in _RESCUE_ROW_KEYS
                                       if k != output_key]:
                value = data.get(key)
                if isinstance(value, list) and value:
                    rows = [r for r in value if isinstance(r, dict)]
                    break
        else:
            return []
        live = [r for r in rows if not _rescue_dead_row(r)]
        if fields:
            from src.content_types import _field_has_value

            # [wave-50 T4] Core-value bar: typed numeric zero is data (468),
            # empty string is not (1116's defaulted-currency junk rows).
            return [r for r in live
                    if _rescue_row_shaped(r)
                    and any(_field_has_value(r.get(field)) for field in fields)]
        try:
            from src.content_types import has_substantive_field
        except Exception:

            def has_substantive_field(item):  # type: ignore[misc]
                return bool(item.get("title"))

        return [r for r in live
                if _rescue_row_shaped(r) and has_substantive_field(r)]
    except Exception:
        return []


def _execution_started_epoch(job: ScrapeJob) -> float | None:
    """[wave-55 C4] When did THIS job's execution phase begin (UTC epoch)?

    The ``execution`` Step row is the phase clock: `_notify_phase` stamps its
    ``started_at`` the moment run_execution hands the subprocess off (latest
    attempt), and nothing stamps it when the phase never began —
    `_close_open_steps` finalizes a never-started step SKIPPED without a
    start. ``None`` ⇒ no production window: every output on disk predates
    execution and is test-phase or prior-job material. Unsaved instances
    (the evidence fixtures) have no Step rows to read — same answer.
    """
    if getattr(job, "pk", None) is None:
        return None
    try:
        step = (job.steps.filter(phase="execution", started_at__isnull=False)
                .order_by("-started_at").only("started_at").first())
    except Exception:
        return None
    started = getattr(step, "started_at", None) if step else None
    if started is None:
        return None
    from datetime import timezone as _dttz

    if timezone.is_naive(started):
        started = started.replace(tzinfo=_dttz.utc)
    return started.timestamp()


def _real_items_evidence(
    slug: str, job: ScrapeJob, final_state: dict | None = None
) -> tuple[int, str]:
    """How many real rows did THIS job demonstrably produce, and in which file?

    Returns ``(good_row_count, locator)`` — locator is the local path or File
    Master key of the qualifying output that carried the most rows — or
    ``(0, "")`` when nothing qualifies. Three sources, best-of-N: (a)
    ``workspace/{slug}/output_*.json`` (mtime), (b) local
    ``scrapers/{slug}/output_*.json`` (mtime — dev bind-mount only), (c) FM
    keys ``scrapers/{slug}/output_*.json`` (payload-timestamp-first window,
    name epoch as fallback) via ``src.artifacts``.

    Deliberately JOB-scoped, not attempt-scoped: the wave-37 rescue predicate
    (`_scraper_has_real_items`) scans workspace-only and gates on the current
    draft / last_tested_at, so prod 762 (8 workspace outputs from earlier
    cycles, all older than the crashed attempt's draft floor → honest FAIL
    with 4+ real products on disk) and prod 770 (its own cleanup agent had
    already moved the 19-product output to ``scrapers/``, so a workspace-only
    scan saw nothing) both escaped it. Here the window opens at EXECUTION
    start — the execution Step's ``started_at``, minus the same 5s
    same-second-write tolerance, and never before the job's own start
    ([wave-55 C4], the F8 precedent run_execution applies to its own output
    pick: rows a test phase wrote before the subprocess ran are not
    production output). A job with no execution Step start keeps the
    job-scoped ``started_at - 5s`` window.

    HONEST LIMITS. (1) Attribution is job-scoped, not output-to-sha: output
    files carry no draft sha, so sha-level attribution is impossible
    retroactively — the trace guard instead requires draft provenance for this
    job (state ``tested_draft_sha256`` / ``last_tested_draft_fp``, or this
    job's per-job FM draft key ``scrapers/{slug}/jobs/scraper-{job_id}.py``).
    (2) An FM key is window-gated on its PAYLOAD timestamp first
    (``site.scraped_at``, then newest row ``scraped_at``), falling back to the
    name epoch only when the payload is unstamped — [wave-49 F3], after job
    468 proved a prior job's stale output left in the FM (immortal under the
    prune's partner-owned exemption) admitted on its fresh-looking name and
    read as phantom rows. The in-payload stamp outranks the name in BOTH
    directions, so prod 770's same-run publish (earlier-stamped name,
    payload stamped at write time) still admits. An unstamped payload with a
    pre-window name is excluded — the honest under-credit. Cross-job
    exclusion on the FM path rests on this gate plus the trace guard (state
    provenance is this job's checkpoint; the per-job draft key is this
    job's). (3) A
    local output whose stamped name already proves it predates this job is a
    prior job's leftover re-hydrated into this workspace — its mtime is only
    the copy time — so it counts only when this job's own draft sits beside it
    IN THE SAME DIRECTORY — a workspace draft never vouches for
    scrapers/{slug}/ files, and vice versa (T8 r1) — which vouches for the
    SAME job's earlier-cycle outputs (762's shape).
    (4) Sources (b) are dev-bind-mount only; in prod only (a) pre-publish and
    (c) exist. Every read error degrades to ``(0, "")`` — a rescue must never
    fail a job on OUR OWN read error.

    Kill switch: ``REAL_ITEMS_RESCUE_ENABLED=0`` (default on).
    """
    if os.getenv("REAL_ITEMS_RESCUE_ENABLED", "1") == "0":
        return 0, ""
    state = final_state or {}
    started = getattr(job, "started_at", None)
    if not slug or started is None:
        # No start time → no attribution window → no honest attribution.
        return 0, ""
    job_id = getattr(job, "id", None)

    # ── Trace guard: a draft must be traceable to THIS job ──────────────────
    draft_key = f"scrapers/{slug}/jobs/scraper-{job_id}.py" if job_id else ""
    artifacts = None
    fm_keys: list[str] = []
    try:
        import src.artifacts as artifacts

        fm_keys = [
            key for key in (artifacts.list_keys(f"scrapers/{slug}/") or [])
            if isinstance(key, str)
        ]
    except Exception as exc:
        logger.warning(
            "Job %s: real-items FM listing unavailable (%s) — local sources only",
            job_id, exc,
        )
        fm_keys = []
    has_provenance = any(
        str(state.get(key) or "").strip()
        for key in ("tested_draft_sha256", "last_tested_draft_fp")
    ) or bool(draft_key and draft_key in fm_keys)
    if not has_provenance:
        return 0, ""

    # ── Job window + the content-type field contract ────────────────────────
    from datetime import timedelta as _timedelta
    from datetime import timezone as _dttz

    try:
        started_at = started
        if timezone.is_naive(started_at):
            started_at = started_at.replace(tzinfo=_dttz.utc)
        job_floor = (started_at - _timedelta(seconds=5)).timestamp()
        # [wave-55 C4] The window opens at EXECUTION start — the F8 precedent
        # (run_execution floors `_find_newest_output` at subprocess start and
        # prod 319 shipped code_tester's sample written 32s BEFORE execution),
        # never applied to this path. Rows written before the subprocess ran
        # are test-phase or prior-job material: prod 879 and 1217 shipped an
        # `output_file` 4.4 / 8.8 min OLDER than execution. No execution Step
        # start (legacy rows, unsaved instances) keeps the job-scoped floor,
        # with the same 5s same-second-write tolerance both floors use.
        exec_floor = _execution_started_epoch(job)
        floor = (
            job_floor if exec_floor is None
            else max(job_floor, exec_floor - _timedelta(seconds=5).total_seconds())
        )
    except Exception:
        return 0, ""
    ct_config = state.get("content_type_config") or {}
    output_key = (ct_config.get("output_key", "products") if ct_config
                  else "products")
    fields: list[str] = []
    try:
        from src.content_types import output_filter_fields

        fields = list(output_filter_fields(ct_config.get("content_type", "")) or [])
    except Exception:
        fields = []
    try:
        # [wave-36 B1 / job-118] schema union (resolved ∪ raw ∪ custom): when
        # the job's own schema asks for NONE of the content type's filter
        # fields, judge rows by the fields the user actually requested.
        from src.field_mapping import union_output_fields

        schema_fields = [
            str(f).strip().lower()
            for f in union_output_fields(state) if str(f).strip()
        ]
        output_schema = state.get("output_schema")
        if not schema_fields and isinstance(output_schema, dict):
            schema_fields = [
                str(k).strip().lower() for k in output_schema.keys()
                if str(k).strip()
            ]
        schema_fields = [
            f for f in schema_fields if f not in ("title", "url", "src_url")
        ]
        if schema_fields and fields and not (set(fields) & set(schema_fields)):
            fields = schema_fields
    except Exception:
        pass

    from pathlib import Path as _P

    root = _P(getattr(settings, "PROJECT_ROOT", os.getcwd()))
    ws_dir = root / "workspace" / slug
    local_scrapers_dir = root / "scrapers" / slug

    def _draft_beside(directory) -> bool:
        """[T8 r1] Does this job's draft sit in exactly this directory? A draft
        vouches only for the files it sits BESIDE — a workspace draft must not
        admit stale-named leftovers under scrapers/{slug}/, or the prior-rows
        residual widens to source (b)."""
        candidates = [directory / "scraper_draft.py"]
        if job_id:
            candidates.append(directory / "jobs" / f"scraper-{job_id}.py")
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return True
            except OSError:
                continue
        return False

    ws_vouches = _draft_beside(ws_dir)
    scrapers_vouches = _draft_beside(local_scrapers_dir)

    best_count, best_fresh, best_loc = 0, 0.0, ""

    def _consider(count: int, fresh: float, locator: str) -> None:
        nonlocal best_count, best_fresh, best_loc

        if count > 0 and (count > best_count
                          or (count == best_count and fresh > best_fresh)):
            best_count, best_fresh, best_loc = count, fresh, locator

    # ── Sources (a) + (b): local output files, freshness-gated by mtime ────
    for directory, draft_beside in ((ws_dir, ws_vouches),
                                    (local_scrapers_dir, scrapers_vouches)):
        try:
            names = sorted(os.listdir(directory)) if directory.is_dir() else []
        except OSError:
            names = []
        # [wave-50 T4] The credited count is the NAMED file's row count —
        # per-file max, never a sum across cycle files. Job 1116 recorded 15
        # (5+0+5+0+… across 9 cycle outputs) while the named evidence file
        # held 5; product_count and output_file must describe the same bytes.
        source_rows, source_loc, source_fresh = 0, "", 0.0
        for name in names:
            if not (name.startswith("output_") and name.endswith(".json")):
                continue
            path = directory / name
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < floor:
                continue  # predates this job's window — not this job's output
            name_epoch = _output_name_epoch(name)
            if name_epoch is not None and name_epoch < floor and not draft_beside:
                continue  # see HONEST LIMITS (3) — per-directory vouch (T8 r1)
            try:
                data = json.loads(
                    path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue  # unreadable/unparseable — one file is not evidence
            rows = _good_rows(data, fields, output_key)
            if not rows:
                continue
            fresh = name_epoch if name_epoch is not None else mtime
            if len(rows) > source_rows or (
                len(rows) == source_rows and fresh > source_fresh
            ):
                source_rows, source_loc, source_fresh = len(rows), str(path), fresh
        if source_rows:
            _consider(source_rows, source_fresh, source_loc)

    # ── Source (c): File Master output keys, payload-first freshness ────────
    if artifacts is not None and fm_keys:
        fm_rows, fm_loc, fm_fresh = 0, "", 0.0
        for key in fm_keys:
            name = key.rsplit("/", 1)[-1]
            if not (name.startswith("output_") and name.endswith(".json")):
                continue
            try:
                payload = json.loads(artifacts.read_text(key))
            except Exception:
                continue  # one unreadable key must not discard the others
            # [wave-49 F3] The window gate runs on the PAYLOAD timestamp when
            # the payload carries one, falling back to the name epoch only
            # when it doesn't. A stale payload is excluded even behind a
            # fresh name (job-468: a Sep-16 file a prior job left in the FM
            # read as 81 phantom rows); a fresh payload admits despite an
            # old name (prod-770's same-run publish). No payload stamp AND a
            # name-less key is excluded — nothing attributes it to this job.
            name_epoch = _output_name_epoch(name)
            fresh = _payload_freshness_epoch(payload, output_key) or name_epoch
            if fresh is None or fresh < floor:
                continue
            rows = _good_rows(payload, fields, output_key)
            if not rows:
                continue
            # [wave-50 T4] per-file max — see the workspace-source note.
            if len(rows) > fm_rows or (
                len(rows) == fm_rows and fresh > fm_fresh
            ):
                fm_rows, fm_loc, fm_fresh = len(rows), key, fresh
        if fm_rows:
            _consider(fm_rows, fm_fresh, fm_loc)

    if best_count:
        return best_count, best_loc
    return 0, ""


def _resolve_rescue_file(locator: str, slug: str) -> str:
    """[wave-40 T9] The evidence locator → the canonical File Master key.

    ``_real_items_evidence`` returns an FM key when the FM won, an absolute
    local path when a workspace/``scrapers`` file won. A local path names a
    file the publish block has just copied to ``scrapers/{slug}/{basename}``,
    so that key is used when the FM has it (checked AFTER publish+prune — a
    key the prune dropped must not become ``job.output_file``); otherwise the
    local path stands (dev bind-mount fallback — the workspace copy is gone
    either way once the rmtree ran).
    """
    if not locator:
        return ""
    normalized = locator.replace("\\", "/")
    if not normalized.startswith("/") and normalized.startswith("scrapers/"):
        return locator  # already an FM key
    if not slug:
        return locator
    try:
        import src.artifacts as artifacts

        key = artifacts.scrapers_key(slug, os.path.basename(normalized))
        if artifacts.exists(key):
            return key
    except Exception as exc:
        logger.warning(
            "Job finalize: rescue file resolution fell back to the local "
            "path %s (%s)", locator, exc,
        )
    return locator


def _promote_rescued_draft(slug: str, job_id: int | None) -> str:
    """[wave-40 T9] Promote a rescued job's draft to production, compile-gated.

    rev-1 of this task promoted the workspace/FM draft unconditionally — that
    would have promoted prod 762's CRASHING draft. Candidates, in order: the
    per-job FM draft ``scrapers/{slug}/jobs/scraper-{job_id}.py`` (the copy
    ``_promote_scraper`` archives for THIS job), its known-good ``-good``
    freeze twin (wave-32 D3), then the local workspace draft. The FIRST
    candidate whose source ``compile(source, name, "exec")`` succeeds AND
    carries no ``draft_call_violation`` (the AST helper-call gate — consulted
    only when ``agents.draft_safety`` imports cleanly; compile() alone catches
    SyntaxError, not the 760/791/762 crash classes) wins and is written to
    ``scrapers/{slug}/scraper.py`` (FM key + best-effort local copy).

    None qualifies → NOTHING is promoted, logged loudly, "" returned: a
    COMPLETED-with-items job whose draft cannot be promoted is honest — the
    invariant that must never break is product_count > 0, not draft presence.

    Returns the production FM key on success, else "". Failure-safe: the
    caller treats this as best-effort and never lets it move the verdict.
    """
    if not slug:
        return ""
    try:
        import src.artifacts as artifacts
    except Exception as exc:
        logger.warning("Job %s: rescue promotion unavailable (%s)", job_id, exc)
        return ""
    try:
        from agents.draft_safety import draft_call_violation, draft_good_key
    except Exception:

        def draft_call_violation(source: str) -> str:  # type: ignore[misc]
            return ""  # gate unavailable → fall open (compile() still applies)

        def draft_good_key(slug_: str, job_id_: object) -> str:  # type: ignore[misc]
            return f"scrapers/{slug_}/jobs/scraper-draft-{job_id_}-good.py"

    from pathlib import Path as _P

    root = _P(getattr(settings, "PROJECT_ROOT", os.getcwd()))
    candidates: list[tuple[str, str]] = []
    if job_id:
        candidates.append(
            (f"scrapers/{slug}/jobs/scraper-{job_id}.py", "fm"))
        candidates.append((draft_good_key(slug, job_id), "fm"))
    candidates.append(
        (str(root / "workspace" / slug / "scraper_draft.py"), "local"))

    for ref, kind in candidates:
        try:
            if kind == "fm":
                source = artifacts.read_text(ref)
            else:
                path = _P(ref)
                source = (
                    path.read_text(encoding="utf-8", errors="replace")
                    if path.is_file() else ""
                )
        except Exception:
            continue
        if not source or not source.strip():
            continue  # an empty source would compile() — it is not a draft
        try:
            compile(source, ref, "exec")
        except Exception as exc:
            logger.warning(
                "Job %s: rescue promotion skipped %s — does not compile (%s)",
                job_id, ref, exc,
            )
            continue
        violation = draft_call_violation(source)
        if violation:
            logger.warning(
                "Job %s: rescue promotion skipped %s — %s",
                job_id, ref, violation.splitlines()[0],
            )
            continue
        prod_key = artifacts.scrapers_key(slug, "scraper.py")
        try:
            artifacts.write(prod_key, source.encode("utf-8"))
        except Exception as exc:
            logger.warning(
                "Job %s: rescue promotion FM write failed for %s — trying the "
                "next candidate (%s)", job_id, prod_key, exc,
            )
            continue
        try:
            local = root / "scrapers" / slug / "scraper.py"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_text(source, encoding="utf-8")
        except OSError as exc:
            logger.warning(
                "Job %s: rescue promotion local copy failed (%s)", job_id, exc
            )
        logger.warning(
            "Job %s: real-items rescue promoted %s → %s (compile-gated)",
            job_id, ref, prod_key,
        )
        return prod_key
    logger.warning(
        "Job %s: real-items rescue promoted NOTHING for site %s — no candidate "
        "draft compiles; the job stays COMPLETED with its items but no "
        "production scraper", job_id, slug,
    )
    return ""


def _publish_analysis_artifacts(job_id: int, site_slug: str, ws) -> None:
    """Copy the analysis artifacts from the LOCAL workspace to the File Master.

    M4 copy-path guard (artifact-corruption plan): the finalize loop previously
    copied raw bytes with no parse check, which is how the corrupt priceline
    ``test_report.json`` reached the FM — and ``setup_workspace`` then faithfully
    re-hydrates those bytes into the NEXT job's workspace, so corruption was
    durable across jobs. Each .json is now validated first (strict, then
    lenient → canonical redump from the PARSED value); unparseable bytes go
    through the in-memory repair; if still bad the copy is SKIPPED with an
    ERROR log rather than propagating corrupt bytes.
    """
    import src.artifacts as artifacts

    try:
        from agents.tools.filesystem_tools import guard_json_bytes
    except Exception as exc:  # pragma: no cover - import env problem
        logger.error("Job %s: guard_json_bytes unavailable: %s", job_id, exc)
        return

    for artifact in [
        "site_analysis.json",
        "navigation_analysis.json",
        "product_analysis.json",
        "scraper_analysis.json",
        "test_report.json",
    ]:
        src = ws / artifact
        if not src.is_file():
            continue
        try:
            _bytes = src.read_bytes()
            guarded, note = guard_json_bytes(_bytes)
            if guarded is None:
                logger.error(
                    "Job %s: %s is corrupt and unrepairable (%s) — SKIPPED, not "
                    "published to the File Master", job_id, artifact, note,
                )
                continue
            if note:
                logger.warning(
                    "Job %s: %s was corrupt — publishing REPAIRED version (%s)",
                    job_id, artifact, note,
                )
            artifacts.write(
                artifacts.scrapers_key(site_slug, "analysis", artifact), guarded
            )
            logger.info("Job %s: preserved %s to analysis/", job_id, artifact)
        except Exception as exc:
            logger.warning(
                "Job %s: preserve %s failed: %s", job_id, artifact, exc
            )

    # [wave-40 T10] Publish the draft to its per-job FM archive key too, so a
    # draft lost from the workspace AFTER this point (prod 807: vanished
    # mid-run) can still be restored by run_execution instead of refusing.
    # Archive key ONLY — promotion to scrapers/{slug}/scraper.py stays the
    # compile-gated _promote_rescued_draft's job.
    draft_src = ws / "scraper_draft.py"
    if draft_src.is_file():
        try:
            artifacts.write(
                artifacts.scrapers_key(
                    site_slug, "jobs", f"scraper-draft-{job_id}.py"
                ),
                draft_src.read_bytes(),
            )
            logger.info("Job %s: preserved scraper_draft.py to jobs/", job_id)
        except Exception as exc:
            logger.warning(
                "Job %s: preserve scraper_draft.py failed: %s", job_id, exc
            )


def _close_open_steps(job: ScrapeJob) -> None:
    """Close steps the graph left open when it finished.

    [wave-30 W30-9] never-run ≠ done: a PENDING step at job end is a phase
    that NEVER STARTED (resume skips, early death, skipped deterministic
    nodes) — it finalizes SKIPPED, not DONE. RUNNING steps keep the existing
    contract (their phase began, so DONE stands).
    """
    try:
        for step_obj in job.steps.filter(status=Step.STATUS_PENDING):
            step_obj.status = Step.STATUS_SKIPPED
            step_obj.completed_at = timezone.now()
            step_obj.save()
        for step_obj in job.steps.filter(status=Step.STATUS_RUNNING):
            step_obj.status = Step.STATUS_DONE
            step_obj.completed_at = timezone.now()
            step_obj.save()
    except Exception as exc:
        logger.warning("Failed to close steps for job %d: %s", job.id, exc)


def _maybe_delete_workspace(job: ScrapeJob, ws) -> str:
    """[wave-40 T11] Finalize's workspace disposal, behind the liveness guard.

    Replaces the raw ``shutil.rmtree`` that prod 765 (nike.in) and 807
    (papier) ran while a zombie generation or a same-slug sibling still
    needed the directory. Order:

    1. ``clear_own`` — this generation's walk is finished (finalize is
       post-graph); drop its own token so the job cannot block itself. The
       token comes from the ContextVar ``_invocation_scope`` set at task start,
       so an ABANDONED generation sharing this ``(slug, job_id)`` is NOT
       cleared and keeps blocking.
    2. ``delete_blocked_reason`` — `_`-namespace refusal + registry liveness +
       the slug-scoped DB sibling check (what the old URL-scoped
       ``exclude(pk=job.id)`` filter should have been).
    3. Blocked → tombstone (same-filesystem rename into
       ``workspace/_trash/{slug}-{job_id}-{ns}/``, no data loss — the zombie's
       ``os.makedirs`` then recreates a fresh empty workspace harmlessly).
       Unblocked → delete, unless ``FINALIZE_WORKSPACE_DELETE=0`` forces the
       tombstone everywhere (there is no old-behaviour mode; rollback = revert).

    Returns ``"deleted"``, ``"tombstoned"`` or ``"kept"`` (blocked but the
    rename failed, or there was nothing to dispose of).
    """
    slug = _generate_slug(job.url or "") or os.path.basename(str(ws).rstrip(os.sep))
    invocation_registry.clear_own(
        slug, job.id, invocation_registry.current_token()
    )
    blocked = invocation_registry.delete_blocked_reason(slug, exclude_job_id=job.id)
    if not blocked and os.environ.get("FINALIZE_WORKSPACE_DELETE", "1") == "0":
        blocked = "FINALIZE_WORKSPACE_DELETE=0 (always tombstone)"
    if blocked:
        logger.warning(
            "Job %d: NOT deleting workspace/%s — %s", job.id, slug, blocked
        )
        if invocation_registry.tombstone_into_trash(ws, slug, job.id):
            return "tombstoned"
        return "kept"
    import shutil

    shutil.rmtree(ws, ignore_errors=True)
    return "deleted"


def _finalize_job(job: ScrapeJob) -> None:
    """Read the final graph checkpoint and persist results to the job.

    Extracts ``platform``, ``scraping_method``, ``product_count``,
    ``output_file``, ``site_name``, ``site_slug``, and ``error_message``
    from the graph state.  Closes any still-running Step rows and sets
    the job to COMPLETED or FAILED.

    Skipped entirely for captcha_blocked and akamai_blocked jobs (already
    finalized in check_accessibility) and for browser_unavailable jobs
    [wave-16 B3] — already parked by the park node; _finalize_job's
    COMPLETED/FAILED ladder must not overwrite a resumable park.

    [wave-40 T9] The finalize rescue: BEFORE the publish block (whose rmtree
    would erase the workspace evidence) the job's real-items evidence is read
    (`_real_items_evidence`); when the verdict is a FAILED/zero and the
    evidence proves at least `_rescue_min_count` good rows for THIS job, the
    ladder upgrades to COMPLETED, credits the evidence count, repoints
    output_file at the winning File Master key (the existing rule then
    scrubs the stale failure note) and promotes the draft compile-gated
    (`_promote_rescued_draft`). [wave-55 C4] Two honesty rails on that arm:
    it only fires when the state carries an `execution_status` AND the
    `execution` Step actually started (graph.py's fast-fail arms write a
    FAILED verdict with `goto="cleanup"` and no execution behind it — the
    DB, not the state string, decides whether a production window exists),
    and the COMPLETED `product_count` is re-read from the file `output_file`
    points at after the schema prune, so the count and the artifact can never
    disagree again. HONEST LIMITS (identical to
    `finalize_from_artifacts`, wave-37 W37-3a): `store_job_listings` and
    `nav_skill_review` do not re-run on a rescued finalize, and attribution
    is job-scoped, not output-to-sha.
    """
    job.refresh_from_db()
    if job.status in (
        ScrapeJob.STATUS_CAPTCHA_BLOCKED,
        ScrapeJob.STATUS_AKAMAI_BLOCKED,
        ScrapeJob.STATUS_BROWSER_UNAVAILABLE,
        # [wave-53 candidate 10] A parked row is resumable work, not a
        # terminal outcome — the provider-park resumer owns it.
        ScrapeJob.STATUS_PROVIDER_DEAD,
        # [wave-67 Q4] Admission-parked rows are the wall re-probe beat's
        # work — they never entered the graph and must never finalize here.
        ScrapeJob.STATUS_PARKED,
    ):
        logger.info("Job %d: %s, skipping _finalize_job", job.id, job.status)
        return
    service = LangGraphService()
    graph = service.build_graph()
    config = service.get_config(job.id)

    final_state: dict[str, Any] = {}
    try:
        snapshot = graph.get_state(config)
        final_state = snapshot.values  # type: ignore[assignment]
    except Exception as exc:
        # F4/M5: a dead connection here previously fell through with
        # final_state={} → the status ladder landed on COMPLETED and the Site
        # flipped complete (silent success on an unreadable checkpoint). The
        # checkpointer owns a dedicated psycopg pool (min_size=0) — one retry
        # after recycling the ORM connections genuinely heals it.
        logger.warning("get_state failed for job %d (%s) — retrying once", job.id, exc)
        try:
            from django.db import close_old_connections

            close_old_connections()
        except Exception:
            pass
        try:
            snapshot = graph.get_state(config)
            final_state = snapshot.values  # type: ignore[assignment]
        except Exception as exc2:
            logger.error(
                "get_state failed twice for job %d — marking FAILED: %s", job.id, exc2
            )
            job.status = ScrapeJob.STATUS_FAILED
            job.error_message = f"finalizer could not read graph state: {exc2}"[:2000]
            job.completed_at = timezone.now()
            try:
                job.save(update_fields=["status", "error_message", "completed_at"])
                _publish_job_status(job.id, ScrapeJob.STATUS_FAILED)
            except Exception:
                pass
            return

    # ── Pull fields from graph state ────────────────────────────────────
    site_slug = final_state.get("site_slug", "")
    job.platform = final_state.get("platform", job.platform)
    job.scraping_method = final_state.get("scraping_method", job.scraping_method)
    job.product_count = final_state.get("product_count", job.product_count)
    job.output_file = final_state.get("output_file", job.output_file)
    # Per-job scraper/dagster attribution (set by _invoke_cleanup /
    # _invoke_dagster_converter). Each job remembers its own generated files.
    if final_state.get("scraper_path"):
        job.scraper_file = final_state.get("scraper_path")
    if final_state.get("dagster_path"):
        job.dagster_file = final_state.get("dagster_path")
    job.site_name = final_state.get("site_name", job.site_name)
    job.site_folder = f"scrapers/{site_slug}" if site_slug else job.site_folder
    job.error_message = final_state.get("error_message", job.error_message)
    # [wave-72] belt-and-braces copy of the declared-unavailable flag (the
    # tester node already ORM-stamped it at declaration time; this covers a
    # declaration landing after that stamp, e.g. a second window).
    job.fields_unavailable = list(final_state.get("fields_unavailable") or [])

    # ── Ground-truth override from the LOCAL workspace output (Phase 4 wrote it
    #    there). The output is published to the File Master (and job.output_file
    #    repointed to its key) by the publish block below.
    if job.output_file:
        try:
            import pathlib

            p = pathlib.Path(job.output_file)
            out_data = None
            if p.is_file():
                with open(p, encoding="utf-8") as fh:
                    out_data = json.load(fh)
            if out_data:
                # T0.5/H1: two templates emitted `site` as a bare host string —
                # `.get` on it AttributeError'd and the bare except below
                # discarded EVERY ground-truth override (count/name/platform/
                # method). Normalize any shape; platform falls back to the
                # site_analysis verdict (never to product_analysis — no such key).
                from src.output_site import ground_truth_platform, normalize_site_block

                _fallback_platform = ground_truth_platform(
                    final_state.get("site_analysis") or {}
                )
                site_block = normalize_site_block(
                    out_data.get("site"), fallback_platform=_fallback_platform
                )
                if site_block.get("platform"):
                    job.platform = site_block["platform"]
                if site_block.get("scraping_method") and not job.scraping_method:
                    job.scraping_method = site_block["scraping_method"]
                # count items across content types (products/jobs/articles/...)
                items = []
                for _ck in ("products", "jobs", "articles", "results", "items", "threads", "pages"):
                    _v = out_data.get(_ck)
                    if isinstance(_v, list) and _v:
                        items = _v
                        break
                if items:
                    job.product_count = _override_count_items(items)
                    # [wave-48 T6 → wave-48b] Scope-shortfall marker (job 1082
                    # class): asked firstn/N, shipped fewer — surface the gap
                    # on the job record. Unconditional (wave-45b: the merge is
                    # the switch); the retry seed strips ONLY these rows
                    # (line-scoped, the [FIELD-MAP] audit rows keep flowing).
                    _ss_row = _scope_shortfall_row(
                        job.scope, job.scope_value, job.product_count
                    )
                    if _ss_row and "[SCOPE-SHORTFALL]" not in (job.notes or ""):
                        job.notes = (job.notes or "") + f"\n{_ss_row}"
                        job.save(update_fields=["notes"])
                if site_block.get("name"):
                    job.site_name = site_block["name"]
                logger.info(
                    "Job %d: ground-truth from output — platform=%s, method=%s, products=%d",
                    job.id,
                    job.platform,
                    job.scraping_method,
                    job.product_count,
                )
        except Exception as exc:
            logger.warning(
                "Job %d: could not read output file for overrides: %s", job.id, exc
            )

    # ── [wave-40 T9] Real-items evidence — BEFORE the publish block. ──────
    # The workspace output mtimes are live evidence and the publish block
    # rmtree's the directory, so the evidence pass must see them first.
    # ``site_slug`` normally rides in the state; a checkpoint without one (a
    # crashed attempt can die before the state update) falls back to the slug
    # the rest of tasks.py derives from the job URL. Never raises: the helper
    # degrades to (0, "") on every read problem, and the guard below makes
    # sure even an unexpected error cannot fail the finalize.
    rescue_count, rescue_locator = 0, ""
    evidence_slug = site_slug or _generate_slug(job.url or "")
    if evidence_slug:
        try:
            rescue_count, rescue_locator = _real_items_evidence(
                evidence_slug, job, final_state
            )
        except Exception as exc:
            logger.warning(
                "Job %d: real-items evidence unavailable (%s) — no rescue",
                job.id, exc,
            )

    # ── Publish outputs + analysis to the File Master; repoint job.output_file ──
    if site_slug:
        try:
            from pathlib import Path as _P

            import src.artifacts as artifacts

            ws = _P(settings.PROJECT_ROOT) / "workspace" / site_slug
            _matched_key = None
            if ws.is_dir():
                # outputs → FM
                for f in ws.glob("output_*.json"):
                    _key = artifacts.scrapers_key(site_slug, f.name)
                    try:
                        artifacts.write(_key, f.read_bytes())
                        logger.info(
                            "Job %d: preserved %s to scrapers/%s/",
                            job.id, f.name, site_slug,
                        )
                    except Exception as exc:
                        logger.warning("Job %d: preserve output %s failed: %s", job.id, f.name, exc)
                    if job.output_file and _P(job.output_file).name == f.name:
                        _matched_key = _key
                # analysis → FM (M4: validated — corruption never reaches the FM)
                _publish_analysis_artifacts(job.id, site_slug, ws)
                # [wave-40 T11] The disposal is guarded: never delete a
                # workspace a live/abandoned walk or a same-slug sibling still
                # needs — tombstone it instead (rename into workspace/_trash/,
                # no data loss). The old guard here was URL-scoped, slug-blind
                # and self-excluding (prod 765/807).
                _verdict = _maybe_delete_workspace(job, ws)
                logger.info(
                    "Job %d: workspace/%s %s", job.id, site_slug, _verdict
                )
            if _matched_key:
                job.output_file = _matched_key
        except Exception as exc:
            logger.warning("Job %d: workspace publish failed: %s", job.id, exc)

    # ── Prune old outputs in the File Master (keep newest 5 per site) ──
    # [wave-55 H5] Bounded: never the job's own file, never a file a live or
    # recently-terminal sibling still points at, never inside the kept era.
    _prune_fm_outputs(job, site_slug)

    # ── Guard production input_urls.json against silent shrinkage ───────
    # A job's workspace input_urls.json can be a subset (e.g. a sample/manual
    # run), and the cleanup agent may copy it over the production file —
    # silently shrinking the canonical URL list.  If the Site model carries
    # MORE URLs than the production file, re-derive the file from the Site
    # (source of truth).  Never wipes a larger file; no-op for navigation
    # jobs whose Site has no input_urls.  Generic. [data integrity]
    if site_slug:
        try:
            import src.artifacts as artifacts
            from scraper.models import Site as _Site

            _site = _Site.objects.filter(slug=site_slug).first()
            if _site and _site.input_urls:
                _iu_key = artifacts.scrapers_key(site_slug, "input_urls.json")
                _existing = []
                if artifacts.exists(_iu_key):
                    try:
                        _existing = (
                            artifacts.read_json(_iu_key) or {}
                        ).get("urls", []) or []
                    except Exception:
                        _existing = []
                if len(_site.input_urls) > len(_existing):
                    artifacts.write_json(_iu_key, {"urls": _site.input_urls})
                    logger.info(
                        "Job %d: re-synced input_urls.json from Site "
                        "(%d → %d URLs, was shrunk)",
                        job.id, len(_existing), len(_site.input_urls),
                    )
        except Exception as exc:
            logger.warning("Job %d: input_urls re-sync guard failed: %s", job.id, exc)

    # ── Determine final status ──────────────────────────────────────────
    # The decision lives in _final_status_ladder (pure, tested); this site
    # keeps only the side effects (writes, logs). [wave-19 T1.5]
    # [wave-40 T9] The evidence locator is resolved to its File Master key
    # HERE — after publish+prune — so the key handed to the ladder (and to
    # job.output_file on a rescue) is one the FM actually still holds.
    rescue_file = _resolve_rescue_file(rescue_locator, evidence_slug)
    # [wave-55 C4] DB truth, not the prompt-authored state string: graph.py
    # writes `execution_status: "FAILED"` from several fast-fail arms (writer
    # timeout, tester wall-clock death, discovery auth wall, …) with
    # `goto="cleanup"` and no execution Step behind it. No Step start = no
    # production window, so the test phase's rows are not production output.
    _execution_ran = _execution_started_epoch(job) is not None
    # [wave-93 F1] the run's own ban-abort evidence, read ONCE and shared by
    # the ladder arm (rows>0 → COMPLETED) and the [F7] flag stamp below.
    _ba_partial = _output_banned_abort(job.output_file or "")
    _status, _diag = _final_status_ladder(
        final_state,
        already_terminal=job.status in (
            ScrapeJob.STATUS_CAPTCHA_BLOCKED,
            ScrapeJob.STATUS_AKAMAI_BLOCKED,
            ScrapeJob.STATUS_CANCELLED,  # M3: a view-level cancel must not be resurrected
        ),
        was_cancelled=_finalize_was_cancelled(final_state),
        error_message=job.error_message or "",
        output_file=job.output_file or "",
        diagnose_no_execution=lambda: _diagnose_no_execution(site_slug, job.id),
        rescue_count=rescue_count,
        rescue_file=rescue_file,
        execution_started=_execution_ran,
        banned_abort=_ba_partial,
    )
    if _ba_partial is not None and _status and _status != job.status:
        # [wave-93 F7] structured partial-harvest flag — both ladder branches
        # (COMPLETED-with-rows and FAILED-zero-rows) carry it. [wave-93 R-N8]
        # gated on the ladder actually TRANSITIONING the job this finalize:
        # ``_status`` falsy = already-terminal passthrough, ``_status ==
        # job.status`` = re-touched terminal row — neither grew a flag today,
        # and stamping one on a row that did not transition would attach the
        # previous run's partial-harvest record to a finalize that decided
        # nothing.
        _apply_banned_abort_flag(job, _ba_partial)
    if _status:
        job.status = _status
    if _diag:
        if not job.error_message:
            job.error_message = _diag[:2000]
        logger.warning(
            "Job %d: finalised %s at finalize ladder: %s", job.id, _status, _diag,
        )
    if _status == ScrapeJob.STATUS_CANCELLED:
        logger.info("Job %d: finalised as CANCELLED (user cancelled)", job.id)
    if _status == ScrapeJob.STATUS_COMPLETED and job.error_message:
        if BAN_ABORT_SENTINEL in job.error_message:
            # [wave-93 R-N7] scrub exemption: the sentinel is the DURABLE
            # partial-harvest diagnostic — the F1 zero-rows FAILED->… path
            # and the operator both read it as the WHY on a trip that banked
            # rows and completed. A COMPLETED+sentinel row is honest
            # (rows_banked flag rides alongside); a wave-19 stale note is
            # not and still scrubs below.
            logger.info(
                "Job %d: keeping ban-abort sentinel at COMPLETED finalize: %r",
                job.id, (job.error_message or "")[:120],
            )
        else:
            # [wave-19 T1.5] The stale interrupt-era note loses to a productive
            # execution — scrub it so the record doesn't read COMPLETED+error.
            logger.info(
                "Job %d: clearing stale error_message at COMPLETED finalize: %r",
                job.id, (job.error_message or "")[:120],
            )
            job.error_message = ""

    # ── [wave-55 GAP-3] The dead-site verdict reaches the row ───────────
    # The router's dead-store arm logs a celery ERROR and a [CASCADE] row, then
    # terminates honestly — and the ladder above stamps the generic
    # "Execution produced 0 items" / "Pipeline never executed". The verdict the
    # tester proved (prod 1205: DEAD_STORE_SUNSET over 3 access paths) was only
    # honest in a log file; prefix it so the operator and the retry UI read WHY
    # nothing came back. Keyed on FAILED: a COMPLETED row's real items already
    # outranked the dead claim, and a CANCELLED row's verdict is the user's,
    # not the site's.
    if job.status == ScrapeJob.STATUS_FAILED:
        try:
            from agents.nodes.route_after_testing import _dead_store_evidence

            _dead = _dead_store_evidence(final_state.get("test_report"))
        except Exception as exc:
            logger.debug("Job %d: dead-site stamp unavailable: %s", job.id, exc)
            _dead = ""
        if _dead:
            _report_dead = final_state.get("test_report") or {}
            _dsa = _report_dead.get("dead_site_assessment")
            _summary = (
                str(_dsa.get("summary") or "").strip()
                if isinstance(_dsa, dict) else ""
            )
            _stamp = f"[DEAD-SITE {_dead}] {_summary[:160]}".rstrip()
            job.error_message = f"{_stamp} {job.error_message or ''}".strip()
            logger.warning("Job %d: %s", job.id, _stamp)

    # ── [wave-40 T9] Rescue side effects. ────────────────────────────────
    # `_rescue_fires` is the single statement of the binding invariant; this
    # block re-checks it only because the ladder returns just (status, diag).
    # A rescue COMPLETED credits the EVIDENCE count and repoints output_file
    # at the file that carried it — a productive run (state claims items) is
    # never clobbered. was_cancelled is implied: a cancelled job can never
    # reach _status == COMPLETED here. The stale-error scrub above already
    # cleared the failure note.
    if _status == ScrapeJob.STATUS_COMPLETED and _rescue_fires(
        final_state, rescue_count, rescue_file,
        execution_started=_execution_ran,
    ):
        job.product_count = rescue_count
        job.output_file = rescue_file
        logger.warning(
            "Job %d: real-items rescue — %d good row(s) in %s outrank the "
            "failure verdict; COMPLETED with product_count=%d",
            job.id, rescue_count, rescue_file, rescue_count,
        )
        # [wave-50 T4] The rescue arm completes short-shipped jobs silently —
        # [SCOPE-SHORTFALL] was wired only at the ground-truth override arm
        # (wave-48 T6). A rescue COMPLETED owes the same honesty (476: asked
        # 5, rescued 2, unmarked).
        try:
            _ss_row = _scope_shortfall_row(
                job.scope, job.scope_value, rescue_count)
            if _ss_row and "[SCOPE-SHORTFALL]" not in (job.notes or ""):
                job.notes = (job.notes or "") + f"\n{_ss_row}"
                job.save(update_fields=["notes"])
        except Exception as exc:
            logger.warning("Job %d: rescue shortfall marker failed: %s",
                           job.id, exc)
        try:
            _promote_rescued_draft(evidence_slug, job.id)
        except Exception as exc:
            # Best-effort by contract: the verdict is already COMPLETED with
            # items — a promotion accident must not move it.
            logger.warning(
                "Job %d: rescue draft promotion failed: %s", job.id, exc
            )

    # ── Enforce the requested schema (prune output + resolve for DB persist) ──
    # target_fields is authoritative; falls back to the Site's stored DB schema
    # (so re-runs of a schema'd site stay pruned). None → no schema → no prune.
    # [wave-36 §1a] A persisted field_mapping blob is MORE authoritative than
    # raw target_fields: record keys are renamed raw→resolved FIRST (the 658
    # name-loss fix), then pruning uses the resolved names — the ONE
    # resolved-only consumer (post-rename, safe). No blob → identity path,
    # byte-identical to today.
    _schema_fields: list[str] = []
    _allowed_fields: set[str] | None = None
    if job.status == ScrapeJob.STATUS_COMPLETED:
        try:
            from scraper.site_match import find_site
            from src.content_types import (
                BOOKKEEPING_FIELDS,
                resolve_allowed_fields,
                schema_field_names,
            )
            from src.field_mapping import resolved_fields_from_mapping

            # [wave-76 G1] find_site: a drifted-URL re-run must keep pruning
            # against the Site row's stored DB schema (URL-exact missed →
            # no schema → no prune → un-pruned output on a schema'd site).
            _site_for_schema = find_site(job.url)
            _db_os = (
                (_site_for_schema.output_schema or {})
                if _site_for_schema
                else (final_state.get("output_schema") or {})
            )
            _mapping_blob = (
                job.field_mapping
                if isinstance(getattr(job, "field_mapping", None), dict)
                else None
            )
            _resolved = resolved_fields_from_mapping(_mapping_blob)
            if _resolved:
                _schema_fields = _resolved
                _allowed_fields = set(_resolved) | set(BOOKKEEPING_FIELDS)
                if job.output_file:
                    _rename_output_keys(job.output_file, _mapping_blob)
            else:
                _schema_fields = schema_field_names(job.target_fields or [], _db_os)
                _allowed_fields = resolve_allowed_fields(job.target_fields or [], _db_os)
        except Exception as exc:
            logger.warning("Job %d: schema resolve failed: %s", job.id, exc)

    # [wave-73] The bar reads the job's own schema: keys resolved from the
    # shipped schema + the content analyzer's field map, falling back to the
    # literal title/price reading when nothing resolves (canonical mode —
    # every existing verdict keeps its shape).
    _bar_keys = None
    if job.status == ScrapeJob.STATUS_COMPLETED:
        try:
            _bar_keys = _schema_bar_keys(
                _schema_fields if _schema_fields else _job_declared_fields(job),
                final_state.get("content_analysis") or None,
            )
        except Exception as exc:
            logger.warning("Job %d: bar key resolve failed: %s", job.id, exc)
            _bar_keys = None

    # Deterministic prune — the guarantee that the output matches the schema,
    # regardless of what the agents extracted. Pass the nested tree (if any) for
    # recursive inner-pruning of objects/arrays.
    if _allowed_fields and job.output_file:
        try:
            _nested = final_state.get("nested_schema") or None
            # W27-5: the user's chip order (target_fields) becomes the record
            # key order; bookkeeping keys append after.
            _prune_output_to_schema(
                job.output_file, _allowed_fields, _nested,
                order=_schema_fields or None,
            )
        except Exception as exc:
            logger.warning("Job %d: schema prune failed: %s", job.id, exc)

    # ── [wave-55 R6b] Finalize data gates: M3 string prices, M13 the price ──
    # floor, M15 variant collapse. After the prune (the gated rows ARE the
    # shipped bytes — the count below and the MISSING-CORE stamp read the same
    # artifact) and before the count, so a dropped row is a dropped credit.
    # The COMPLETED bar rides the same pass: zero rows that carry a real title
    # + numeric price is an honest FAIL, never a COMPLETED pc=0 (wave-18). One
    # carve-out, deliberate: a uniform price wall is the MISSING-CORE stamp's
    # verdict and census OQ13(b) leaves it to the owner — the bar does not
    # re-judge it.
    _gate_notes: list[str] = []
    _bar_forced_failed = False
    if job.status == ScrapeJob.STATUS_COMPLETED and job.output_file:
        try:
            _gated, _gate_notes, _pre = _apply_finalize_row_gates(
                job, job.output_file)
        except Exception as exc:
            logger.warning("Job %d: finalize row gates failed: %s", job.id, exc)
            _gated, _gate_notes, _pre = None, [], 0
        _bar = _completed_bar_reason(
            _gated, _pre, page_type=job.page_type, bar_keys=_bar_keys)
        if _bar:
            logger.warning("Job %d: %s — COMPLETED → FAILED", job.id, _bar)
            # [wave-74 T4, job 1850] The bar failed the FINAL output — but the
            # tester's own published rows may clear the same bar. One bounded
            # re-run before the honest FAILED stamp; True = adopted, the
            # COMPLETED verdict stands on the re-run output.
            if _try_finalize_rearm(job, final_state, config, _bar_keys, _bar):
                pass  # adopted: the re-run cleared the bar, keep COMPLETED
            else:
                job.status = ScrapeJob.STATUS_FAILED
                job.product_count = 0
                _bar_forced_failed = True
                job.error_message = f"{_bar} {job.error_message or ''}".strip()

    if _gate_notes:
        # Disclosure rows land on any final status — a FAILED row owes the
        # operator the same "4 rows were dropped" record a COMPLETED one does.
        # [round-10 GAP-4] And on the surface the operator actually reads:
        # nothing renders `notes`, while job_detail.html prints error_message
        # (the Data caveat panel on a COMPLETED row, the red Error panel
        # otherwise). The wave-19 T1.5 scrub above runs BEFORE this block, so
        # nothing clears it.
        job.notes = ((job.notes or "") + "\n" + "\n".join(_gate_notes)).strip()
        job.error_message = (
            (job.error_message or "") + "\n" + "\n".join(_gate_notes)).strip()
        job.save(update_fields=["notes", "error_message"])
        logger.warning("Job %d: %s", job.id, " | ".join(_gate_notes))

    # ── [wave-55 C4] The COMPLETED count is the output file's own row count ──
    # Three arms write product_count on the way here — the state's claim, the
    # ground-truth override, the rescue evidence — and prod 966/879 shipped
    # counts that disagreed with the bytes `output_file` names. Read the file
    # the job now points at (post-prune, so the count describes the final
    # bytes) and let ITS row count stand. A read that yields nothing keeps the
    # credited count: never zero a COMPLETED job, never invent evidence.
    if job.status == ScrapeJob.STATUS_COMPLETED and job.output_file:
        try:
            _file_rows = _output_file_product_count(job.output_file)
        except Exception as exc:
            logger.warning("Job %d: output row count failed: %s", job.id, exc)
            _file_rows = 0
        if _file_rows and _file_rows != job.product_count:
            logger.warning(
                "Job %d: product_count %s → %d — the row count of %s",
                job.id, job.product_count, _file_rows, job.output_file,
            )
            job.product_count = _file_rows
            # [wave-55 C4] The [SCOPE-SHORTFALL] rows the override and rescue
            # arms wrote cite PRE-correction counts — a rescue crediting 5
            # (dead row included) left "asked 6, shipped 5" on a row whose
            # product_count this block just set to 4. Re-derive from the
            # corrected count and swap the marker line in place.
            try:
                _ss_row = _scope_shortfall_row(
                    job.scope, job.scope_value, job.product_count)
                _kept = [ln for ln in (job.notes or "").splitlines()
                         if not ln.startswith("[SCOPE-SHORTFALL]")]
                if _ss_row:
                    _kept.append(_ss_row)
                _notes = "\n".join(_kept)
                if _notes != (job.notes or ""):
                    job.notes = _notes
                    job.save(update_fields=["notes"])
            except Exception as exc:
                logger.warning(
                    "Job %d: shortfall note rewrite failed: %s", job.id, exc)

    # ── [wave-58 3a] A FAILED count describes the same final bytes ──────────
    # The COMPLETED arm above is the only place the file's own row count won —
    # a FAILED row kept whatever the state claim / override / rescue last
    # credited, so a FAILED row could say pc=1 over a 5-row artifact (the
    # ground-truth override only follows a LOCAL path) or pc=3 over a
    # readable artifact that demonstrably holds nothing. Same rule, both
    # directions, FAILED only: the COMPLETED semantics (truthy correction,
    # never zero on a 0 read) are triple-pinned and stay byte-identical.
    # NOT for a bar-forced FAILED: that pc=0 is GOOD-rows truth (the bar
    # adjudicated the artifact's raw rows as junk) — re-reading the same file
    # for raw rows would re-credit exactly what the bar refused.
    if job.status == ScrapeJob.STATUS_FAILED and not _bar_forced_failed:
        _reconcile_failed_product_count(job)

    # ── [wave-55 GAP-1] A COMPLETED row whose core column is null says so ──
    # Read AFTER the schema prune, so the stamp describes the shipped bytes.
    # Written into error_message deliberately after the wave-19 stale-error
    # scrub above: this is not interrupt-era residue, it is the reason the run
    # shipped a core column empty (audit 1219), and the row is the surface the
    # operator and the retry UI read.
    if job.status == ScrapeJob.STATUS_COMPLETED and job.output_file:
        try:
            _mc = _missing_core_stamp(job, _schema_fields or None)
        except Exception as exc:
            logger.warning("Job %d: missing-core stamp failed: %s", job.id, exc)
            _mc = ""
        if _mc:
            job.error_message = f"{job.error_message or ''}\n{_mc}".strip()
            logger.warning("Job %d: %s", job.id, _mc)

    # Partner API (fold M10): build the byte page-index AFTER the schema
    # prune (which rewrites the FM artifact — the index must describe the
    # FINAL bytes, or page reads slice stale offsets) and emit the output
    # artifact event. Reads the FM copy; the workspace is already gone.
    if job.created_via == "api" and job.output_file:
        try:
            from scraper.api.output_index import finalize_output_index

            finalize_output_index(job)
        except Exception as exc:
            logger.warning("Job %d: output index hook: %s", job.id, exc)

    # ── [wave-30] Close lingering steps — the shared closer, called from
    #    the finalize body (the lane executors get the same close from the
    #    tail's default arm).
    _close_open_steps(job)
    # ── [wave-79 A8] The finalize tail (Site ground truth + honest count +
    #    terminal stamp + publish) is SHARED with the lane executors now —
    #    one helper, not a copy-paste.
    _finalize_job_tail(
        job,
        site_slug=site_slug,
        schema_fields=_schema_fields or None,
        started_at=job.started_at,
        close_steps=False,
    )


def _finalize_job_tail(
    job: ScrapeJob, *, site_slug: str, schema_fields=None,
    product_count=None, started_at=None, close_steps: bool = True,
) -> None:
    """[wave-79 A8] The shared finalize tail — consumed by ``_finalize_job``
    AND both lane executors (``_run_project_only_job`` / `_run_reextract_job`).

    Contract: conditional writes only — a terminal verdict (FAILED /
    CANCELLED / COMPLETED / blocked) that already landed on the row is never
    resurrected (the wave-55 H2 discipline applied to lanes); ``started_at``
    is stamped when still None (A9); the Site ground-truth block (status
    flip + output_schema persist + fields_extracted union), the honest file
    row count, ``completed_at``, the status publish and ``_close_open_steps``
    all run exactly as the graph path's finalize does.
    """
    _mem_status = job.status or ""
    try:
        job.refresh_from_db(fields=["status", "started_at"])
    except Exception:
        pass
    if job.status in _TERMINAL_JOB_STATUSES and job.status != _mem_status:
        # A terminal verdict landed behind the caller's back — it wins.
        if close_steps:
            _close_open_steps(job)
        return
    # The refresh is for the cancel race ONLY — the caller's verdict
    # (in-memory status) stays authoritative for a non-terminal row.
    job.status = _mem_status or job.status
    if started_at:
        job.started_at = started_at
    elif not job.started_at:
        job.started_at = timezone.now()

    # ── Honest count: the COMPLETED count is the output file's own row
    #    count (the graph path's correction already ran inside
    #    _finalize_job, so this arm is a no-op there; the lane executors
    #    pass theirs or rely on this read).
    if product_count is None and job.status == ScrapeJob.STATUS_COMPLETED and job.output_file:
        try:
            _read_count = _output_file_product_count(job.output_file)
        except Exception as exc:
            logger.warning("Job %d: output row count failed: %s", job.id, exc)
            _read_count = 0
        # [wave-55 C4 discipline, restored] _output_file_product_count returns
        # 0 for BOTH "unreadable" and "readable, zero rows" — its contract
        # says the caller keeps the credited count on a 0. The A8 tail
        # extraction lost that guard (the `is not None` check below let a 0
        # read zero a COMPLETED job) — regression caught by
        # test_wave55_rescue_provenance on the post-W84 full gate.
        if _read_count:
            product_count = _read_count
    if product_count is not None:
        job.product_count = product_count

    _now = timezone.now()
    job.completed_at = _now

    # ── Update Site model with ground truth ───────────────────────────
    if site_slug:
        try:
            from scraper.site_match import find_site

            # [wave-76 G1] find_site: the finalize ground-truth Site update
            # must land on the drifted-URL run's actual Site row (URL-exact
            # missed → the row kept stale status/product_count/last_scraped).
            db_site = find_site(job.url)
            if db_site:
                db_site.platform = job.platform or db_site.platform
                db_site.scraping_method = job.scraping_method or db_site.scraping_method
                db_site.product_count = job.product_count
                if job.status == ScrapeJob.STATUS_COMPLETED:
                    db_site.status = "complete"
                elif job.status == ScrapeJob.STATUS_CANCELLED:
                    # F3: a cancel is a user decision, not a site failure —
                    # leave in_progress so _do_schedule_next_site (which only
                    # picks new/failed) can't auto-resurrect the cancellation.
                    db_site.status = "in_progress"
                else:
                    db_site.status = "failed"
                db_site.last_scraped_at = timezone.now()
                if job.site_name:
                    db_site.name = job.site_name

                import src.artifacts as artifacts
                _prod_key = artifacts.scrapers_key(site_slug, "scraper.py")
                if artifacts.exists(_prod_key):
                    db_site.has_scraper = True
                    db_site.default_scraper_path = _prod_key  # store the KEY

                # Persist the resolved schema to the DB (revives Site.output_schema
                # as the integration point the older framework + future re-runs read).
                if job.status == ScrapeJob.STATUS_COMPLETED and schema_fields:
                    try:
                        from src.content_types import (
                            get_content_type,
                            get_output_key_label,
                            merge_field_notes,
                        )

                        _ct = get_content_type(job.page_type)
                        _out_key, _ = get_output_key_label(job.page_type)
                        # W27-4: per-field instructions ride into the stored
                        # schema so re-runs (and check-site readers) keep them.
                        db_site.output_schema = {
                            "output_key": _out_key,
                            "content_type": (_ct.name if _ct else ""),
                            "fields": merge_field_notes(
                                schema_fields, getattr(job, "field_notes", None) or {}
                            ),
                        }
                    except Exception as exc:
                        logger.warning("Job %d: Site.output_schema persist failed: %s", job.id, exc)

                # Accumulate actual extracted fields across ALL runs (grows
                # Site.fields_extracted with each completed job's output record
                # keys — the union that check-site reads for historical lookup).
                try:
                    import src.artifacts as artifacts
                    _out = None
                    if job.output_file:
                        try:
                            _out = artifacts.read_json(job.output_file)
                        except Exception:
                            _out = None
                    if _out:
                        for _ck in ("products", "jobs", "articles", "results", "items", "threads", "pages"):
                            _items = _out.get(_ck)
                            if isinstance(_items, list) and _items and isinstance(_items[0], dict):
                                _existing = set(db_site.fields_extracted or [])
                                db_site.fields_extracted = sorted(
                                    _existing | set(_items[0].keys())
                                )
                                logger.info(
                                    "Job %d: accumulated %d fields into Site.fields_extracted (total %d)",
                                    job.id, len(_items[0]), len(db_site.fields_extracted),
                                )
                                break
                except Exception:
                    pass

                db_site.save()
                logger.info(
                    "Job %d: updated Site (method=%s, products=%d, has_scraper=%s)",
                    job.id,
                    job.scraping_method,
                    job.product_count,
                    db_site.has_scraper,
                )
        except Exception as exc:
            logger.warning("Job %d: Site update failed: %s", job.id, exc)

    # ── [wave-55 H2, applied to lanes] Conditional terminal write: only a
    #    row that is NOT already terminal (or that carries THIS verdict)
    #    may be stamped — a verdict that landed between the ladder and this
    #    write stands.
    stamped = (
        ScrapeJob.objects.filter(pk=job.pk)
        .exclude(status__in=_TERMINAL_JOB_STATUSES - {job.status})
        .update(
            status=job.status,
            started_at=job.started_at,
            completed_at=_now,
            product_count=job.product_count,
            output_file=job.output_file,
            site_name=job.site_name,
            platform=job.platform,
            scraping_method=job.scraping_method,
            site_folder=job.site_folder,
            error_message=job.error_message,
            fields_unavailable=job.fields_unavailable,
            # [wave-80 A12] the lane-2 executor stamps the projected superset
            # (graph-path rows carry the same value — same-value write).
            field_mapping=job.field_mapping,
        )
    )
    if not stamped:
        return
    _publish_job_status(job.id, job.status)
    # ── Close any running or pending steps (graph finished but some
    #    deterministic nodes like field_confirmation/execution never update
    #    their own step status). ────────────────────────────────────────────
    if close_steps:
        _close_open_steps(job)
    logger.info(
        "Job %d: finalised with status=%s, products=%d, platform=%s",
        job.id,
        job.status,
        job.product_count,
        job.platform,
    )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-79] Rerun-triage lane execution (lanes 1-2) + escalation + router.
# Lane 1 = PROJECT-ONLY re-projection (zero pipeline, zero browser, ZERO LLM
# — A6). Lane 2 lands in wave 80 (shared scraper execution primitive).
# ═══════════════════════════════════════════════════════════════════════════

_ARTIFACT_INTEGRITY_MARKERS = ("salvage-refused", "corrupt archive", "archive-corrupt")


def _lane_started_at_stamp(job: ScrapeJob) -> bool:
    """[A9] Lane-executor entry stamp: started_at, conditional so a terminal
    verdict (a cancel that raced the dispatch) is never resurrected."""
    try:
        return bool(
            ScrapeJob.objects.filter(pk=job.pk)
            .exclude(status__in=_TERMINAL_JOB_STATUSES)
            .update(started_at=timezone.now())
        )
    except Exception:
        return False


def _lane_prior_contract(job: ScrapeJob):
    """(source_job, prior_resolved, blob, unavailable) for a lane executor."""
    import scraper.triage as triage_mod

    source = triage_mod._source_job(job)
    prior_resolved: list = []
    blob = None
    if source is not None:
        blob = getattr(source, "field_mapping", None)
        if isinstance(blob, dict):
            prior_resolved = list(blob.get("resolved_fields") or [])
        if not prior_resolved:
            prior_resolved = list(getattr(source, "target_fields", None) or [])
    unavailable = sorted(set(
        list(getattr(source, "fields_unavailable", None) or [])
        + list(getattr(job, "fields_unavailable", None) or [])
    ))
    return source, prior_resolved, blob, unavailable


def _lane_fail_and_escalate(job: ScrapeJob, *, site_slug: str,
                            reason: str, next_lane: str | None = None) -> None:
    """Bounded-failure arm shared by the lane executors: finalize the row
    FAILED FIRST (B-F9 — finalize-before-dispatch), then escalate.

    [wave-85] ``next_lane`` (additive, default ``None`` = today exactly)
    overrides the escalation TARGET for the silent-escalation branch — the
    wave-85 failure classes (patch refusal, patched-scraper test failure)
    must bypass lane 2 and go straight to ``LANE_PATCH``; it never touches
    the 3→4 / 4→5 approval-gate branches."""
    job.status = ScrapeJob.STATUS_FAILED
    job.error_message = reason
    _finalize_job_tail(job, site_slug=site_slug, product_count=0)
    _maybe_escalate_lane(job, next_lane_override=next_lane)


def _project_rows(rows: list, mapping: dict, resolved_fields: list) -> list:
    """[A6/W27-5] Rename raw record keys → resolved per the mapping blob,
    then prune to ``resolved ∪ BOOKKEEPING`` in resolved order. Pure."""
    from src.content_types import BOOKKEEPING_FIELDS, prune_record_to_schema
    from src.field_mapping import rename_map_from_mapping

    rename = rename_map_from_mapping({"mapping": mapping})
    allowed = set(resolved_fields) | set(BOOKKEEPING_FIELDS)
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        rec = dict(row)
        for raw, target in rename.items():
            if raw in rec:
                rec[target] = rec.pop(raw)
        out.append(prune_record_to_schema(rec, allowed, None, order=resolved_fields))
    return out


# ═══════════════════════════════════════════════════════════════════════════
# [wave-85] Lane-1 mechanical scraper patch + deterministic test gate.
# The production ``scrapers/{slug}/scraper.py`` is patched (pure
# ``scraper_patch.apply_schema_patch``) so standalone code emits the NEW
# schema; the patched bytes are tested by a BOUNDED deterministic run
# (the shared ``run_existing_scraper`` primitive) and promoted ONLY on a
# pass. Every refusal/failure escalates straight to lane 3 (bypassing the
# silent 1→2 hop — lane 2 can ship the projected OUTPUT but cannot fix the
# code). No LLM in lane 1 (A6 preserved: patch + gate are both mechanical).
# ═══════════════════════════════════════════════════════════════════════════

# Transport-class tester errors (fold #12): labeled "inconclusive" in the
# decision block — the run itself was inconclusive, not the patch. Deliberately
# a small documented list; escalation still fires either way (the mandate is
# tester failure → lane 3, never ship untested bytes).
_LANE1_INCONCLUSIVE_MARKERS = ("timeout", "503", "connection", "refused")


def _lane1_code_patch_enabled() -> bool:
    """[wave-85] The lane-1 patch kill switch. Default ON ("1");
    "0"/"false"/"no"/"off" → lane 1 is byte-identical to today (no Step
    rows, no FM writes beyond today's, no decision ``extra``)."""
    raw = (os.getenv("LANE1_CODE_PATCH", "1") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _lane1_test_budget(job: ScrapeJob) -> float:
    """[wave-85 fold #11] Bounded wall for the patched-scraper test run.

    ``min(LANE1_TEST_BUDGET_SECONDS, remaining soft-limit budget)`` when a
    Celery soft-limit window applies — the same proxy ``_rearm_budget`` uses
    (``claimed_at``, stamped only by ``run_scrape_task``'s ATOMIC claim), so
    a row without one was never inside a soft-limited task and the env
    default stands. A non-positive value (env ≤ 0 or an exhausted window)
    means feature-off: the caller skips patch+test entirely. The wall may
    exceed the nominal budget by retry slack (~900-1200s for a 600 budget)
    — documented, not a bug."""
    try:
        env_s = float(os.getenv("LANE1_TEST_BUDGET_SECONDS", "600"))
    except (TypeError, ValueError):
        env_s = 600.0
    claimed = getattr(job, "claimed_at", None)
    soft = int(_RUN_TASK_SOFT_TIME_LIMIT)
    if soft > 0 and claimed is not None:
        from datetime import timezone as _dttz

        if timezone.is_naive(claimed):
            claimed = claimed.replace(tzinfo=_dttz.utc)
        remaining = soft - (time.time() - claimed.timestamp())
        if remaining <= 0:
            return 0.0
        return min(env_s, remaining)
    return env_s


def _run_project_only_job(job: ScrapeJob) -> None:
    """[wave-79 §1.4] Lane 1 — PROJECT-ONLY re-projection.

    Re-projects the prior output artifact through the NEW schema: rename +
    prune, written to a NEW timestamped FM key (never the prior one), then
    the honest finalize via the shared tail. No LLM, no graph. Bounded
    failure (unreadable prior / zero projected rows over a rowed prior) →
    FAILED + silent escalation to lane 2. The honest-reply short-circuit
    (sole delta = a declared-unavailable chip) stamps the field and runs
    NOTHING.

    [wave-85] When ``LANE1_CODE_PATCH`` is on (default) and the production
    ``scrapers/{slug}/scraper.py`` exists, lane 1 additionally PATCHES it to
    the new schema (``scraper_patch.apply_schema_patch`` — pure, no LLM) and
    gates promotion behind a DETERMINISTIC bounded test run of the patched
    bytes via ``run_existing_scraper`` (fold #7 gate: error / zero rows / a
    chip substantively present in the projected rows but absent in ALL fresh
    rows → fail). Pass → restore key (pre-patch bytes) + promote; refusal or
    test failure → lane 3 escalation with NOTHING published (md5 invariant).
    A production scraper that is ABSENT skips patch+test with an honest
    decision record and keeps today's fast COMPLETED path (fold #8 — NOT an
    escalation). Under the kill switch lane 1 is byte-identical to today
    (no Step rows, no extra decision block)."""
    import scraper.triage as triage_mod

    slug = _generate_slug(job.url or "")
    # [A9/F8] entry stamp; refused = a terminal verdict landed first.
    if not _lane_started_at_stamp(job):
        logger.info(
            "Job %d: lane 1 entry stamp refused (status=%s) — not resurrecting",
            job.id, job.status,
        )
        return
    source, prior_resolved, blob, unavailable = _lane_prior_contract(job)
    chips = [str(c).strip() for c in (job.target_fields or []) if str(c).strip()]

    # The lane-1 stamp must still classify as a proper diff (envs drift).
    lane_chk, why = triage_mod.classify_schema_diff(
        prior_resolved, blob, chips, fields_unavailable=unavailable
    )
    if lane_chk != triage_mod.LANE_PROJECT:
        _lane_fail_and_escalate(
            job, site_slug=slug,
            reason=f"lane-1 stamp inconsistent with the schema diff: {why}",
        )
        return

    if why.startswith("unavailable-sole-delta"):
        # Honest reply: the field is appended to the row's declaration and
        # NOTHING runs — no artifact read, no projection, no pipeline.
        job.fields_unavailable = sorted(set(
            unavailable + list(getattr(job, "fields_unavailable", None) or [])
        ))
        job.status = ScrapeJob.STATUS_COMPLETED
        triage_mod.log_triage(job, 0, triage_mod.LANE_PROJECT, f"honest reply: {why}")
        decision = triage_mod.build_decision(
            source or job, job, triage_mod.LANE_PROJECT, layer=0, rationale=why,
        )
        triage_mod.write_triage_decision(job, decision)
        triage_mod.publish_triage_decision_fm(job, decision)
        _finalize_job_tail(job, site_slug=slug)
        return

    # ── Prior artifact read (FM first). Unreadable → bounded failure. ──
    prior_key = (getattr(source, "output_file", "") or "").strip() if source else ""
    if not prior_key:
        _lane_fail_and_escalate(
            job, site_slug=slug,
            reason="lane 1: no prior output artifact on the source job",
        )
        return
    try:
        import src.artifacts as artifacts

        prior_payload = artifacts.read_json(prior_key)
    except Exception as exc:
        _lane_fail_and_escalate(
            job, site_slug=slug,
            reason=f"lane 1: prior artifact {prior_key} unreadable: {exc}",
        )
        return
    prior_rows: list = []
    if isinstance(prior_payload, dict):
        for _ck in ("products", "jobs", "articles", "results", "items",
                    "threads", "pages"):
            _v = prior_payload.get(_ck)
            if isinstance(_v, list):
                prior_rows = _v
                break
    elif isinstance(prior_payload, list):
        prior_rows = prior_payload
    prior_had_rows = bool(prior_rows) or bool(
        getattr(source, "product_count", 0) or 0
    )

    # [A6] Mechanically LLM-free resolution — never tasks._resolve_field_mapping.
    from src.content_types import get_output_key_label
    from src.field_mapping import (
        content_hash_for,
        resolve_mapping,
        resolved_fields_from_mapping,
    )

    mapping, _warnings = resolve_mapping(
        chips, job.page_type or "product", llm_fn=None
    )
    resolved_fields = resolved_fields_from_mapping({"mapping": mapping}) or chips
    projected = _project_rows(prior_rows, mapping, resolved_fields)

    if not projected and prior_had_rows:
        _lane_fail_and_escalate(
            job, site_slug=slug,
            reason=(
                "lane 1 projection yielded 0 rows over a rowed prior "
                f"({prior_key})"
            ),
        )
        return

    # ── [wave-85] Mechanical scraper patch + deterministic test gate. ─────
    # All job-row writes sit AFTER the last failure point (critique-B
    # discipline): nothing below mutates job fields until the promote has
    # succeeded. The whole add-on gates on LANE1_CODE_PATCH (off → the code
    # below never runs and lane 1 stays byte-identical to today).
    patch_block: dict = {
        "attempted": False,
        "applied": False,
        "already_applied": False,
        "stamp": "",
        "refusal_reason": "",
        "no_production_scraper": False,
        "promoted": False,
    }
    if _lane1_code_patch_enabled():
        import hashlib

        import scraper.scraper_patch as scraper_patch
        from scraper.site_match import find_site

        _triage_exec_heartbeat(
            job, "lane 1 patch: resolving site + reading production scraper.py"
        )
        # Fold #2: the tester is unbounded without a slug (scraper_exec
        # silently drops the payload) — never run it without a Site row.
        site = find_site(job.url)
        if site is None:
            _lane_fail_and_escalate(
                job, site_slug=slug,
                reason="lane 1 patch: no Site row — tester unbounded",
                next_lane=ScrapeJob.LANE_PATCH,
            )
            return
        import src.artifacts as artifacts

        prod_key = artifacts.scrapers_key(slug, "scraper.py")
        try:
            prod_bytes = artifacts.read(prod_key)
        except Exception:
            prod_bytes = None
        if prod_bytes is None:
            # Fold #8: escalation is for patch-REFUSAL classes, not absent
            # files — honest record, skip patch+test, keep the fast path.
            patch_block["attempted"] = True
            patch_block["no_production_scraper"] = True
        else:
            patch_block["scraper_md5_before"] = hashlib.md5(prod_bytes).hexdigest()
            patched, reason = scraper_patch.apply_schema_patch(
                prod_bytes.decode("utf-8"), mapping, resolved_fields
            )
            if reason.startswith("already-applied:"):
                # §0.4 / fold #9: a matching stamp + byte identity
                # certifies a prior PASSING test — skip the test run, md5
                # unchanged.
                patch_block["attempted"] = True
                patch_block["already_applied"] = True
                patch_block["stamp"] = reason.split(":", 1)[1]
                patch_block["scraper_md5_after"] = patch_block[
                    "scraper_md5_before"
                ]
                patch_block["note_concurrency"] = (
                    "same-site concurrent patch is last-writer-wins "
                    "(accepted; wave-74 arbitration covers the scrape slot "
                    "only)"
                )
            elif patched is None:
                # Patch refusal → lane 3 (bypass lane 2). NOTHING published,
                # md5 untouched, no candidate.
                from agents.graph import _notify_phase

                _notify_phase(job.id, "testing", "failed")
                _lane_fail_and_escalate(
                    job, site_slug=slug,
                    reason=f"lane 1 patch refusal: {reason}",
                    next_lane=ScrapeJob.LANE_PATCH,
                )
                return
            else:
                # Fold #11: the budget gate comes BEFORE the candidate write
                # — a non-positive wall means feature-off: skip patch+test,
                # keep today's fast path with the OLD scraper bytes.
                budget = _lane1_test_budget(job)
                if budget <= 0:
                    patch_block["attempted"] = True
                    patch_block["refusal_reason"] = "budget-off"
                    patch_block["note_concurrency"] = (
                        "same-site concurrent patch is last-writer-wins "
                        "(accepted; wave-74 arbitration covers the scrape "
                        "slot only)"
                    )
                else:
                    from src.field_mapping import rename_map_from_mapping

                    patch_block["attempted"] = True
                    stamp = scraper_patch.schema_patch_stamp(
                        resolved_fields,
                        rename_map_from_mapping({"mapping": mapping}),
                    )
                    candidate_key = (
                        f"scrapers/{slug}/jobs/scraper-{job.id}"
                        ".w85candidate.py"
                    )
                    try:
                        artifacts.write(
                            candidate_key, patched.encode("utf-8")
                        )
                    except Exception as exc:
                        from agents.graph import _notify_phase

                        _notify_phase(job.id, "testing", "failed")
                        _lane_fail_and_escalate(
                            job, site_slug=slug,
                            reason=(
                                "lane 1 patch: candidate write failed: "
                                f"{exc}"
                            ),
                            next_lane=ScrapeJob.LANE_PATCH,
                        )
                        return
                    from agents.graph import _notify_phase

                    _notify_phase(job.id, "testing", "running")
                    # Fold #3: sample scoping — string-check the patched
                    # source for --sample argparse support; a full run only
                    # when the scraper can't scope itself.
                    cli_args = ["--sample"] if "--sample" in patched else []
                    _triage_exec_heartbeat(
                        job,
                        f"testing patched scraper {candidate_key} "
                        f"(budget={budget:.0f}s, args={cli_args})",
                    )
                    _t0 = time.time()
                    try:
                        import scraper.scraper_exec as scraper_exec

                        payload, _tcount, terror = scraper_exec.run_existing_scraper(
                            site,
                            scraper_key=candidate_key,
                            timeout_seconds=budget,
                            cli_args=cli_args,
                        )
                    except Exception as exc:
                        payload, terror = None, str(exc)
                    elapsed_s = time.time() - _t0
                    fresh_rows = _payload_rows(payload)
                    # Fold #7 gate: terror OR zero fresh rows OR a chip
                    # substantively present in the PROJECTED rows but
                    # absent in ALL fresh rows (patch-regression signal —
                    # NOT every-chip-in-fresh-rows, which would regress
                    # today-COMPLETED data-dependent shapes to FAILED).
                    _unavail = set(unavailable)
                    missing = [
                        c for c in resolved_fields
                        if c not in _unavail
                        and any(
                            _substantive_row_value(r, c)
                            for r in projected if isinstance(r, dict)
                        )
                        and all(
                            not _substantive_row_value(r, c)
                            for r in fresh_rows if isinstance(r, dict)
                        )
                    ]
                    _t_err = (terror or "").lower()
                    inconclusive = any(
                        m in _t_err for m in _LANE1_INCONCLUSIVE_MARKERS
                    )
                    if terror or not fresh_rows or missing:
                        verdict = (
                            "inconclusive" if terror and inconclusive
                            else "fail"
                        )
                    else:
                        verdict = "pass"
                    report_key = (
                        f"scrapers/{slug}/jobs/scraper-{job.id}"
                        ".w85test.json"
                    )
                    report = {
                        "verdict": verdict,
                        "rows": len(fresh_rows),
                        "elapsed_s": elapsed_s,
                        "budget_s": budget,
                        "terror": terror or None,
                        "missing": missing,
                        "test_mode": "sample" if cli_args else "full",
                        "cli_args": cli_args,
                        "candidate_key": candidate_key,
                        "report_key": report_key,
                        "stamp": stamp,
                    }
                    try:
                        artifacts.write_json(report_key, report)
                    except Exception as exc:
                        logger.warning(
                            "Job %d: lane-1 test report write failed: %s",
                            job.id, exc,
                        )
                    _triage_exec_heartbeat(
                        job,
                        f"tester verdict={verdict} rows={len(fresh_rows)} "
                        f"missing={','.join(missing) or 'none'} "
                        f"terror={terror or 'none'}",
                    )
                    patch_block["tester"] = {
                        "mode": "sample" if cli_args else "full",
                        "verdict": verdict,
                        "rows": len(fresh_rows),
                        "elapsed_s": elapsed_s,
                        "budget_s": budget,
                        "cli_args": cli_args,
                        "candidate_key": candidate_key,
                        "report_key": report_key,
                        "inconclusive": bool(terror) and inconclusive,
                    }
                    patch_block["stamp"] = stamp
                    patch_block["note_concurrency"] = (
                        "same-site concurrent patch is last-writer-wins "
                        "(accepted; wave-74 arbitration covers the scrape "
                        "slot only)"
                    )
                    patch_block["note_rename_asymmetry"] = (
                        "raw-vocabulary scrapers that fail the tester are "
                        "an expected lane-3 source"
                    )
                    if verdict != "pass":
                        from agents.graph import _notify_phase

                        _notify_phase(job.id, "testing", "failed")
                        # Fold #13: best-effort candidate cleanup — the
                        # failed bytes are evidence in the report, not a
                        # live artifact.
                        try:
                            artifacts.delete(candidate_key)
                        except Exception:
                            pass
                        _lane_fail_and_escalate(
                            job, site_slug=slug,
                            reason=(
                                "lane 1 patched-scraper test failed: "
                                f"verdict={verdict} "
                                f"rows={len(fresh_rows)} "
                                f"missing={','.join(missing) or 'none'}"
                                + (f" error={terror}" if terror else "")
                            ),
                            next_lane=ScrapeJob.LANE_PATCH,
                        )
                        return
                    # Pass: restore the pre-patch bytes FIRST, then promote
                    # the patched bytes. A promote failure leaves nothing
                    # published and escalates to lane 3 (which can re-mint
                    # a scraper via the graph).
                    restore_key = (
                        f"scrapers/{slug}/jobs/scraper-{job.id}"
                        ".w85prepatch.py"
                    )
                    try:
                        artifacts.write(restore_key, prod_bytes)
                        artifacts.write(
                            prod_key, patched.encode("utf-8")
                        )
                    except Exception as exc:
                        from agents.graph import _notify_phase

                        _notify_phase(job.id, "testing", "failed")
                        _lane_fail_and_escalate(
                            job, site_slug=slug,
                            reason=f"lane 1 patch promote failed: {exc}",
                            next_lane=ScrapeJob.LANE_PATCH,
                        )
                        return
                    patch_block["applied"] = True
                    patch_block["promoted"] = True
                    patch_block["restore_key"] = restore_key
                    patch_block["scraper_md5_after"] = hashlib.md5(
                        patched.encode("utf-8")
                    ).hexdigest()
                    _notify_phase(job.id, "testing", "done")
                    _triage_exec_heartbeat(
                        job,
                        "lane 1 patched scraper promoted to production "
                        f"{prod_key}",
                    )

    _out_key_label, _ = get_output_key_label(job.page_type or "product")
    _now = datetime.now()
    new_key = (
        f"scrapers/{slug}/output_{_now:%Y-%m-%d_%H%M%S_%f}_{os.getpid()}.json"
    )
    try:
        import src.artifacts as artifacts

        artifacts.write_json(new_key, {_out_key_label: projected})
    except Exception as exc:
        _lane_fail_and_escalate(
            job, site_slug=slug,
            reason=f"lane 1: output publish failed: {exc}",
        )
        return
    count = _output_file_product_count(new_key)
    job.output_file = new_key
    job.fields_unavailable = sorted(set(unavailable))
    job.field_mapping = {
        "mapping": mapping,
        "resolved_fields": resolved_fields,
        "content_hash": content_hash_for(chips, job.page_type or "product"),
    }
    job.status = ScrapeJob.STATUS_COMPLETED
    decision = triage_mod.build_decision(
        source or job, job, triage_mod.LANE_PROJECT, layer=0, rationale=why,
        coverage=triage_mod.coverage_scan(projected),
        extra=(
            {"wave85_patch": patch_block}
            if _lane1_code_patch_enabled() else None
        ),
    )
    triage_mod.write_triage_decision(job, decision)
    triage_mod.publish_triage_decision_fm(job, decision)
    _finalize_job_tail(job, site_slug=slug, product_count=count)
    # Best-effort keep-newest-5 prune (never the job's own file).
    try:
        _prune_fm_outputs(job, slug)
    except Exception as exc:
        logger.warning("Job %d: lane-1 FM prune skipped: %s", job.id, exc)


def _triage_exec_heartbeat(job: ScrapeJob, message: str) -> None:
    """[A9/F8] Lane-executor heartbeat: one [TRIAGE-EXEC] SessionLog row —
    the Q5 redrive predicate excludes rows with SessionLog activity, so a
    slow lane run must stay visible as alive. Never raises."""
    try:
        from agents.graph import _log_event_row

        _log_event_row(getattr(job, "id", 0) or 0, "triage",
                       f"[TRIAGE-EXEC] {message}")
    except Exception:
        pass


def _run_reextract_job(job: ScrapeJob) -> None:
    """[wave-80] Lane 2 — RE-EXTRACT: run the EXISTING scraper UNCHANGED
    (bytes untouched — no writer, no tester, no graph) and re-project the
    fresh output through the new schema. Execution goes through the shared
    ``scraper_exec.run_existing_scraper`` primitive (the same code
    ``views.site_rerun`` runs). Bounded failure (exec error, zero rows, or
    a newly-required field key absent across ALL rows) → FAILED + silent
    escalation to lane 3 (finalize BEFORE dispatch, B-F9)."""
    import scraper.scraper_exec as scraper_exec
    import scraper.triage as triage_mod
    from scraper.site_match import find_site

    slug = _generate_slug(job.url or "")
    # [A9/F8] entry stamp (conditional — never resurrect a terminal row) +
    # the first [TRIAGE-EXEC] heartbeat.
    if not _lane_started_at_stamp(job):
        logger.info(
            "Job %d: lane 2 entry stamp refused (status=%s) — not resurrecting",
            job.id, job.status,
        )
        return
    _triage_exec_heartbeat(
        job, f"lane 2 starting for {job.url}: re-extract via the existing scraper"
    )

    site = find_site(job.url)
    if site is None:
        job.status = ScrapeJob.STATUS_FAILED
        job.error_message = f"lane 2: no Site row for {job.url}"
        _finalize_job_tail(job, site_slug=slug, product_count=0)
        return

    # [A2] lineage-bound scraper: the SOURCE job's per-job artifact is
    # preferred; the FM production scraper.py is the logged fallback.
    source = triage_mod._source_job(job)
    bound_key = ""
    if source is not None:
        per_job_key = f"scrapers/{slug}/jobs/scraper-{source.id}.py"
        try:
            import src.artifacts as artifacts

            if artifacts.exists(per_job_key):
                bound_key = per_job_key
        except Exception:
            bound_key = ""
    if not bound_key:
        bound_key = site.default_scraper_path
        logger.info(
            "Job %d: lane 2 scraper binding fallback → production %s "
            "(no per-job artifact)", job.id, bound_key,
        )
    _triage_exec_heartbeat(job, f"executing scraper {bound_key}")

    payload, count, error = scraper_exec.run_existing_scraper(
        site, scraper_key=bound_key
    )
    _triage_exec_heartbeat(
        job, f"execution returned count={count} error={error or 'none'}"
    )

    chips = [str(c).strip() for c in (job.target_fields or []) if str(c).strip()]

    # ── Bounded-failure ladder (B-F9: finalize FIRST, then escalate). ──
    if error or not payload or count == 0:
        _lane_fail_and_escalate(
            job, site_slug=slug,
            reason=(
                f"lane 2 execution failed ({bound_key}): "
                f"{error or 'no output payload'}"
            ),
        )
        return

    prior_resolved, _blob, unavailable = _lane_prior_contract_fields(job)
    prior_set = set(prior_resolved)
    newly_required = [
        c for c in chips
        if c not in prior_set and c not in set(unavailable)
    ]
    if newly_required:
        _all_rows = [r for r in _payload_rows(payload) if isinstance(r, dict)]
        if _all_rows:
            missing = [
                c for c in newly_required
                if all(not _substantive_row_value(r, c) for r in _all_rows)
            ]
            if missing:
                _lane_fail_and_escalate(
                    job, site_slug=slug,
                    reason=(
                        "lane 2: newly-required field key(s) absent across ALL "
                        f"fresh rows: {', '.join(missing)} — the field was NOT "
                        "already captured"
                    ),
                )
                return

    # ── Success: lane-1 projection discipline (A6 — LLM-free resolve). ──
    from src.content_types import get_output_key_label
    from src.field_mapping import (
        content_hash_for,
        resolve_mapping,
        resolved_fields_from_mapping,
    )

    mapping, _warnings = resolve_mapping(
        chips, job.page_type or "product", llm_fn=None
    )
    resolved_fields = resolved_fields_from_mapping({"mapping": mapping}) or chips
    projected = _project_rows(_payload_rows(payload), mapping, resolved_fields)

    _out_key_label, _ = get_output_key_label(job.page_type or "product")
    _now = datetime.now()
    new_key = (
        f"scrapers/{slug}/output_{_now:%Y-%m-%d_%H%M%S_%f}_{os.getpid()}.json"
    )
    try:
        import src.artifacts as artifacts

        artifacts.write_json(new_key, {_out_key_label: projected})
    except Exception as exc:
        _lane_fail_and_escalate(
            job, site_slug=slug, reason=f"lane 2: output publish failed: {exc}",
        )
        return
    count = _output_file_product_count(new_key)
    job.output_file = new_key
    job.fields_unavailable = sorted(set(unavailable))
    job.field_mapping = {
        "mapping": mapping,
        "resolved_fields": resolved_fields,
        "content_hash": content_hash_for(chips, job.page_type or "product"),
    }
    # [A12] The mapper GROWS: refresh the Site field-mapping cache with the
    # same blob so the next identical contract reuses it instead of re-firing.
    try:
        _site_cache = find_site(job.url)
        if _site_cache is not None:
            _hash = content_hash_for(chips, job.page_type or "product")
            _cache = dict(_site_cache.field_mapping_cache or {})
            _cache[_hash] = {
                "mapping": mapping,
                "resolved_fields": resolved_fields,
                "content_hash": _hash,
            }
            _site_cache.field_mapping_cache = _cache
            _site_cache.save(update_fields=["field_mapping_cache"])
    except Exception as exc:
        logger.warning("Job %d: Site field_mapping_cache refresh failed: %s",
                       job.id, exc)

    decision = triage_mod.build_decision(
        source or job, job, ScrapeJob.LANE_REEXTRACT, layer=1,
        rationale="lane 2: existing scraper re-executed; projected to the new schema",
        coverage=triage_mod.coverage_scan(projected),
    )
    triage_mod.write_triage_decision(job, decision)
    triage_mod.publish_triage_decision_fm(job, decision)

    job.status = ScrapeJob.STATUS_COMPLETED
    _triage_exec_heartbeat(
        job, f"projection complete: {count} row(s) in {new_key}"
    )
    _finalize_job_tail(job, site_slug=slug, product_count=count)
    try:
        _prune_fm_outputs(job, slug)
    except Exception as exc:
        logger.warning("Job %d: lane-2 FM prune skipped: %s", job.id, exc)


def _payload_rows(payload) -> list:
    """The record rows of an output payload (known record keys, else the
    first list of dicts). Mirrors the finalize read chain."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for _ck in ("products", "jobs", "articles", "results", "items",
                    "threads", "pages"):
            _v = payload.get(_ck)
            if isinstance(_v, list):
                return _v
        for _v in payload.values():
            if isinstance(_v, list) and _v and isinstance(_v[0], dict):
                return _v
    return []


def _lane_prior_contract_fields(job: ScrapeJob):
    """(prior_resolved, blob, unavailable) — the light contract half of
    ``_lane_prior_contract`` for executors that already resolved source."""
    import scraper.triage as triage_mod

    source = triage_mod._source_job(job)
    prior_resolved: list = []
    blob = None
    if source is not None:
        blob = getattr(source, "field_mapping", None)
        if isinstance(blob, dict):
            prior_resolved = list(blob.get("resolved_fields") or [])
        if not prior_resolved:
            prior_resolved = list(getattr(source, "target_fields", None) or [])
    unavailable = sorted(set(
        list(getattr(source, "fields_unavailable", None) or [])
        + list(getattr(job, "fields_unavailable", None) or [])
    ))
    return prior_resolved, blob, unavailable


def _substantive_row_value(row: dict, key: str) -> bool:
    try:
        import scraper.triage as triage_mod

        return triage_mod._substantive(row.get(key))
    except Exception:
        return False


def _triage_escalation_approval_gate(job: ScrapeJob, reason: str) -> None:
    """[A4] 3→4 / 4→5 escalation = an APPROVAL gate, not a silent mint: a
    pending TYPE_TRIAGE_ESCALATION Approval + WAITING_APPROVAL row. The
    approve handler (stream C) creates the next-lane job."""
    from scraper.models import Approval

    try:
        Approval.objects.create(
            job=job,
            approval_type=Approval.TYPE_TRIAGE_ESCALATION,
            question=(
                f"[TRIAGE-ESCALATE] lane {job.triage_lane} escalation gate: "
                f"{reason}. Approving continues the chain into full-workflow "
                "spend."
            ),
            status=Approval.STATUS_PENDING,
        )
        # A FAILED row is itself terminal — the gate may move the row's OWN
        # verdict to WAITING_APPROVAL, but never resurrect a DIFFERENT
        # terminal verdict that landed behind our back.
        ScrapeJob.objects.filter(pk=job.pk).exclude(
            status__in=_TERMINAL_JOB_STATUSES - {job.status}
        ).update(status=ScrapeJob.STATUS_WAITING_APPROVAL)
        job.status = ScrapeJob.STATUS_WAITING_APPROVAL
        _publish_job_status(job.id, ScrapeJob.STATUS_WAITING_APPROVAL)
        logger.warning(
            "Job %d: triage escalation gate armed (%s) — WAITING_APPROVAL",
            job.id, reason,
        )
    except Exception as exc:
        logger.warning("Job %d: triage escalation gate failed: %s", job.id, exc)


def _maybe_escalate_lane(job: ScrapeJob, next_lane_override: str | None = None):
    """[wave-79 A4] Lane escalation.

    Lanes 1→2 and 2→3 are SILENT (bounded → bounded, cheaper than the run
    the click already authorized): a NEW row with full lineage
    (parent/origin, [TRIAGE-ESCALATE] notes, next lane) + a dispatch with
    rescrape=True — the failed row must ALREADY be finalized BEFORE the
    dispatch call (B-F9). Lanes 3→4 and 4→5 are APPROVAL gates (A4) — no
    new job until a human approves; lane 4→5 fires ONLY on
    artifact-integrity failures (the job-12 poison class). Lane 5 or an
    unknown lane → None (chain cap). Re-checks ``triage_mode() != "off"``
    at EXECUTION time (A12/F11). Returns the new row, or None.

    [wave-85] ``next_lane_override`` (default ``None`` = today exactly):
    when the map lookup produced a SILENT next lane, use the override as
    that target instead (the wave-85 arms route 1→3 / 2→3 directly). The
    override never touches the 3→4 / 4→5 gate branches — those fire only
    when the map lookup yields no silent target."""
    import scraper.triage as triage_mod

    if triage_mod.triage_mode() == "off":
        return None
    try:
        job.refresh_from_db(
            fields=["status", "triage_lane", "error_message", "origin_job_id"]
        )
    except Exception:
        pass
    lane = job.triage_lane or ""
    if job.status != ScrapeJob.STATUS_FAILED:
        return None  # only failed rows escalate
    next_lane = {
        ScrapeJob.LANE_PROJECT: ScrapeJob.LANE_REEXTRACT,
        ScrapeJob.LANE_REEXTRACT: ScrapeJob.LANE_PATCH,
    }.get(lane)
    if next_lane is not None and next_lane_override is not None:
        next_lane = next_lane_override
    if next_lane:
        bound = (
            f"lane {lane} bounded failure "
            f"({(job.error_message or '')[:160]})"
        )
        try:
            new = ScrapeJob.objects.create(
                url=job.url,
                product_url=job.product_url,
                currency=job.currency,
                page_type=job.page_type,
                input_mode=job.input_mode,
                search_criteria=job.search_criteria,
                search_url=job.search_url,
                target_fields=job.target_fields,
                field_notes=job.field_notes,
                scope=job.scope,
                scope_value=job.scope_value,
                schema_text=job.schema_text,
                notes=(
                    (job.notes or "")
                    + f"\n[TRIAGE-ESCALATE] from job {job.id}: {bound}"
                ).strip(),
                full_extraction=job.full_extraction,
                skip_approvals=job.skip_approvals,
                dagster_enabled=job.dagster_enabled,
                user=job.user,
                parent_job=job,
                origin_job=job.origin_job or job,
                triage_lane=next_lane,
                created_via=job.created_via,
            )
        except Exception as exc:
            logger.warning(
                "Job %d: escalation row create failed: %s", job.id, exc
            )
            return None
        triage_mod.log_triage(
            job, 0, next_lane,
            f"escalation {lane} → {next_lane}: {bound}",
        )
        triage_mod.log_triage(
            new, 0, next_lane,
            f"escalated from job {job.id}: {bound}",
        )
        dispatch_scrape_job(new.id, rescrape=True)
        return new
    if lane == ScrapeJob.LANE_PATCH:
        # A4: 3→4 crosses into full-workflow spend — approval gate.
        _triage_escalation_approval_gate(
            job,
            f"lane 3 exhausted (tester bound): {(job.error_message or '')[:160]}",
        )
        return None
    if lane == ScrapeJob.LANE_SELECTIVE:
        # 4→5 ONLY on the artifact-integrity class; ordinary extraction
        # failures end FAILED as today (lane 5 wipes the shared archive).
        err = (job.error_message or "").lower()
        if any(m in err for m in _ARTIFACT_INTEGRITY_MARKERS):
            _triage_escalation_approval_gate(
                job,
                f"artifact-integrity failure: {(job.error_message or '')[:160]}",
            )
        return None
    return None  # lane 5 / untriaged — chain cap


def _route_job_lane(job: ScrapeJob, rescrape: bool = False,
                    force_full: bool = False) -> None:
    """[wave-79] The celery lane router — replaces the single
    ``_run_graph_job`` call inside run_scrape_task's ``_invocation_scope``
    (A12: the layer-1 LLM call then rides the existing usage-recording
    path). Lanes 1-2 run pre-graph (no graph, no writer); lanes 3-5 and
    untriaged rows take the graph. After a lane-3/4 graph run the row is
    RE-FETCHED (B-F9 — it may be WAITING_APPROVAL) and escalated only on
    FAILED."""
    import scraper.triage as triage_mod

    mode = triage_mod.triage_mode()
    lane = (getattr(job, "triage_lane", "") or "").strip()
    # [A3] the DETERMINISTIC fix-shaped gate runs before ANY triage: a
    # plain no-change rerun (the job-736 shape) pays no Layer-1 LLM call,
    # writes no [TRIAGE] rows, and takes today's graph path byte-identically.
    if (
        not lane
        and rescrape
        and mode != "off"
        and triage_mod.is_fix_shaped_rerun(job)
    ):
        lane = triage_mod.run_layer1_triage(job) or ""
        if lane:
            try:
                job.triage_lane = lane
                job.save(update_fields=["triage_lane"])
            except Exception:
                pass
            triage_mod.log_triage(
                job, 1, lane, "layer-1 verdict stamped; dispatching by lane"
            )
    if mode == "off":
        _run_graph_job(job, rescrape=rescrape, force_full=force_full)
        return
    if lane == ScrapeJob.LANE_PROJECT:
        _run_project_only_job(job)
        return
    if lane == ScrapeJob.LANE_REEXTRACT:
        # [wave-80] the real executor — shared primitive + projection.
        _run_reextract_job(job)
        return
    elif lane == ScrapeJob.LANE_PATCH:
        # [wave-81] lane 3 = tester-first surgical patch cycle: the graph runs
        # WITH the stamp (it arms setup_workspace's FM draft restore, the A5
        # authority override, the check_accessibility ladder arm and the EOW
        # patch base downstream). FAILED lane-3 runs are re-fetched below and
        # gated through _maybe_escalate_lane (A4 approval gate).
        triage_mod.log_triage(
            job, 0, lane,
            "lane 3 dispatching tester-first patch cycle "
            "(edit base = production scraper)",
        )
        _run_graph_job(
            job, rescrape=rescrape, force_full=force_full,
            triage_lane="3_patch",
        )
    else:
        _run_graph_job(job, rescrape=rescrape, force_full=force_full)
    # [B-F9] Re-fetch after the graph: a triage-escalation interrupt parks
    # the row WAITING_APPROVAL — never escalation fodder on stale state.
    if lane in (ScrapeJob.LANE_REEXTRACT, ScrapeJob.LANE_PATCH,
                ScrapeJob.LANE_SELECTIVE):
        try:
            job.refresh_from_db(fields=["status"])
        except Exception:
            return
        if job.status == ScrapeJob.STATUS_FAILED:
            _maybe_escalate_lane(job)


# ═══════════════════════════════════════════════════════════════════════════
# [wave-74 T4, job 1850 spotlightstores] One-shot finalize re-arm
# ═══════════════════════════════════════════════════════════════════════════

# The durable one-shot bound. Appended to job.error_message on adopt and on
# the re-run-fail stamp, so EVERY re-entry — a second `_finalize_job` pass, a
# `finalize_from_artifacts` soft-limit re-entry, a resume — sees it and
# no-ops. Deliberately NOT a Step count: `_notify_phase` get_or_creates ONE
# (job, "execution") Step forever (graph.py:1590-1598), so a Step-count bound
# is vacuous and its test would assert an unreachable DB state.
FINALIZE_REARM_MARKER = "[REARM]"
REARM_FAIL_NOTE = "; [REARM] re-run did not clear the bar"


def _rearm_budget(job: ScrapeJob) -> float:
    """Bounded wall for the re-arm re-run, seconds.

    ``min(FINALIZE_REARM_BUDGET_SECONDS, remaining soft-limit budget)`` when a
    Celery soft-limit window applies to this task — proxy: ``claimed_at``,
    stamped ONLY by ``run_scrape_task``'s ATOMIC claim, so a row without one
    was never inside a soft-limited task and the env default stands. A job
    entering finalize late must not die of SoftTimeLimitExceeded mid-re-arm:
    THIS stamp is what bounds the re-run — the finalize-path config carries no
    ``task_deadline`` at all, and with no deadline `_execution_wall_clocks`
    returns the FULL default walls (run_execution.py:845-852), i.e. an
    unstamped re-run would not refuse, it would run unbounded. A non-positive
    remaining budget stamps a past deadline, which run_execution's budget gate
    refuses as a named FAILED — the honest bound, never a lost kill.
    """
    try:
        env_s = float(os.getenv("FINALIZE_REARM_BUDGET_SECONDS", "1800"))
    except (TypeError, ValueError):
        env_s = 1800.0
    claimed = getattr(job, "claimed_at", None)
    soft = int(_RUN_TASK_SOFT_TIME_LIMIT)
    if soft > 0 and claimed is not None:
        from datetime import timezone as _dttz

        if timezone.is_naive(claimed):
            claimed = claimed.replace(tzinfo=_dttz.utc)
        remaining = soft - (time.time() - claimed.timestamp())
        if remaining <= 0:
            return 0.0
        return min(env_s, remaining)
    return env_s


def _try_finalize_rearm(
    job: ScrapeJob,
    final_state: dict,
    config: dict | None,
    bar_keys: dict | None,
    bar_message: str,
) -> bool:
    """[wave-74 T4, job 1850] One bounded re-run before the honest FAILED stamp.

    Job 1850: the tester PASSED 0.95 with 18/18 complete rows; the final
    ``firstn=5`` execution degraded to ``{colour, price, size, url}`` — no
    name/currency — and the COMPLETED-BAR killed the job. The LISTING_RESCUE
    ladder deliberately skips this case (``skip_not_a_clean_zero`` is
    zero-yield-only), so the choice was degraded rows or an honest fail
    without them. This helper re-judges the bar against the tester's OWN
    published rows and, when they clear it, re-executes ONCE.

    Gates (each refusal is a durable SessionLog admission row — wave-61
    ``_admit`` pattern via ``agents.graph._log_event_row``):
      1. ``FINALIZE_REARM_ENABLED != "0"`` (default ON) — else ``skip_disabled``.
      2. ``[REARM]`` not already in ``job.error_message``/``job.notes`` — the
         one-shot bound (``skip_already_rearmed``). The durable half lives in
         ``notes``: the wave-19 stale-error scrub empties ``error_message`` on
         every COMPLETED-ladder pass BEFORE the bar block, so ``notes`` (the
         [SCOPE-SHORTFALL] precedent surface) carries the bound across passes.
      3. ``_execution_started_epoch(job)`` is not None — a real final
         execution ran; artifact-finalize kills excluded
         (``skip_no_execution``).
      4. No same-slug RUNNING/WAITING_APPROVAL sibling (``skip_sibling_running``)
         — composed T3xT4 gap: Task 3's serializer gates on the row's status
         and cannot hold for a job mid-re-arm, so this helper re-checks the
         slug itself or `_maybe_delete_workspace` could tombstone a sibling's
         live workspace (the 1827/1828 collision window re-opened).
      5. Tester evidence passes TODAY's bar, judged as a UNION over a
         two-sided window: FM ``scrapers/{slug}/output_*.json`` with
         ``job.started_at - 5 <= _output_name_epoch(name) <
         _execution_started_epoch(job)`` — the lower bound mirrors
         `_real_items_evidence` (a PRIOR job's bar-passing output of the same
         slug must not qualify), the upper bound excludes the execution's own
         output except the same-second case (name epochs discard ``%f``,
         tasks.py:3385-3387 — 1850's degraded self-output sorted BELOW its own
         Step start). NOT per-file all-must-pass, and NOT gates-notes-empty:
         the concatenated rows are gated + bar-judged once, so a same-second
         degraded self-output cannot poison the set, and a tester artifact
         carrying wave-72 declared-field notes is valid evidence — the BAR is
         the single judge (``skip_test_rows_fail_bar``).
      6. Budget: a ``deepcopy`` of ``config`` stamped with
         ``task_deadline = now + _rearm_budget(job)`` (see that helper).

    Body: LAZY function-level import of ``run_execution`` +
    ``_ensure_draft_or_restore`` (module-level agents.nodes imports from
    tasks.py are circular-adjacent; precedent run_execution.py:1428). The
    draft is restored first; ``run_execution(state2, config2)`` reproduces
    args/env/CLI-contract gates/lane selection/Step rows verbatim and runs
    INSIDE the rerun-error try/except — it reads ``state["site_slug"]`` bare
    at run_execution.py:1462, so a final_state lacking it must degrade to
    ``rerun_error``, not crash the finalize pass. url_list seeds re-derive
    from state every run (`_heal_url_list_seed`, `_stage_extra_files`), so
    re-runs are not seed-doomed. On SUCCESS the workspace output is published
    to the FM (same basename), the schema pipeline (`_rename_output_keys` +
    `_prune_output_to_schema`, SAME mapping blob/field sets as the caller
    resolved) is applied to the adopted artifact BEFORE ``job.output_file``
    is re-pointed — the prune is what upholds the wave-73 guarantee that the
    shipped bytes match the schema — then ``_prune_fm_outputs`` and a re-judge
    with the SAME ``bar_keys``. Bar clears → ``adopted``: ``job.output_file``
    re-pointed, ``[REARM]`` marker appended (status stays COMPLETED; the
    normal post-bar flow continues — count reconcile NOT suppressed since
    ``_bar_forced_failed`` stays False), the recreated workspace disposed
    (gate 4 already excluded live siblings), True. Otherwise ``rerun_failed``/
    ``rerun_error``: workspace disposed, ``REARM_FAIL_NOTE`` appended to
    ``job.error_message`` (which also re-arms gate 2 on any re-entry), False —
    the caller stamps FAILED with today's exact message. Never a second
    Celery task: the exec-lock/heartbeat threads of the current task cover
    the re-run.

    HONEST LIMITS: nav-mode re-arms lose the tester's persisted-discovery
    carrier (run_execution.py:913-915) and rediscover (behavior note);
    ``finalize_from_artifacts`` (soft-limit kill path) has its OWN bar with NO
    re-arm — that task just blew its time limit and has no config to re-arm
    from (accepted asymmetry).
    """
    from datetime import timezone as _dttz

    def _admit(event: str, **detail) -> None:
        rec = {"event": event, "job": job.id, **detail}
        try:
            from agents.graph import _log_event_row

            _log_event_row(
                job.id, "finalize",
                "FINALIZE_REARM " + json.dumps(rec, default=str)[:1500],
            )
        except Exception:
            pass
        logger.warning("Job %d: FINALIZE_REARM %s", job.id, rec)

    # ── Gate 1: kill switch ─────────────────────────────────────────────
    if os.getenv("FINALIZE_REARM_ENABLED", "1") == "0":
        _admit("skip_disabled")
        return False
    # ── Gate 2: the one-shot bound. The marker is checked in BOTH the
    #    operator surface (error_message) and the durable surface (notes):
    #    the wave-19 stale-error scrub (COMPLETED + error_message → "") runs
    #    BEFORE the bar block on every pass, so error_message alone cannot
    #    carry the bound across passes — the same reason the
    #    [SCOPE-SHORTFALL] precedent (tasks.py:4398) lives in notes. ──────
    if (FINALIZE_REARM_MARKER in (job.error_message or "")
            or FINALIZE_REARM_MARKER in (job.notes or "")):
        _admit("skip_already_rearmed")
        return False
    # ── Gate 3: a real final execution ran ──────────────────────────────
    exec_epoch = _execution_started_epoch(job)
    if exec_epoch is None:
        _admit("skip_no_execution")
        return False
    # ── Gate 4: same-slug sibling (composed T3xT4 gap) ──────────────────
    my_slug = _generate_slug(job.url or "")
    if my_slug:
        sibling = next(
            (row for row in ScrapeJob.objects.filter(
                status__in=(ScrapeJob.STATUS_RUNNING,
                            ScrapeJob.STATUS_WAITING_APPROVAL),
            ).exclude(pk=job.id).only("id", "url", "status")
             if _generate_slug(row.url or "") == my_slug),
            None,
        )
        if sibling is not None:
            _admit("skip_sibling_running", sibling_job=sibling.id,
                   sibling_status=sibling.status, slug=my_slug)
            return False
    # ── Gate 5: tester evidence passes today's bar (two-sided window +
    #    UNION judge — one artifact set, one judgment, so a same-second
    #    degraded self-output cannot poison the evidence). ────────────────
    slug = (final_state or {}).get("site_slug") or my_slug
    started = getattr(job, "started_at", None)
    window: list[str] = []
    if slug and started is not None:
        try:
            import src.artifacts as _artifacts

            if timezone.is_naive(started):
                started = started.replace(tzinfo=_dttz.utc)
            lo = started.timestamp() - 5.0
            for key in _artifacts.list_keys(f"scrapers/{slug}/"):
                name = key.split("/")[-1]
                if not (name.startswith("output_") and name.endswith(".json")):
                    continue
                epoch = _output_name_epoch(name)
                if epoch is not None and lo <= epoch < exec_epoch:
                    window.append(key)
        except Exception as exc:
            logger.warning(
                "Job %d: rearm FM listing unavailable: %s", job.id, exc)
            window = []
    union: list = []
    pre = 0
    for key in window:
        payload = _read_output_payload(key)
        if not payload:
            continue
        _container, _key, rows = payload
        pre += len(rows)
        union.extend(rows)
    evidence_ok = False
    try:
        gated, _notes, _changed = _gate_output_rows(union)
        union_bar = _completed_bar_reason(
            gated, pre, page_type=job.page_type, bar_keys=bar_keys)
        evidence_ok = bool(
            not union_bar
            and _real_item_bar_rows(gated, job.page_type, bar_keys=bar_keys)
        )
    except Exception as exc:
        logger.warning("Job %d: rearm evidence judge failed: %s", job.id, exc)
        evidence_ok = False
    if not evidence_ok:
        # The draft never produced bar-passing rows — a re-run is waste; the
        # honest FAILED stamp stands unchanged (no marker appended here).
        _admit("skip_test_rows_fail_bar", window_files=len(window),
               union_rows=len(union))
        return False
    slug = slug or _generate_slug(job.url or "")
    if not slug:
        return False

    def _dispose() -> None:
        try:
            from pathlib import Path as _P

            _maybe_delete_workspace(
                job, _P(settings.PROJECT_ROOT) / "workspace" / slug)
        except Exception as exc:
            logger.warning(
                "Job %d: rearm workspace dispose failed: %s", job.id, exc)

    def _mark_notes(line: str) -> None:
        """The durable half of the one-shot bound (see gate 2). ``notes`` is
        NOT in `_finalize_job`'s final ``update_fields``, so — exactly like
        the [SCOPE-SHORTFALL] precedent — the helper persists it itself."""
        if FINALIZE_REARM_MARKER in (job.notes or ""):
            return
        try:
            job.notes = ((job.notes or "") + "\n" + line).strip()
            job.save(update_fields=["notes"])
        except Exception as exc:
            logger.warning("Job %d: rearm note write failed: %s", job.id, exc)

    def _decline(event: str, **detail) -> bool:
        # The clause re-arms gate 2 on any re-entry (the bound is durable).
        job.error_message = ((job.error_message or "") + REARM_FAIL_NOTE).strip()
        _mark_notes(REARM_FAIL_NOTE)
        _admit(event, **detail)
        _dispose()
        return False

    # ── Budget (gate 6) + the re-run ────────────────────────────────────
    import copy as _copy
    from pathlib import Path as _P

    budget = _rearm_budget(job)
    config2 = _copy.deepcopy(config or {})
    config2.setdefault("configurable", {})
    config2["configurable"]["task_deadline"] = time.time() + budget
    state2 = dict(final_state or {})
    state2["job_id"] = state2.get("job_id") or job.id
    ws = _P(settings.PROJECT_ROOT) / "workspace" / slug
    try:
        ws.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return _decline("rerun_error", stage="workspace", error=str(exc)[:300])
    # Lazy import: module-level agents.nodes imports from tasks.py are
    # circular-adjacent (run_execution lazy-imports graph the same way).
    try:
        from agents.nodes.run_execution import (
            _ensure_draft_or_restore,
        )
        from agents.nodes.run_execution import (
            run_execution as _run_execution,
        )
    except Exception as exc:
        return _decline("rerun_error", stage="import", error=str(exc)[:300])
    try:
        refusal = _ensure_draft_or_restore(
            str(settings.PROJECT_ROOT), slug, job.id, ws)
    except Exception as exc:
        return _decline("rerun_error", stage="draft_restore",
                        error=str(exc)[:300])
    if refusal is not None:
        return _decline("rerun_error", stage="draft_restore_refused")
    _admit("rearm_fired", slug=slug, budget_seconds=round(budget, 1),
           execution_epoch=exec_epoch, window_files=len(window),
           bar=str(bar_message or "")[:160])
    try:
        result = _run_execution(state2, config2)
    except Exception as exc:
        # incl. the bare state["site_slug"] read (run_execution.py:1462) —
        # degrade to rerun_error, never crash the finalize pass.
        return _decline("rerun_error", error=str(exc)[:300])
    if isinstance(result, dict):
        state2.update(result)
    if str(state2.get("execution_status") or "").upper() != "SUCCESS":
        return _decline(
            "rerun_failed",
            execution_status=str(state2.get("execution_status") or ""))
    # ── Publish the re-run output to the FM (copy loop pattern of the
    #    finalize publish block; same basename). ─────────────────────────
    matched = ""
    try:
        import src.artifacts as _artifacts

        out_name = os.path.basename(str(state2.get("output_file") or ""))
        for f in sorted(ws.glob("output_*.json")):
            key = _artifacts.scrapers_key(slug, f.name)
            _artifacts.write(key, f.read_bytes())
            logger.info(
                "Job %d: rearm preserved %s to scrapers/%s/",
                job.id, f.name, slug,
            )
            if out_name and out_name == f.name:
                matched = key
    except Exception as exc:
        return _decline("rerun_error", stage="publish", error=str(exc)[:300])
    if not matched:
        return _decline("rerun_failed", stage="no_published_output")
    # ── Schema pipeline on the ADOPTED artifact — the rename/prune only
    #    ever touched the OLD artifact upstream, so without this the
    #    wave-73 guarantee (shipped bytes match the schema) breaks for
    #    every downstream consumer. SAME mapping blob/field sets as the
    #    caller resolved, BEFORE job.output_file is re-pointed. ──────────
    try:
        from src.content_types import (
            BOOKKEEPING_FIELDS,
            resolve_allowed_fields,
            schema_field_names,
        )
        from src.field_mapping import resolved_fields_from_mapping

        _mapping_blob = (
            job.field_mapping
            if isinstance(getattr(job, "field_mapping", None), dict)
            else None
        )
        _resolved = resolved_fields_from_mapping(_mapping_blob)
        if _resolved:
            _schema_fields = _resolved
            _allowed_fields = set(_resolved) | set(BOOKKEEPING_FIELDS)
            try:
                _rename_output_keys(matched, _mapping_blob)
            except Exception as exc:
                logger.warning("Job %d: rearm rename failed: %s", job.id, exc)
        else:
            try:
                from scraper.models import Site as _Site

                _site_for_schema = _Site.objects.filter(
                    url=job.url.rstrip("/")
                ).first()
                _db_os = (
                    (_site_for_schema.output_schema or {})
                    if _site_for_schema
                    else (final_state.get("output_schema") or {})
                )
            except Exception:
                _db_os = (final_state.get("output_schema") or {})
            _schema_fields = schema_field_names(job.target_fields or [], _db_os)
            _allowed_fields = resolve_allowed_fields(
                job.target_fields or [], _db_os)
    except Exception as exc:
        logger.warning("Job %d: rearm schema resolve failed: %s", job.id, exc)
        _schema_fields, _allowed_fields = [], None
    if _allowed_fields and matched:
        try:
            _prune_output_to_schema(
                matched, _allowed_fields,
                (final_state or {}).get("nested_schema") or None,
                order=_schema_fields or None,
            )
        except Exception as exc:
            logger.warning("Job %d: rearm prune failed: %s", job.id, exc)
    try:
        _prune_fm_outputs(job, slug)
    except Exception as exc:
        logger.warning("Job %d: rearm FM prune failed: %s", job.id, exc)
    # ── Re-judge with the SAME bar keys (bar checks substance, not key
    #    conformance — the prune above is what keeps the schema contract). ─
    try:
        _gated2, _notes2, _pre2 = _apply_finalize_row_gates(job, matched)
        bar2 = _completed_bar_reason(
            _gated2, _pre2, page_type=job.page_type, bar_keys=bar_keys)
    except Exception as exc:
        return _decline("rerun_error", stage="rejudge", error=str(exc)[:300])
    if bar2:
        return _decline("rerun_failed", rejudge_bar=bar2[:200])
    # ── Adopt: keep COMPLETED, re-point, mark, dispose, continue ────────
    job.output_file = matched
    _adopt_note = f"{FINALIZE_REARM_MARKER} degraded first run replaced by re-run"
    job.error_message = ((job.error_message or "") + "\n" + _adopt_note).strip()
    _mark_notes(_adopt_note)
    _admit("adopted", output_key=matched, rows=len(_gated2 or []),
           budget_seconds=round(budget, 1))
    _dispose()
    return True


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════


def _generate_slug(url: str) -> str:
    """Derive a filesystem-safe slug from a URL's hostname."""
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    # Strip ``www.`` prefix and port number.
    domain = domain.replace("www.", "").split(":")[0]
    slug = ""
    for ch in domain:
        if ch.isalnum():
            slug += ch
        elif ch in (".", "-"):
            slug += "-"
        else:
            slug += "-"
    return slug.strip("-")


def _graph_is_interrupted(graph: Any, config: dict[str, Any]) -> bool:
    """Check whether the compiled graph is paused at an interrupt."""
    try:
        snapshot = graph.get_state(config)
        for task in getattr(snapshot, "tasks", []):
            if getattr(task, "interrupts", None):
                return True
    except Exception as exc:
        logger.debug("Could not check interrupt state: %s", exc)
    return False


# ═══════════════════════════════════════════════════════════════════════════
# Stuck-job watchdog
# ═══════════════════════════════════════════════════════════════════════════

STUCK_JOB_ACTIVITY_TIMEOUT_MINUTES = 30
# [jobs 79/80] A task that Celery still reports ACTIVE is alive — log silence
# then means a long quiet phase (browser run, probe ladder), not a corpse.
# Only revoke such a task after a much longer silence: the wedge backstop.
ACTIVE_SILENCE_REVOKE_MINUTES = 90
# [wave-53 job-538] Total silence — [HEARTBEAT] rows included — for this many
# minutes while the task still reports ACTIVE means the worker child PROCESS
# deadlocked (a live phase emits a row at least every 300s). Killed by the
# deadman in cleanup_stuck_jobs instead of aging to the 90-min backstop: 538
# lost 109 min and a worker slot exactly this way.
FROZEN_CHILD_SILENCE_MINUTES = 15
# [wave-55 M7] A task Celery proves absent fails on this much silence instead
# of waiting out the full window — the docstring always promised an immediate
# fail for an absent task; job 1222's corpse waited it anyway.
LIVENESS_FAST_PATH_IDLE_MINUTES = 5
# [wave-55 H2 job-1222] Ground truth for "who is in the cluster". The second
# probe (below) compares the active() answerers to the ping() answerers — but
# a worker too saturated to answer EITHER probe validates the partial reply,
# and "runs nowhere" is concluded about a task that worker may own. Membership
# closes it: an absent verdict now needs every member to have answered.
CELERY_KNOWN_WORKERS_ENV = "CELERY_KNOWN_WORKERS"
WORKER_SIGHTING_CACHE_KEY = "scraper:watchdog:worker-sightings"
# A worker silent this long leaves the membership: it is a scaled-down node,
# not a missing answer (and must not pin every verdict to unknown forever).
WORKER_SIGHTING_TTL_SECONDS = 6 * 3600


def _known_worker_names() -> frozenset:
    """Workers the deployment names explicitly, or nothing.

    No worker inventory exists in settings/queue config (queues name queues,
    not nodes), so the list is opt-in: ``CELERY_KNOWN_WORKERS`` as a
    comma-separated set of celery worker names, e.g.
    ``celery@abc123,celery@def456``.
    """
    raw = os.environ.get(CELERY_KNOWN_WORKERS_ENV, "")
    return frozenset(w.strip() for w in raw.split(",") if w.strip())


def _record_cluster_sighting(worker_names) -> None:
    """Remember who answered this tick's probe (the watchdog calls it once per
    run). Workers that answer at all are the membership a later tick checks
    its verdict against when the deployment pins no list. Backed by the Django
    cache: shared when the deployment points CACHES at Redis, otherwise
    per-process (each watchdog pool child accrues its own history)."""
    names = {n for n in (worker_names or ()) if n}
    if not names:
        return
    try:
        from django.core.cache import cache

        now = time.time()
        seen = {
            name: stamp
            for name, stamp in (
                cache.get(WORKER_SIGHTING_CACHE_KEY) or {}
            ).items()
            if now - stamp < WORKER_SIGHTING_TTL_SECONDS
        }
        seen.update({name: now for name in names})
        cache.set(WORKER_SIGHTING_CACHE_KEY, seen, WORKER_SIGHTING_TTL_SECONDS)
    except Exception as exc:
        logger.debug("worker sighting cache unavailable: %s", exc)


def _cluster_membership() -> frozenset:
    """Who the cluster is believed to hold — empty when nothing grounds it.

    The env list wins; the sighting history is the derived fallback and is a
    LOWER BOUND: a worker that has never answered any probe is invisible to
    it, so an absence verdict from an ungrounded membership is treated as
    unproven by the caller (see ``_provably_absent``).
    """
    known = _known_worker_names()
    if known:
        return known
    try:
        from django.core.cache import cache

        seen = cache.get(WORKER_SIGHTING_CACHE_KEY) or {}
    except Exception:
        return frozenset()
    now = time.time()
    return frozenset(
        name
        for name, stamp in (seen or {}).items()
        if now - stamp < WORKER_SIGHTING_TTL_SECONDS
    )


def _provably_absent(task_id: str) -> bool:
    """[wave-55 M7] Absence the watchdog may act on immediately.

    ``_task_liveness`` returning ``absent`` is the probes' opinion; when the
    membership is ungrounded (no env list, no sighting history yet — a fresh
    boot) that opinion is exactly the pre-wave-55 evidence, and the silence
    rule still owns the verdict.
    """
    return bool(_cluster_membership()) and _task_liveness(task_id) == "absent"


def _ping_answerers() -> list:
    """Worker names that answered a ping broadcast, or [] when none did."""
    try:
        from celery import current_app

        reply = current_app.control.inspect(timeout=5.0).ping()
    except Exception:
        return []
    return list(reply.keys()) if isinstance(reply, dict) else []


def _task_liveness(task_id: str) -> str:
    """Is this Celery task executing anywhere? ``active`` / ``absent`` /
    ``unknown``.

    [jobs 79/80] Log silence is NOT proof of death: both re-drive tasks had
    their worker children destroyed at ~14:00:01 (probable container OOM),
    and the watchdog's 14:38 revoke was post-mortem cleanup mislabelled as a
    hung scrape. Asking Celery which tasks are actually running turns
    "silent" into a real discriminator:

    - ``absent``  — workers REPLIED and the task runs nowhere → the worker
      child is gone (``acks_late=False`` → no redelivery); fail immediately
      with an honest message instead of waiting out the silence rule.
      [wave-14 job-133] ``absent`` is only trusted when the SAME worker set
      also answers a second probe: a partial inspect reply (one PidBox —
      often just the events pool's self-reply — answering ``active()`` while
      the pool holding the task is too busy to respond) is indistinguishable
      from a complete "runs nowhere" answer. When the probe sets disagree,
      the verdict degrades to ``unknown`` and the caller falls back to the
      silence rule instead of revoking a live run.
      [wave-55 job-1222] And when the two sets AGREE but a member of the
      cluster answered NEITHER probe, the agreement is worthless: the free
      worker validates itself. ``absent`` therefore also requires the
      answering set to cover ``_cluster_membership`` — a silent member means
      ``unknown``.
    - ``active``  — a worker owns the task; silence means a long quiet
      phase. The caller only revokes past ``ACTIVE_SILENCE_REVOKE_MINUTES``.
    - ``unknown`` — inspect failed, no worker replied, or a cluster member
      missed both probes. No evidence either way — the caller falls back to
      the silence rule.
    """
    if not task_id:
        return "unknown"
    try:
        from celery import current_app

        insp = current_app.control.inspect(timeout=5.0)
        reply = insp.active()
    except Exception:
        return "unknown"
    if reply is None:
        # Nobody answered — NOT evidence the task is gone.
        return "unknown"
    for worker_tasks in reply.values():
        for t in worker_tasks or ():
            if isinstance(t, dict) and t.get("id") == task_id:
                return "active"
    # Not in any reported active set — but a PARTIAL reply is not proof. Ask
    # a second probe: only if the same workers that answered active() also
    # answer ping() do we trust "runs nowhere".
    try:
        ping = insp.ping()
    except Exception:
        return "unknown"
    answering = set(reply.keys())
    if ping is None or set(ping.keys()) != answering:
        return "unknown"
    # [wave-55 job-1222] Third leg: agreement between two probes that both
    # missed a member is still a partial answer. The unseen member may be the
    # one holding the task.
    known = _cluster_membership()
    if known and not known.issubset(answering):
        logger.info(
            "liveness probe answered by %s but cluster membership includes %s "
            "— verdict unknown, not absent",
            sorted(answering),
            sorted(known - answering),
        )
        return "unknown"
    return "absent"


def _fail_stuck_job(job: ScrapeJob, task_id: str, error_msg: str) -> None:
    """The shared kill tail: stamp the row, reclaim the slot, publish.

    Every verdict arm funnels here so a row cannot be failed without its
    celery task being revoked and browser_service told.
    """
    job.status = ScrapeJob.STATUS_FAILED
    job.error_message = error_msg
    job.completed_at = timezone.now()
    job.save(update_fields=["status", "error_message", "completed_at"])

    if task_id:
        try:
            from celery import current_app

            current_app.control.revoke(task_id, terminate=True, signal="SIGKILL")
            logger.info(
                "Stuck job %d: revoked celery task %s (terminate)",
                job.id,
                task_id,
            )
        except Exception as exc:
            logger.warning("Stuck job %d: revoke failed: %s", job.id, exc)

    # [wave-14] The celery revoke kills THIS worker's task — but the wedge
    # is often the /scrape SUBPROCESS inside browser_service, which has no
    # celery parent and would keep burning the shared Scraper Chrome until
    # its own timeout. Cancel it by job id (lock-free, short timeout, never
    # raises). Runs AFTER the job is marked FAILED so a wedge that already
    # ended still just gets an honest "nothing in flight".
    try:
        from agents.tools.browser_http import cancel_scrape

        _cancel = cancel_scrape(job.id)
        if _cancel.get("requested") is False and _cancel.get("error"):
            logger.warning(
                "Stuck job %d: browser_service cancel unavailable: %s",
                job.id,
                _cancel["error"],
            )
        elif _cancel.get("flagged"):
            logger.info(
                "Stuck job %d: browser_service cancelled run(s) %s",
                job.id,
                _cancel.get("flagged"),
            )
    except Exception as exc:
        logger.warning("Stuck job %d: browser_service cancel failed: %s", job.id, exc)

    Step.objects.filter(
        job=job, status__in=(Step.STATUS_RUNNING, Step.STATUS_PENDING)
    ).update(
        status=Step.STATUS_FAILED,
        completed_at=timezone.now(),
    )

    _publish_job_status(job.id, ScrapeJob.STATUS_FAILED)


def _absent_error_msg(task_id: str, idle_minutes: int) -> str:
    """The honest "worker process lost" message, with the ACTUAL broker
    config instead of a hardcoded assumption."""
    try:
        from celery import current_app as _celery_app

        _acks_late = bool(_celery_app.conf.task_acks_late)
    except Exception:
        _acks_late = False
    _redelivery = (
        "acks_late=True — a broker redelivery may still re-run it"
        if _acks_late
        else "acks_late=False means no redelivery"
    )
    return (
        f"Worker process lost: celery task {task_id} is not active "
        f"on any worker (silent {idle_minutes} min; {_redelivery}). "
        f"Failed by the stuck-job watchdog."
    )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-67 Q4] Admission gate — park-not-kill for walled sites
# ═══════════════════════════════════════════════════════════════════════════

# [wave-67 review m3] The park TTL lives in scraper.admission next to
# admission_site_parked — the scheduler's candidate skip and the resumer's
# fail-after-TTL must share one number.
ADMISSION_FULL_REPROBE_AFTER_S = 6 * 3600
ADMISSION_RESUME_BATCH = 2


def _admission_conviction_probe(url: str, job_id: int = 0) -> dict:
    """Out-of-band full-ladder probe for the admission verdict. NEVER raises
    — a transport/dependency failure returns an unconvictable dict (empty
    census → the classifier degrades to not-convicted)."""
    try:
        from agents.tools.probe_tools import run_probe_with_captcha_check

        return run_probe_with_captcha_check(url, render_js=True, job_id=job_id) or {}
    except Exception as exc:
        logger.warning(
            "Job %d: admission probe transport failure (%s) — not convicting",
            job_id, exc,
        )
        return {"success": False, "rung_outcomes": [], "error": str(exc)[:300]}


def _host_has_completed_job(url: str) -> bool:
    """A host with a COMPLETED job is canary-proven — its wall state is
    known-workable and the graph's own ladder owns it. No admission probe."""
    from urllib.parse import urlparse

    from django.db.models import Q

    try:
        host = (urlparse(url).netloc or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return ScrapeJob.objects.filter(status=ScrapeJob.STATUS_COMPLETED).filter(
        Q(url__istartswith=f"http://{host}/")
        | Q(url__istartswith=f"https://{host}/")
    ).exists()


def _admission_gate(job: ScrapeJob, rescrape: bool = False) -> bool:
    """Judge a first-generation submission BEFORE the claim. Returns True
    when the row was PARKED (the caller returns; resume_parked_jobs owns the
    re-drive). Degrades to False (proceed exactly as today) on every
    ambiguity — the gate never blocks a submission on a guess."""
    try:
        import os as _os

        if _os.environ.get("ADMISSION_PROBE_ENABLED", "1") != "1":
            return False
        if rescrape or job.admission_override:
            return False
        if job.status != ScrapeJob.STATUS_PENDING or job.redispatch_count:
            return False  # redeliveries / re-drives / resumes already survived entry
        if _host_has_completed_job(job.url):
            return False
        from .admission import admission_conviction

        probe = _admission_conviction_probe(job.url, job_id=job.id)
        convicted, reason = admission_conviction(probe)
        if not convicted:
            # [wave-73 fix-5] The gate just walked the FULL ladder and is
            # about to discard it — check_accessibility re-walks the identical
            # ladder seconds later (Row 92b: ~75s of hopeless-site waste per
            # job). Stash it; the graph consumes it once, fresh-TTL guarded.
            if probe.get("rung_outcomes"):
                try:
                    from agents.tools.probe_tools import stash_admission_probe

                    stash_admission_probe(job.url, job.id, probe)
                except Exception:
                    pass
            logger.info(
                "Job %d: admission probe not convicted (%s) — proceeding",
                job.id, reason or "n/a",
            )
            return False
        n_rungs = len(probe.get("rung_outcomes") or [])
        updated = ScrapeJob.objects.filter(
            pk=job.pk, status=ScrapeJob.STATUS_PENDING
        ).update(
            status=ScrapeJob.STATUS_PARKED,
            error_message=(
                f"[admission] wall detected at submission — all {n_rungs} "
                f"probe rungs challenged ({str(reason)[:200]}). Park-not-kill: "
                f"the re-probe beat retries cheaply and auto-promotes when "
                f"the wall lifts; honest FAILED after the 24h TTL."
            ),
            last_parked_at=float(time.time()),
        )
        if not updated:
            return False
        logger.warning("Job %d: [ADMISSION-PARK] %s", job.id, reason)
        _publish_job_status(job.id, ScrapeJob.STATUS_PARKED)
        return True
    except Exception as exc:
        logger.warning(
            "Job %d: admission gate errored (%s) — proceeding", job.id, exc
        )
        return False


def _parked_site_probe(url: str, job_id: int = 0, full: bool = False) -> dict:
    """The re-probe behind a park: CHEAP single rung (direct_http) while the
    park is young; the full conviction ladder once it is old enough that a
    browser-only wall-lift matters. NEVER raises."""
    if full:
        return _admission_conviction_probe(url, job_id=job_id)
    try:
        from agents.tools.probe_tools import probe_single_rung

        return probe_single_rung(url, "direct_http", job_id=job_id) or {}
    except Exception as exc:
        logger.warning(
            "Job %d: parked-site re-probe failed (%s) — staying parked",
            job_id, exc,
        )
        return {"success": False, "error": str(exc)[:300]}


@shared_task
def resume_parked_jobs() -> None:
    """[wave-67 Q4] Beat resumer for admission-parked rows.

    Oldest-first batch per tick (beat cadence 15min = the ≤15min re-probe
    plan): TTL-expired rows convert to an honest FAILED; live rows re-probe
    (cheap single rung, full ladder after 6h) and AUTO-PROMOTE on any method
    success. Closes with one canary re-probe of the most recently-completed
    host judged by the SAME conviction rule — the measured false-positive
    rate the pass-rate scoreboard needs.
    """
    if os.environ.get("ADMISSION_RESUME_ENABLED", "1") != "1":
        return
    now = time.time()
    promoted = 0
    failed_ttl = 0
    rows = list(
        ScrapeJob.objects.filter(status=ScrapeJob.STATUS_PARKED)
        .order_by("last_parked_at")
        .values("id", "url", "last_parked_at")[:ADMISSION_RESUME_BATCH]
    )
    for row in rows:
        try:
            job = ScrapeJob.objects.get(pk=row["id"])
            age_s = now - float(job.last_parked_at or now)
            if age_s > ADMISSION_PARK_TTL_S:
                _fail_stuck_job(
                    job, "",
                    "[admission] wall persisted past the 24h TTL — the "
                    "re-probe beat never saw it lift. Park converted to an "
                    "honest FAILED.",
                )
                failed_ttl += 1
                continue
            full = age_s >= ADMISSION_FULL_REPROBE_AFTER_S
            result = _parked_site_probe(job.url, job_id=job.id, full=full)
            if result.get("success"):
                updated = ScrapeJob.objects.filter(
                    pk=job.pk, status=ScrapeJob.STATUS_PARKED
                ).update(
                    status=ScrapeJob.STATUS_PENDING,
                    error_message="",
                    # [wave-93.1 W93.1-5] promote ⇒ fresh episode: clear any
                    # stale prior-episode completed_at (the prod-2647 latch).
                    completed_at=None,
                )
                if updated:
                    promoted += 1
                    logger.warning(
                        "Job %d: [ADMISSION-PROMOTE] wall lifted (age %.1fh) "
                        "— re-queued", job.id, age_s / 3600,
                    )
                    _publish_job_status(job.id, ScrapeJob.STATUS_PENDING)
                    try:
                        dispatch_scrape_job(job.id, rescrape=_reuse_eligible(job))
                    except Exception as exc:
                        logger.error(
                            "Job %d: admission promote dispatch failed (%s) — "
                            "the redispatch sweep owns the clean PENDING row",
                            job.id, exc,
                        )
            else:
                logger.info(
                    "Job %d: parked re-probe still walled (age %.1fh, full=%s)",
                    job.id, age_s / 3600, full,
                )
        except Exception as exc:
            logger.warning(
                "Job %d: parked-row resume errored (%s) — skipping",
                row.get("id"), exc,
            )
    if promoted or failed_ttl:
        logger.warning(
            "Admission resumer: promoted %d, TTL-failed %d, batch %d",
            promoted, failed_ttl, len(rows),
        )
    _admission_canary()


def _admission_canary() -> None:
    """One recently-completed host re-judged by the SAME conviction rule,
    logged per tick — a convicted canary is a MEASURED false positive (the
    classifier's unmeasured-error guard). Telemetry only; never acts."""
    try:
        from .admission import admission_conviction

        recent = (
            ScrapeJob.objects.filter(status=ScrapeJob.STATUS_COMPLETED)
            .order_by("-completed_at")
            .values("id", "url")
            .first()
        )
        if not recent:
            return
        probe = _admission_conviction_probe(recent["url"], job_id=recent["id"])
        convicted, reason = admission_conviction(probe)
        logger.info(
            "[ADMISSION-CANARY] host probe convicted=%s (%s) — job %d",
            convicted, reason or "n/a", recent["id"],
        )
    except Exception as exc:
        logger.debug("admission canary skipped: %s", exc)


def _redrive_pre_graph_job(job: ScrapeJob, task_id: str) -> bool:
    """[wave-67 Q5] Re-queue a provably pre-graph dead child: atomic
    RUNNING→PENDING (a live re-claim wins the race), counter bumped with F(),
    stale task id revoked + cleared (restores the redispatch sweep's ""
    signature), then re-dispatch through the standard helper. A broker hiccup
    on the dispatch leaves a clean PENDING/"" row the sweep owns — never a
    crash."""
    from django.db.models import F

    n = job.redrive_count + 1
    updated = ScrapeJob.objects.filter(
        id=job.id, status=ScrapeJob.STATUS_RUNNING
    ).update(
        status=ScrapeJob.STATUS_PENDING,
        redrive_count=F("redrive_count") + 1,
        celery_task_id="",
        started_at=None,
        completed_at=None,
        error_message=(
            f"[auto re-drive {n}/{PRE_GRAPH_REDRIVE_CAP}] worker died before "
            f"graph start (no logs, task provably gone) — re-queued "
            f"automatically."
        ),
    )
    if not updated:
        logger.warning(
            "Stuck job %d: re-drive lost the race (row no longer RUNNING) — "
            "skipping", job.id,
        )
        return False
    if task_id:
        try:
            from celery import current_app

            current_app.control.revoke(task_id, terminate=True, signal="SIGKILL")
        except Exception as exc:
            logger.warning("Stuck job %d: re-drive revoke failed: %s", job.id, exc)
    logger.warning(
        "Stuck job %d: pre-graph auto re-drive %d/%d (task %s provably gone, "
        "zero graph activity) — re-queued PENDING",
        job.id, n, PRE_GRAPH_REDRIVE_CAP, task_id or "n/a",
    )
    try:
        dispatch_scrape_job(job.id)
    except Exception as exc:
        logger.error(
            "Stuck job %d: re-drive dispatch failed (%s) — the redispatch "
            "sweep owns the clean PENDING row", job.id, exc,
        )
    return True


@shared_task
def cleanup_stuck_jobs() -> None:
    """Detect and fail jobs whose worker has crashed (no recent activity).

    A healthy running job continuously produces SessionLog entries (tool
    calls, LLM responses).  If there are no new entries for longer than
    ``STUCK_JOB_ACTIVITY_TIMEOUT_MINUTES``, the worker almost certainly
    crashed (OOM, segfault, etc.) and the job must be manually marked
    as failed — otherwise it stays RUNNING forever.

    Silence alone is no longer the verdict ([jobs 79/80]): before revoking,
    ``_task_liveness`` asks Celery whether the task still executes. A
    PROVABLY ``absent`` task fails immediately with an honest "worker process
    lost" message — [wave-55 M7] immediately means without waiting out the
    window, which job 1222's corpse did (08:26:52 → 08:57:13); an ``active``
    task is left alone until the much longer wedge backstop, since silence
    there means a long quiet phase, not a corpse; an ``unknown`` task is
    keep-waiting too — no evidence is not a corpse.

    Jobs in WAITING_APPROVAL are untouched — they are genuinely waiting
    for human input.
    """
    from scraper.models import SessionLog

    threshold = timezone.now() - timezone.timedelta(
        minutes=STUCK_JOB_ACTIVITY_TIMEOUT_MINUTES
    )
    stuck_jobs = ScrapeJob.objects.filter(
        status=ScrapeJob.STATUS_RUNNING,
    )

    # [wave-55 H2] Membership feed: one cheap broadcast per tick records who
    # is answering right now, so a later tick can tell "one of two workers
    # went quiet" from "this is the whole cluster". It runs before the idle
    # short-circuit below — the history has to be warm BEFORE the first stuck
    # row appears, or that tick's verdict is ungrounded.
    _record_cluster_sighting(_ping_answerers())

    if not stuck_jobs.exists():
        return

    failed = 0
    redriven = 0
    _exec_lock_for_watchdog = JobExecutionLock()
    for job in stuck_jobs:
        _task_id = getattr(job, "celery_task_id", "") or ""
        # [wave-15 R1] A row claimed by celery but killed BEFORE the graph
        # started is provably pre-graph: RUNNING + started_at=None (stamped
        # only when _run_graph_job begins) + zero SessionLog rows of any kind
        # (probes and heartbeats included). The silence rule below reaches it
        # only via the created_at fallback (~30+ min) and then mislabels it
        # "worker process lost" from a liveness probe; fail it on first
        # sighting past a short grace instead. The grace keeps a just-claimed
        # job safe — it looks identical for its first seconds, but
        # _run_graph_job stamps started_at within moments of the claim.
        #
        # [wave-55 H2 job-1222] The shape is the CANDIDATE set, not the
        # verdict: a live child looks identical until it stamps started_at,
        # and 1222's was 5.3 ms from doing exactly that when the fast-fail
        # killed it. The probe decides — absent (the worker process is gone)
        # fails, active or unknown falls back to the ladder and keeps
        # waiting. A row with no task id has nothing to probe and no evidence
        # either way, so the ladder owns it too (its backstop still ends it).
        _pre_graph_age = int(
            (timezone.now() - job.created_at).total_seconds()
        )
        _pre_graph = False
        if (
            job.started_at is None
            and not SessionLog.objects.filter(job=job).exists()
            and _pre_graph_age > PRE_GRAPH_FAIL_GRACE_SECONDS
        ):
            if not _task_id:
                logger.warning(
                    "Stuck job %d: pre-graph shaped %ds after claim but carries "
                    "no celery task id — nothing to probe, the silence ladder "
                    "keeps it",
                    job.id,
                    _pre_graph_age,
                )
            elif _task_liveness(_task_id) == "absent":
                _pre_graph = True
            else:
                logger.warning(
                    "Stuck job %d: pre-graph shaped %ds after claim but celery "
                    "task %s is not provably gone — not failing (the child may "
                    "be alive between the claim and its started_at stamp)",
                    job.id,
                    _pre_graph_age,
                    _task_id,
                )
                continue
        # [wave-56b F8, re-ordered per critique] A live execution renews its
        # lock every JOB_EXEC_LOCK_RENEW_S — the row is RUNNING because a
        # graph IS running. This skip sits AFTER the pre-graph probe above:
        # a dead task cannot renew, so a held key under a provably-absent
        # task is ≤JOB_EXEC_LOCK_TTL_S stale and the fast-fail owns it
        # instead of waiting out the TTL. Anything still held here is a live
        # run — silence means a quiet phase, not a corpse.
        if _exec_lock_for_watchdog.is_held(job.id):
            logger.info(
                "Stuck job %d: execution lock held — live run, skipping "
                "stuck-job verdict", job.id,
            )
            continue
        if _pre_graph:
            # [wave-67 Q5] The T1 belt first: a fresh worker-alive beat means
            # a LIVE child the celery inspect cannot see between the claim and
            # the started_at stamp (the 1222 shape) — keep it.
            if _worker_alive_recent(job.id):
                logger.warning(
                    "Stuck job %d: pre-graph shaped but the worker-alive beat "
                    "is fresh — a live child, keeping it",
                    job.id,
                )
                continue
            # [wave-67 Q5] A provably-absent child with ZERO graph activity is
            # structurally safe to re-drive: zero nodes ran, so there is no
            # checkpoint to corrupt and no scrape subprocess to orphan (1396:
            # 3.5h of queue spent on a child that died seconds after the
            # claim). Re-queue PENDING — cap 2, then the honest fast-fail
            # keeps its verdict.
            if job.redrive_count >= PRE_GRAPH_REDRIVE_CAP:
                error_msg = (
                    f"Job was claimed by celery task {_task_id} but never "
                    f"started the graph (no started_at and no session logs "
                    f"after {PRE_GRAPH_FAIL_GRACE_SECONDS}s grace); "
                    f"{PRE_GRAPH_REDRIVE_CAP} automatic pre-graph re-drives "
                    f"did not reach graph start. Failed by the stuck-job "
                    f"watchdog (pre-graph, re-drives exhausted)."
                )
                logger.error(
                    "Stuck job %d: pre-graph fast-fail (age %ds, task %s, "
                    "re-drives exhausted at cap %d)",
                    job.id,
                    _pre_graph_age,
                    _task_id,
                    PRE_GRAPH_REDRIVE_CAP,
                )
                _liveness = "pre-graph"
                idle_minutes = _pre_graph_age // 60
            else:
                if _redrive_pre_graph_job(job, _task_id):
                    redriven += 1
                continue
        else:
            latest_activity_qs = (
                SessionLog.objects
                .filter(job=job)
                .exclude(content__startswith="[HEARTBEAT]")
                .exclude(content__startswith="[PROBE]")
                .order_by("-created_at")
            )
            if latest_activity_qs.exists():
                last_activity = latest_activity_qs.first().created_at
            else:
                # started_at can be None (shell-dispatched/test rows);
                # created_at is always set — fall back rather than crash the
                # watchdog
                last_activity = job.started_at or job.created_at

            if last_activity >= threshold:
                # [wave-55 M7] The silence rule is a WAIT, not a verdict — a
                # legitimately quiet-but-alive run must not be probed into
                # one. PROVABLE absence is different: every member of the
                # cluster answered and the task is in nobody's active set,
                # so the row is already a corpse and the window is pure
                # delay. Bounded by LIVENESS_FAST_PATH_IDLE_MINUTES so a
                # freshly active row costs no probe at all.
                idle_now = int(
                    (timezone.now() - last_activity).total_seconds() / 60
                )
                if (
                    idle_now < LIVENESS_FAST_PATH_IDLE_MINUTES
                    or not _provably_absent(_task_id)
                ):
                    continue
                logger.error(
                    "Stuck job %d: liveness=absent (provable), no activity for "
                    "%d min (last: %s) — failing now instead of waiting out "
                    "the %d min window",
                    job.id,
                    idle_now,
                    last_activity.isoformat(timespec="seconds"),
                    STUCK_JOB_ACTIVITY_TIMEOUT_MINUTES,
                )
                _fail_stuck_job(job, _task_id, _absent_error_msg(_task_id, idle_now))
                failed += 1
                continue

            idle_minutes = int(
                (timezone.now() - last_activity).total_seconds() / 60
            )

            # [wave-53 job-538] Frozen-child deadman. A live phase emits a
            # SessionLog row at least every 300s ([HEARTBEAT] during agent
            # phases, [EXEC-ALIVE] during execution, [TOOL]/[PROBE] rows
            # otherwise), so when the newest row of ANY kind is as stale as
            # the activity-filtered one, the worker child PROCESS has frozen:
            # every in-process defense (httpx read timeout, no-chunk watchdog,
            # the 900s invocation join, heartbeat Timers) executes no Python in
            # a deadlocked process — 538 lost 109 min and a worker slot to
            # exactly this while Celery's parent kept reporting the task
            # ACTIVE. This check must sit BEFORE the ACTIVE grace below: the
            # grace is sized for quiet-but-alive phases, which by construction
            # keep beating.
            _frozen_msg = None
            if idle_minutes >= FROZEN_CHILD_SILENCE_MINUTES:
                _last_any = (
                    SessionLog.objects.filter(job=job)
                    .order_by("-created_at")
                    .first()
                )
                _idle_any = (
                    int(
                        (timezone.now() - _last_any.created_at).total_seconds()
                        / 60
                    )
                    if _last_any is not None
                    else idle_minutes
                )
                if _idle_any >= FROZEN_CHILD_SILENCE_MINUTES:
                    _liveness = _task_liveness(_task_id)
                    if _liveness == "active":
                        _frozen_msg = (
                            f"Worker child frozen: no SessionLog activity of "
                            f"any kind (heartbeats included) for {_idle_any} "
                            f"min while the celery task still reports ACTIVE — "
                            f"a live phase emits a row at least every 300s, so "
                            f"total silence means the child process deadlocked "
                            f"and no in-process timer can fire. Revoked to "
                            f"reclaim the slot."
                        )
                        idle_minutes = _idle_any
                        logger.error(
                            "Stuck job %d: FROZEN CHILD — no rows at all "
                            "(heartbeats included) for %d min, task %s still "
                            "reports ACTIVE; revoking",
                            job.id, _idle_any, _task_id,
                        )

            if _frozen_msg is None:
                if last_activity >= threshold:
                    continue

                # Liveness check BEFORE revoking ([jobs 79/80] class): silent ≠ dead.
                _liveness = _task_liveness(_task_id)
                # [wave-55 H2] ``unknown`` keeps waiting like ``active`` does:
                # a saturated pool that answers no probe is no evidence the
                # task is gone, and the old caller revoked it anyway. The
                # wedge backstop below still ends the row.
                if (
                    _liveness in ("active", "unknown")
                    and idle_minutes < ACTIVE_SILENCE_REVOKE_MINUTES
                ):
                    logger.warning(
                        "Stuck job %d: silent %d min but celery task %s is %s — "
                        "not revoking (%s)",
                        job.id, idle_minutes, _task_id, _liveness,
                        (
                            "long quiet phase, not a corpse"
                            if _liveness == "active"
                            else "no evidence either way, not a corpse"
                        ),
                    )
                    continue

                # Actually terminate the Celery task, not just the DB row. Without
                # this, the worker keeps running the hung graph (LLM-phase hangs,
                # abandoned agent threads, an in-process 200-page discovery loop)
                # while the DB row says failed — the worker slot stays occupied
                # until the (separate) task time_limit backstop fires.
                # terminate=True + SIGKILL reclaims it.
                #
                # ORDER: mark the job FAILED BEFORE revoking. Under acks_late (if
                # enabled) the terminated task is redelivered, and the entry claim
                # (1.1) skips redelivery while status==RUNNING — so marking FAILED
                # first lets the redelivery resume from the langgraph checkpoint
                # instead of being silently dropped (and the job stuck RUNNING
                # forever). Harmless when acks_late is off (today's default).
                if _liveness == "absent":
                    error_msg = _absent_error_msg(_task_id, idle_minutes)
                elif _liveness == "active":
                    error_msg = (
                        f"No activity for {idle_minutes} min while the task still "
                        f"reports ACTIVE — treated as wedged (stalled agent phase "
                        f"or hung scrape); celery task revoked."
                    )
                else:
                    error_msg = (
                        f"No activity for {idle_minutes} min — job appears hung "
                        f"(stalled agent phase or wedged scrape); celery task "
                        f"revoked."
                    )
                logger.error(
                    "Stuck job %d: liveness=%s, no activity for %d min (last: %s), "
                    "marking failed + revoking",
                    job.id,
                    _liveness,
                    idle_minutes,
                    last_activity.isoformat(timespec="seconds"),
                )
            else:
                # [wave-53 job-538] The deadman already named the verdict.
                _liveness = "frozen-child"
                error_msg = _frozen_msg
        _fail_stuck_job(job, _task_id, error_msg)
        failed += 1

    if redriven:
        logger.warning(
            "Stuck-job watchdog: re-drove %d pre-graph dead-child job(s) "
            "([wave-67 Q5])", redriven,
        )
    if failed:
        logger.warning("Stuck-job watchdog: marked %d job(s) as failed", failed)
    # [wave-67 Q3] The micro lane's consumer-guard inverse: a worker that
    # died AFTER tasks were published to its queue. Rows stranded there are
    # invisible to the abandoned-PENDING sweep (their task id is stamped) —
    # this arm owns them.
    _rescue_micro_stranded_jobs()


MICRO_RESCUE_BATCH = 5


def _rescue_micro_stranded_jobs() -> None:
    """[wave-67 Q3] Re-publish tasks stranded in the micro queue to main.

    Fires only when the micro heartbeat is STALE (dead worker — a live one
    owns its queue). Each stranded row is rescued under a FRESH task id,
    stamped on the row atomically BEFORE the re-publish: the stale message,
    if a zombie later consumes it, now carries an id that mismatches the
    row at the wave-15 entry claim ("second, different dispatch") and is
    discarded — double-delivery is impossible by construction. A failed
    re-publish leaves the row exactly as found (still micro-stamped) for
    the next tick.
    """
    if _micro_worker_alive():
        return
    stranded = list(
        ScrapeJob.objects.filter(
            status=ScrapeJob.STATUS_PENDING,
            queue_name=MICRO_QUEUE,
        )
        .exclude(celery_task_id="")
        .order_by("id")[:MICRO_RESCUE_BATCH]
    )
    if not stranded:
        return
    rescued = 0
    for job in stranded:
        old_id = job.celery_task_id
        new_id = str(uuid4())
        stamped = ScrapeJob.objects.filter(
            pk=job.pk,
            queue_name=MICRO_QUEUE,
            celery_task_id=old_id,
        ).update(celery_task_id=new_id, queue_name="")
        if not stamped:
            continue  # lost the race — next tick re-reads the row
        try:
            run_scrape_task.apply_async(args=(job.id,), task_id=new_id)
        except Exception as exc:
            ScrapeJob.objects.filter(
                pk=job.pk, celery_task_id=new_id
            ).update(celery_task_id=old_id, queue_name=MICRO_QUEUE)
            logger.warning(
                "Job %d: micro-stranded rescue re-publish failed (%s) — "
                "row kept micro-stamped for the next tick",
                job.id, exc,
            )
            continue
        rescued += 1
        logger.warning(
            "[MICRO-QUEUE-STRANDED] Job %d re-published to the main queue "
            "under a fresh task id (stale micro heartbeat; old message %s "
            "renders inert at the entry claim)",
            job.id, old_id,
        )
    if rescued:
        logger.warning(
            "Micro-stranded rescue: re-queued %d job(s) to main "
            "([wave-67 Q3])", rescued,
        )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-35] DB retention — daily purge behind dead-end jobs
# ═══════════════════════════════════════════════════════════════════════════


@shared_task
def purge_retention() -> dict:
    """[wave-35] Daily retention sweep (beat: ``purge-retention``).

    Purges langgraph checkpoint rows + SessionLog/ToolCallLog/Step for
    failed/cancelled jobs past RETENTION_DAYS_FAILED (default 7) and
    completed jobs past RETENTION_DAYS_COMPLETED (default 30), and folds in
    expired django_session cleanup. Never touches parked/live statuses —
    resumable jobs need their checkpoints (see scraper/retention.py).
    [checkpoint-diet] Also deletes the checkpoint trio of completed/cancelled
    jobs past RETENTION_DIET_GRACE_HOURS (job rows + children stay).
    [railway-db-offload P1] A successful live sweep also attempts the
    guarded VACUUM FULL reclaim (retention._maybe_reclaim) in the same
    report.

    Workspace tombstones are swept by the separate ``sweep-workspace-trash``
    beat entry (scraper.retention.sweep_workspace_trash) — that FS lives on
    the worker volume, not here (wave-55 H13).
    """
    if not settings.RETENTION_ENABLED:
        return {"disabled": True}
    from scraper.retention import purge_retention as _sweep

    return _sweep(
        days_failed=settings.RETENTION_DAYS_FAILED,
        days_completed=settings.RETENTION_DAYS_COMPLETED,
    )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-16 B3] Dependency-park resumer
# ═══════════════════════════════════════════════════════════════════════════


# [wave-53 candidate 10] Provider-dead park: re-drive delay and cap. The
# owner spec: deaths become delays — re-drive 20-30 min later (25 chosen),
# max 2 re-drives, then finalize honestly.
PROVIDER_REDRIVE_DELAY_S = 1500
PROVIDER_REDRIVE_MAX = 2
PROVIDER_RESUME_BATCH = 2


@shared_task
def resume_provider_dead_jobs() -> dict:
    """Re-dispatch jobs parked on provider death, once the window reopens.

    The park (graph._park_provider_dead, the writer's provider-class double-
    death arm) stamps ``last_parked_at``; this beat task flips rows back to
    PENDING after ``PROVIDER_REDRIVE_DELAY_S`` (25 min) and re-dispatches
    through dispatch_scrape_job — the same re-entry path as a manual re-drive,
    so check_tracker's skip flags resume from the preserved probe/traverse/
    strategy artifacts instead of redoing analysis. Provider outages measured
    10-30 min on 2026-10-02 (7 writer deaths in 5 windows), so a 25-min delay
    lands most re-drives in a fresh window; the wave-52 in-job writer window
    gate covers the residual risk.

    Guardrails: count-capped (``PROVIDER_REDRIVE_MAX`` re-drives, then an
    honest FAILED — never an immortal park→flap loop), delay-gated per row,
    batch-capped oldest-first so a large park queue doesn't stampede the
    scrape pool, and each flip is claimed by status rowcount so a concurrent
    tick (or a manual cancel) can't double-dispatch.
    """
    parked = list(
        ScrapeJob.objects.filter(
            status=ScrapeJob.STATUS_PROVIDER_DEAD
        ).values("id", "redispatch_count", "last_parked_at").order_by("id")[
            :PROVIDER_RESUME_BATCH
        ]
    )
    if not parked:
        return {"resumed": 0, "reason": "none parked"}

    now = time.time()
    resumed: list[int] = []
    exhausted: list[int] = []
    waiting: list[int] = []
    for row in parked:
        job_id = row["id"]
        # Finalize rows already at the re-drive cap (a re-dispatched run that
        # dies provider-class again parks with the count already bumped).
        if (row["redispatch_count"] or 0) >= PROVIDER_REDRIVE_MAX:
            claimed = ScrapeJob.objects.filter(
                pk=job_id, status=ScrapeJob.STATUS_PROVIDER_DEAD
            ).update(
                status=ScrapeJob.STATUS_FAILED,
                error_message=(
                    "Provider-dead park exhausted "
                    f"({row['redispatch_count']} re-drives). Finalized "
                    "honestly — re-drive manually when the provider window "
                    "is stable."
                )[:4000],
                completed_at=timezone.now(),
            )
            if not claimed:
                continue
            logger.warning(
                "provider-park resumer: job %d EXHAUSTED %d re-drives — "
                "finalized failed", job_id, row["redispatch_count"],
            )
            _publish_job_status(job_id, ScrapeJob.STATUS_FAILED)
            exhausted.append(job_id)
            continue
        parked_at = row["last_parked_at"]
        if not parked_at or (now - parked_at) < PROVIDER_REDRIVE_DELAY_S:
            waiting.append(job_id)
            continue
        # Claim-by-rowcount: only a still-parked row may flip. A row that
        # changed underneath (manual cancel/re-drive) is skipped untouched.
        claimed = ScrapeJob.objects.filter(
            pk=job_id, status=ScrapeJob.STATUS_PROVIDER_DEAD
        ).update(
            status=ScrapeJob.STATUS_PENDING,
            redispatch_count=(row["redispatch_count"] or 0) + 1,
            # [wave-93.1 W93.1-5] promote ⇒ fresh episode (latch fix).
            completed_at=None,
        )
        if not claimed:
            continue
        try:
            job = ScrapeJob.objects.filter(pk=job_id).first()
            if job is None:
                logger.warning(
                    "provider-park resumer: job %d deleted between claim and "
                    "publish — nothing to drive", job_id,
                )
                continue
            # [wave-55 H4] The reuse decision rides the publish kwargs, so it
            # is re-derived here — a parked row would otherwise re-enter as a
            # full rebuild every time this resumer fires.
            dispatch_scrape_job(job_id, rescrape=_reuse_eligible(job))
            resumed.append(job_id)
            logger.info(
                "provider-park resumer: job %d re-dispatched "
                "(re-drive %d of %d, parked %.0f s)",
                job_id, (row["redispatch_count"] or 0) + 1,
                PROVIDER_REDRIVE_MAX, now - parked_at,
            )
        except Exception as exc:
            # dispatch_scrape_job reverts its task-id stamp on failure — put
            # the row back where the next tick can find it.
            ScrapeJob.objects.filter(
                pk=job_id, status=ScrapeJob.STATUS_PENDING
            ).update(status=ScrapeJob.STATUS_PROVIDER_DEAD)
            logger.warning(
                "provider-park resumer: job %d dispatch failed (%s) — "
                "still parked", job_id, exc,
            )
    return {
        "resumed": len(resumed), "jobs": resumed,
        "exhausted": exhausted, "waiting": waiting,
    }


@shared_task
def resume_browser_unavailable_jobs() -> dict:
    """Re-dispatch jobs parked on browser_service unavailability, once it's back.

    The park (check_accessibility → akamai/captcha precedent, but NON-terminal)
    ends the graph with STATUS_BROWSER_UNAVAILABLE when browser_service itself
    cannot serve — /health degraded or unreachable. This beat task is the other
    half: poll /health, and while it reports "ok", flip parked rows back to
    PENDING and dispatch them through dispatch_scrape_job (the same re-entry
    path as a manual re-drive — check_tracker's skip flags resume from the
    right phase instead of redoing analysis).

    Deliberately CONSERVATIVE: one /health sample gates the whole tick, batch
    capped (oldest first) so a large park queue doesn't stampede the worker
    pool, and each flip is claimed by status rowcount so a concurrent tick (or
    a manual cancel→failed of the same row) can't double-dispatch. A job that
    parks again after resume just parks again — flapping self-corrects when
    the gateway stays healthy long enough for a full run.
    """
    from django.conf import settings as _dj_settings

    if not getattr(_dj_settings, "BROWSER_RESUME_ENABLED", True):
        return {"resumed": 0, "reason": "disabled"}

    from agents.tools.browser_http import browser_service_strict_ok

    # [wave-33 T33-2] The RESUMER keeps the literal-"ok" gate: pre-flights may
    # proceed against a degraded-but-browsable gateway, but resuming parked
    # jobs into one is a choice, not a necessity — conservative by design.
    if not browser_service_strict_ok():
        return {"resumed": 0, "reason": "browser_service unhealthy"}

    from agents.tools.browser_http import BROWSER_RESUME_BATCH

    # [wave-37 W37-3b] Cumulative parked budget: park/resume exists to
    # survive SHORT outages, not to fund unbounded park→resume→park flapping
    # across repeated saturation windows. Past the budget, finalize honestly.
    budget = int(os.environ.get("PARKED_TIME_BUDGET_S", "7200"))

    parked = list(
        ScrapeJob.objects.filter(
            status=ScrapeJob.STATUS_BROWSER_UNAVAILABLE
        ).values("id", "parked_seconds", "last_parked_at").order_by("id")[
            :BROWSER_RESUME_BATCH
        ]
    )
    if not parked:
        return {"resumed": 0, "reason": "none parked"}

    resumed = []
    exhausted: list[dict] = []
    for row in parked:
        job_id = row["id"]
        # Current episode counts toward the budget even before it finishes.
        episode = max(0.0, time.time() - row["last_parked_at"]) if row["last_parked_at"] else 0.0
        total = (row["parked_seconds"] or 0) + episode
        if total >= budget:
            # Claim-by-rowcount finalize: only a still-parked row may flip.
            claimed = ScrapeJob.objects.filter(
                pk=job_id, status=ScrapeJob.STATUS_BROWSER_UNAVAILABLE
            ).update(
                status=ScrapeJob.STATUS_FAILED,
                error_message=(
                    f"Browser-service park budget exhausted ({int(total)}s "
                    f"cumulative across outages; budget {budget}s). Finalized "
                    f"honestly — re-drive manually when the service is stable."
                )[:4000],
                completed_at=timezone.now(),
            )
            if not claimed:
                continue
            logger.warning(
                "browser-park resumer: job %d EXHAUSTED park budget "
                "(%ds >= %ds) — finalized failed instead of re-dispatching",
                job_id, int(total), budget,
            )
            _publish_job_status(job_id, ScrapeJob.STATUS_FAILED)
            try:
                from scraper.models import Site

                job_url = ScrapeJob.objects.filter(pk=job_id).values_list(
                    "url", flat=True
                ).first()
                db_site = Site.objects.filter(url=(job_url or "").rstrip("/")).first()
                if db_site and db_site.status == "in_progress":
                    db_site.status = "failed"
                    db_site.save(update_fields=["status"])
            except Exception:
                pass
            exhausted.append({"job_id": job_id, "parked_seconds": int(total)})
            continue
        # Claim-by-rowcount: only a still-parked row may flip. A row that
        # changed underneath (manual cancel/re-drive) is skipped untouched.
        claimed = ScrapeJob.objects.filter(
            pk=job_id, status=ScrapeJob.STATUS_BROWSER_UNAVAILABLE
        ).update(
            status=ScrapeJob.STATUS_PENDING,
            parked_seconds=(row["parked_seconds"] or 0) + int(episode),
            last_parked_at=None,
            # [wave-93.1 W93.1-5] promote ⇒ fresh episode (latch fix).
            completed_at=None,
        )
        if not claimed:
            continue
        try:
            job = ScrapeJob.objects.filter(pk=job_id).first()
            if job is None:
                logger.warning(
                    "browser-park resumer: job %d deleted between claim and "
                    "publish — nothing to drive", job_id,
                )
                continue
            # [wave-55 H4] Same re-derivation as the provider-park resumer:
            # the decision lives only in the publish kwargs, never on the row.
            dispatch_scrape_job(job_id, rescrape=_reuse_eligible(job))
            resumed.append(job_id)
            logger.info(
                "browser-park resumer: job %d re-dispatched (browser_service healthy)",
                job_id,
            )
        except Exception as exc:
            # The row is PENDING with a stamped task id only if publish
            # succeeded; dispatch_scrape_job reverts the stamp on failure, so
            # put the row back where the next tick can find it.
            ScrapeJob.objects.filter(
                pk=job_id, status=ScrapeJob.STATUS_PENDING
            ).update(status=ScrapeJob.STATUS_BROWSER_UNAVAILABLE)
            logger.warning(
                "browser-park resumer: job %d dispatch failed (%s) — still parked",
                job_id, exc,
            )
    return {"resumed": len(resumed), "jobs": resumed, "exhausted": exhausted}


@shared_task
def redispatch_abandoned_pending() -> dict:
    """Recover PENDING rows that were never dispatched — ONE row per sweep.

    Signature (sound only with the 1.0 keystone, which stamps celery_task_id
    BEFORE publishing): ``status=PENDING ∧ celery_task_id=""`` means "created
    but the publish never happened or was rolled back". [wave-88] Ships
    default ON (REDISPATCH_SWEEP_ENABLED=false to kill): the wave-15
    precondition is met — every dispatch site goes through
    dispatch_scrape_job(), so "" is decidable and enabling cannot
    double-dispatch healthy queued rows. (The one deliberate non-helper
    publish, the wave-67 micro-rescue at _rescue_micro_stranded_jobs, stamps
    a FRESH id before republishing and never selects "" rows, so it cannot
    feed this signature.)

    Claims on the redispatch_count COUNTER, not the status: claiming by
    flipping status to RUNNING here would make the republished task's own
    entry claim (1.1) see RUNNING + no matching id and drop the recovery.
    Cap 2 → honest FAILED, so a permanently poison row can't loop forever.
    One row per sweep bounds the blast radius of a bad republish.

    Maintenance lock: checked BEFORE both active arms — including the
    exhausted honest-fail arm. A row held in maintenance looks exactly like a
    poison row (PENDING, no task id, older than the claim window,
    redispatch_count possibly ≥ cap); failing it while the operator is just
    holding the system would be the opposite of honest.
    """
    # Env gate FIRST: a disabled sweep must stay a no-op with ZERO db access
    # (wave-15 contract). The lock guard protects the ACTIVE arms below.
    if not getattr(settings, "REDISPATCH_SWEEP_ENABLED", False):
        return {"action": "disabled"}
    from .models import MaintenanceLock

    if MaintenanceLock.is_enabled():
        return {"action": "maintenance_hold"}

    cutoff = timezone.now() - timezone.timedelta(minutes=PENDING_CLAIM_MINUTES)
    _signature = dict(
        status=ScrapeJob.STATUS_PENDING,
        celery_task_id="",
        created_at__lt=cutoff,
    )

    exhausted = (
        ScrapeJob.objects.filter(redispatch_count__gte=PENDING_REDISPATCH_CAP)
        .filter(**_signature)
        .order_by("created_at")
        .first()
    )
    if exhausted is not None:
        ScrapeJob.objects.filter(pk=exhausted.pk).update(
            status=ScrapeJob.STATUS_FAILED,
            error_message=(
                "Abandoned in PENDING with no celery task id: the redispatch "
                f"sweep re-published it {PENDING_REDISPATCH_CAP} times and it "
                "never claimed a worker. Failed honestly instead of looping "
                "forever."
            ),
            completed_at=timezone.now(),
        )
        logger.warning(
            "Redispatch sweep: job %d exhausted %d redispatches — failed",
            exhausted.pk, PENDING_REDISPATCH_CAP,
        )
        return {"action": "failed", "job_id": exhausted.pk}

    candidate = (
        ScrapeJob.objects.filter(redispatch_count__lt=PENDING_REDISPATCH_CAP)
        .filter(**_signature)
        .order_by("created_at")
        .first()
    )
    if candidate is None:
        return {"action": "idle"}

    claimed = ScrapeJob.objects.filter(
        pk=candidate.pk,
        status=ScrapeJob.STATUS_PENDING,
        celery_task_id="",
        redispatch_count__lt=PENDING_REDISPATCH_CAP,
    ).update(redispatch_count=F("redispatch_count") + 1)
    if not claimed:
        # A concurrent sweep (or the row's own dispatch) won the race.
        return {"action": "contested"}

    dispatch_scrape_job(candidate.pk, rescrape=_reuse_eligible(candidate))
    logger.warning(
        "Redispatch sweep: republished abandoned PENDING job %d "
        "(redispatch attempt %d)",
        candidate.pk, candidate.redispatch_count + 1,
    )
    return {"action": "redispatched", "job_id": candidate.pk}


# ═══════════════════════════════════════════════════════════════════════════
# Periodic scheduler
# ═══════════════════════════════════════════════════════════════════════════

AUTO_APPROVE_MINUTES = 10


def _do_schedule_next_site() -> dict:
    """Core scheduling logic — pick next site and queue a scrape job.

    Returns a dict describing what happened, suitable for logging or
    rendering in the UI::

        {"action": "queued", "site": "<slug>", "site_url": "<url>",
         "job_id": 42, "url_count": 15}
        {"action": "skipped", "reason": "..."}
        {"action": "idle", "reason": "..."}
    """
    from scraper.models import Site

    _auto_approve_stale_jobs()

    active_statuses = {
        ScrapeJob.STATUS_RUNNING,
        ScrapeJob.STATUS_PENDING,
        ScrapeJob.STATUS_WAITING_APPROVAL,
        # [wave-16 B3] Parked jobs are unfinished work the resumer will bring
        # back — counting them holds the auto-scheduler so an outage doesn't
        # manufacture a fresh parked job every 5-min tick.
        ScrapeJob.STATUS_BROWSER_UNAVAILABLE,
        # [wave-53 candidate 10] Parked-on-provider rows are the resumer's
        # work — hold the auto-scheduler while they wait out the delay.
        ScrapeJob.STATUS_PROVIDER_DEAD,
        # [wave-67 review m3] Admission PARKED is deliberately NOT in the
        # hold set: a park means ONE site is walled, not that the system is
        # sick — holding for the 24h park TTL froze FM auto-scheduling
        # fleet-wide per walled site. The walled site itself is skipped at
        # candidate-pick time below (admission_site_parked), so the wave-16
        # B3 hammer — re-picking the walled site every tick — stays dead.
    }
    active_count = ScrapeJob.objects.filter(status__in=active_statuses).count()
    if active_count:
        return {
            "action": "skipped",
            "reason": f"{active_count} active job(s) "
            "(RUNNING/PENDING/WAITING_APPROVAL/BROWSER_UNAVAILABLE)",
        }

    def _pick_site(status: str) -> Site | None:
        # [wave-67 review m3] Bounded sweep: skip candidates with a live
        # admission park (the resumer owns those sites). Walls are rare —
        # 5 candidates cover any realistic parked cluster.
        for candidate in (
            Site.objects.filter(status=status)
            .exclude(input_urls=[])
            .order_by("created_at" if status == "new" else "updated_at")[:5]
        ):
            if admission_site_parked(candidate.url):
                continue
            return candidate
        return None

    new_site = _pick_site("new")

    if new_site is None:
        new_site = _pick_site("failed")
        if new_site is None:
            return {
                "action": "idle",
                "reason": "no new or failed sites with input_urls",
            }

    slug = new_site.slug or _generate_slug(new_site.url)
    if new_site.input_urls:
        import src.artifacts as artifacts
        artifacts.write_json(
            artifacts.scrapers_key(slug, "input_urls.json"),
            {"urls": new_site.input_urls},
        )

    job = ScrapeJob.objects.create(
        url=new_site.url,
        product_url=new_site.sample_url or "",
        currency=new_site.currency or "",
        full_extraction=True,
        auto_queued=True,
        user=None,  # system-queued job, no owner
    )

    new_site.status = "in_progress"
    new_site.save(update_fields=["status"])

    dispatch_scrape_job(job.id, rescrape=False)

    return {
        "action": "queued",
        "site": slug,
        "site_url": new_site.url,
        "job_id": job.id,
        "url_count": len(new_site.input_urls),
    }


@shared_task
def schedule_next_site() -> None:
    """Periodic beat task — pick next site and queue a scrape job."""
    result = _do_schedule_next_site()
    action = result.get("action")
    if action == "queued":
        logger.info(
            "Scheduler: queued %s (%d urls) → job #%d",
            result["site_url"],
            result["url_count"],
            result["job_id"],
        )
    elif action == "skipped":
        logger.info("Scheduler: skipped — %s", result["reason"])
    else:
        logger.info("Scheduler: idle — %s", result["reason"])


STUCK_APPROVED_MAX_RETRIES = 3
STUCK_APPROVED_MIN_AGE_MINUTES = 5


@shared_task
def redispatch_stuck_approved_interrupts() -> None:
    """Watchdog (P0-10): re-dispatch resume for APPROVED approvals whose
    interrupt is still pending in the checkpoint (resume failed to consume it).

    Complements the dedup guard: the guard stops the 505-row runaway; this
    watchdog un-sticks the silent hang that replaces it. Capped at
    STUCK_APPROVED_MAX_RETRIES per interrupt_id; then the job is FAILED.
    """
    from scraper.models import Approval
    from scraper.services import LangGraphService

    threshold = timezone.now() - timezone.timedelta(minutes=STUCK_APPROVED_MIN_AGE_MINUTES)
    candidates = (
        Approval.objects.filter(
            status=Approval.STATUS_APPROVED,
            interrupt_id__gt="",
            job__status=ScrapeJob.STATUS_WAITING_APPROVAL,
            resolved_at__lt=threshold,
        )
        .select_related("job")
        .order_by("resolved_at")
    )
    if not candidates.exists():
        return

    service = LangGraphService()
    graph = service.build_graph()
    redispatched = 0

    for approval in candidates:
        job = approval.job
        # Check if the interrupt_id is still in the checkpoint (truly stuck).
        try:
            config = service.get_config(job.id)
            snapshot = graph.get_state(config)
        except Exception as exc:
            logger.warning("stuck-approved watchdog: job %d state read failed: %s", job.id, exc)
            continue

        pending_ids = set()
        for task in getattr(snapshot, "tasks", []):
            for intr in (getattr(task, "interrupts", None) or []):
                iid = getattr(intr, "id", None)
                if iid:
                    pending_ids.add(str(iid))

        if approval.interrupt_id not in pending_ids:
            continue  # interrupt was consumed — not stuck

        if approval.resume_attempts >= STUCK_APPROVED_MAX_RETRIES:
            logger.error(
                "stuck-approved watchdog: job %d failed — resume could not "
                "consume interrupt %s after %d attempts",
                job.id, approval.interrupt_id, approval.resume_attempts,
            )
            job.status = ScrapeJob.STATUS_FAILED
            job.error_message = (
                f"Resume failed to consume interrupt {approval.interrupt_id} "
                f"after {approval.resume_attempts} attempts (checkpoint may be corrupt)."
            )
            job.completed_at = timezone.now()
            job.save(update_fields=["status", "error_message", "completed_at"])
            continue

        # [wave-56b F8] A live resume holds the execution lock — queueing
        # behind it would burn resume_attempts on a dispatch the lock then
        # refuses. Skip this candidate; the next watchdog tick re-checks.
        if JobExecutionLock().is_held(job.id):
            logger.info(
                "stuck-approved watchdog: job %d execution lock held by a "
                "live run — skipping redispatch", job.id,
            )
            continue

        approval.resume_attempts += 1
        approval.save(update_fields=["resume_attempts"])
        # Replay the stored decision; fall back to approve if not stored.
        _value = approval.resume_value or {"decision": "approve", "label": "auto", "feedback": ""}
        logger.warning(
            "stuck-approved watchdog: job %d re-dispatching resume "
            "(interrupt=%s, attempt %d/%d)",
            job.id, approval.interrupt_id[:12],
            approval.resume_attempts, STUCK_APPROVED_MAX_RETRIES,
        )
        resume_scrape_task.delay(job.id, _value)
        redispatched += 1

    if redispatched:
        logger.info("stuck-approved watchdog: re-dispatched %d stuck resume(s)", redispatched)


def _auto_approve_stale_jobs() -> None:
    """Auto-approve WAITING_APPROVAL jobs that were auto-queued.

    Only affects jobs where ``auto_queued=True`` and the approval has been
    pending for longer than ``AUTO_APPROVE_MINUTES`` minutes.
    """
    from scraper.models import Approval

    threshold = timezone.now() - timezone.timedelta(minutes=AUTO_APPROVE_MINUTES)
    stale_approvals = (
        Approval.objects.filter(
            status=Approval.STATUS_PENDING,
            job__status=ScrapeJob.STATUS_WAITING_APPROVAL,
            job__auto_queued=True,
            created_at__lt=threshold,
        )
        .select_related("job")
        .order_by("created_at")
    )

    approved = 0
    for approval in stale_approvals:
        job = approval.job
        logger.info(
            "Auto-approve: job #%d approval %s (waiting since %s)",
            job.id,
            approval.get_approval_type_display(),
            approval.created_at.isoformat(timespec="seconds"),
        )
        approval.status = Approval.STATUS_APPROVED
        approval.human_response = "auto-approved"
        approval.resolved_at = timezone.now()
        approval.save()

        # Pass a proper decision dict (not a bare string) so the resume
        # value is consistent with the manual-approval path (views.py) and
        # the admin batch-action path — _parse_decision handles both, but a
        # bare string here was the only inconsistent trigger source.
        resume_scrape_task.delay(job.id, {"decision": "approve", "label": "auto-approved", "feedback": ""})
        approved += 1

    if approved:
        logger.info("Auto-approve: approved %d stale job(s)", approved)


# ═══════════════════════════════════════════════════════════════════════════
# Agent Playground — run individual agents in isolation
# ═══════════════════════════════════════════════════════════════════════════


def _build_playground_messages(agent_name: str, state: dict, user_prompt: str) -> list:
    """Build context-aware messages for playground agent runs.

    Uses the same message builders as the pipeline (subagents.py) so
    agents get connectivity info, workspace paths, budget limits, and
    tool usage guidance. Appends the user's custom prompt as additional
    context when provided.
    """
    from agents.subagents import (
        build_code_tester_message,
        build_code_writer_message,
        build_product_analyzer_message,
        build_site_analyzer_message,
    )

    builders = {
        "site_analyzer": build_site_analyzer_message,
        "product_analyzer": build_product_analyzer_message,
        "code_writer": build_code_writer_message,
        "code_tester": build_code_tester_message,
    }
    builder = builders.get(agent_name)
    if builder:
        messages = builder(state)
    else:
        from langchain_core.messages import HumanMessage

        messages = [HumanMessage(content=user_prompt)]

    if user_prompt and builder:
        from langchain_core.messages import HumanMessage

        existing = messages[0].content if messages else ""
        augmented = f"{existing}\n\n### Additional User Instructions\n{user_prompt}"
        messages = [HumanMessage(content=augmented)]

    return messages


@shared_task(bind=True)
def run_agent_task(self, playground_id: int) -> None:
    """Run a single agent in isolation for the Agent Playground.

    Creates a minimal state dict, builds the agent, invokes it with the
    user-provided prompt, and records tool calls + messages.
    """
    from scraper.models import AgentPlayground

    pg = AgentPlayground.objects.get(pk=playground_id)
    pg.status = AgentPlayground.STATUS_RUNNING
    pg.started_at = timezone.now()
    pg.celery_task_id = self.request.id or ""
    pg.save(update_fields=["status", "started_at", "celery_task_id"])

    logger.info(
        "Agent Playground #%d: running %s (slug=%s, url=%s)",
        pg.id,
        pg.agent_name,
        pg.site_slug,
        pg.url,
    )

    try:
        # [wave-68-bonus] Task-level guard behind the views POST allowlist:
        # legacy rows and API paths can still carry a dead agent name, and
        # _build_agent dispatches via a bare AGENT_PROMPT_MAP index — a
        # friendly FAILED beats a bare KeyError(str) in the error box.
        playable = AgentPlayground.playable_agents()
        if pg.agent_name not in playable:
            raise ValueError(
                f"'{pg.agent_name}' is not a playground-playable agent "
                f"(playable: {', '.join(playable)}). Deterministic and "
                "MCP-browser pipeline agents cannot run in isolation here."
            )

        # Build minimal state
        slug = pg.site_slug or _generate_slug(pg.url) if pg.url else "playground"
        state: dict[str, Any] = {
            "job_id": 0,  # No job — playground mode
            "url": pg.url,
            "site_slug": slug,
            "site_name": "",
            "input_mode": (
                "search_term"
                if pg.search_criteria
                else ("navigation" if "navigation" in pg.agent_name else "url_list")
            ),
            "search_criteria": pg.search_criteria or "",
            "page_type": "product",
            "sample_url": pg.url,
            "product_url": pg.url,
            "messages": [],
        }

        # Create workspace dir
        root = getattr(settings, "PROJECT_ROOT", os.getcwd())
        ws_dir = os.path.join(root, "workspace", slug)
        os.makedirs(ws_dir, exist_ok=True)

        # Set tool context for guards
        from agents.tools.context import clear_tool_context, set_tool_context

        set_tool_context(state, agent_name=pg.agent_name)

        try:
            result = None

            # Use context-aware message builder for LLM agents
            from agents.subagents import _build_agent

            agent = _build_agent(pg.agent_name, site_slug=slug)
            messages = _build_playground_messages(pg.agent_name, state, pg.prompt)
            budget = AGENT_MAX_ITERATIONS_LOOKUP.get(pg.agent_name, 25)
            agent_cfg: dict[str, Any] = {"recursion_limit": budget}
            agent_result = agent.invoke({"messages": messages}, config=agent_cfg)
            result = {"messages": agent_result.get("messages", [])}

            # Collect output artifacts
            artifacts: list[str] = []
            ws_path = os.path.join(root, "workspace", slug)
            if os.path.isdir(ws_path):
                for fname in sorted(os.listdir(ws_path)):
                    fpath = os.path.join(ws_path, fname)
                    if os.path.isfile(fpath) and fname.endswith(".json"):
                        artifacts.append(f"workspace/{slug}/{fname}")

            pg.output_artifacts = artifacts
            pg.output_summary = _summarize_agent_result(result)
            pg.tool_call_count = _count_tool_calls(result)
            pg.status = AgentPlayground.STATUS_COMPLETED
            logger.info(
                "Agent Playground #%d: completed (%d artifacts, %d tool calls)",
                pg.id,
                len(artifacts),
                pg.tool_call_count,
            )
        finally:
            clear_tool_context()

    except Exception as exc:
        logger.exception("Agent Playground #%d failed: %s", pg.id, exc)
        pg.status = AgentPlayground.STATUS_FAILED
        pg.error_message = str(exc)[-4000:]  # tail: keep the exception, not the banner
    finally:
        pg.completed_at = timezone.now()
        pg.save()


# T1.7: PLAYGROUND-ONLY per-agent cap — counts LLM turns, NOT graph recursion
# steps (graph.py's AGENT_RECURSION_MAP counts those; the two maps are
# different units and deliberately NOT unified — the playground's smaller
# budget is its only bound; inheriting graph values would make it unbounded).
# dagster_converter is absent here on purpose: the playground doesn't exercise
# it; the graph caps it in AGENT_RECURSION_MAP (120) + the 900s wall.
AGENT_MAX_ITERATIONS_LOOKUP: dict[str, int] = {
    "site_analyzer": 25,
    "product_analyzer": 50,
    "nav_skill_review": 30,
    "code_writer": 30,
    "code_tester": 30,
    "cleanup": 20,
    "skill_learner": 20,
}


@shared_task(bind=True, max_retries=0)
def run_skill_learning(self, job_id: int, payload: dict | None = None) -> str:
    """[wave-67 L4] Post-terminal skill learning.

    Dispatched by ``agents.graph._invoke_skill_learner`` AFTER the graph's
    SUCCESS guards pass, so the job is already terminal when this runs: a
    crash here can never fail the job. Owns what the in-graph node used to
    do inline (1309: a 7.6min tail, ran 3x) — the learner agent invoke, the
    guarded FM preservation of the learning reports, and the high-confidence
    proposal auto-apply. Fully failure-isolated: any exception logs and
    returns "error".
    """
    payload = payload or {}
    slug = str(payload.get("site_slug") or "")
    try:
        from agents import graph as agent_graph

        state = {
            "job_id": job_id,
            "site_slug": slug,
            "url": payload.get("url", ""),
            "platform": payload.get("platform", "custom"),
            "nav_learning_report": payload.get("nav_learning_report"),
        }
        messages = agent_graph.build_skill_learner_message(state)
        agent = agent_graph.create_skill_learner(site_slug=slug)
        _result = agent_graph._invoke_agent_with_timeout(
            agent,
            messages,
            agent_graph._agent_config({}, "skill_learner"),
            "skill_learner",
            job_id,
        )
        # [wave-68 D6.2] skill-learner was the one agent with NO [MODEL] row
        # ever — the L4 move to post-terminal left its result discarded and
        # nothing called _persist_agent_logs. Persist the trail + the
        # universal model row like every in-graph agent. agent_key uses the
        # HYPHENATED stem — the [MODEL] row's agent= token and SessionLog
        # column group by it in the report page (underscore would split the
        # bucket away from every other row).
        try:
            agent_graph._persist_agent_logs(
                state, _result or {}, "skill-learner",
                agent_graph._agent_config({}, "skill_learner"),
            )
        except Exception as _pl_exc:
            logger.warning(
                "run_skill_learning: persist failed (job %s): %s",
                job_id, _pl_exc,
            )
        logger.info(
            "run_skill_learning: agent finished (job %s, slug %s)", job_id, slug
        )

        # Guarded FM preservation (moved verbatim from the node — the report
        # only exists after the agent runs). M4 copy-path guard: never
        # publish corrupt bytes (they are re-hydrated into later jobs by
        # setup_workspace).
        try:
            import os

            from agents.tools.filesystem_tools import guard_json_bytes

            import src.artifacts as artifacts

            ws = os.path.join(settings.PROJECT_ROOT, "workspace", slug)
            for _name in ("learning_report.json", "nav_learning_report.json"):
                _src = os.path.join(ws, _name)
                if os.path.isfile(_src):
                    with open(_src, "rb") as _f:
                        _bytes = _f.read()
                    _guarded, _note = guard_json_bytes(_bytes)
                    if _guarded is None:
                        logger.error(
                            "run_skill_learning: %s is corrupt and unrepairable "
                            "(%s) — SKIPPED, not published to the File Master",
                            _name, _note,
                        )
                        continue
                    if _note:
                        logger.warning(
                            "run_skill_learning: %s was corrupt — publishing "
                            "REPAIRED version (%s)", _name, _note,
                        )
                    _key = artifacts.scrapers_key(slug, "analysis", _name)
                    artifacts.write(_key, _guarded)
                    logger.info(
                        "run_skill_learning: copied %s -> scrapers/%s/analysis/",
                        _name, slug,
                    )
        except Exception as exc:
            logger.debug(
                "run_skill_learning: failed to preserve reports: %s", exc
            )

        # [wave-55 H6] Replay high-confidence proposals through the
        # skills_store write path (actor "skill_learner:auto", capped at 2).
        try:
            from agents.nodes.skill_learner import apply_learning_proposals

            _auto = apply_learning_proposals(state)
            if _auto:
                logger.info(
                    "run_skill_learning: auto-applied %d learning proposal(s), "
                    "%d skipped (job %s)",
                    len(_auto.get("applied", [])),
                    len(_auto.get("skipped", [])),
                    job_id,
                )
        except Exception as exc:
            logger.warning(
                "run_skill_learning: skill auto-apply failed (job %s): %s",
                job_id, exc,
            )
        return "ok"
    except Exception as exc:
        # Post-terminal: nothing downstream to protect — log and stop.
        logger.error(
            "run_skill_learning: post-terminal learning failed (job %s, "
            "slug %s): %s", job_id, slug, exc,
        )
        return "error"


def _summarize_agent_result(result: dict | None) -> str:
    """Extract a short text summary from an agent result."""
    if not result:
        return "(no result)"
    parts: list[str] = []
    messages = result.get("messages") or []
    for msg in messages[-5:]:
        cls = msg.__class__.__name__
        content = str(getattr(msg, "content", ""))[:300]
        if content.strip():
            parts.append(f"[{cls}] {content}")
    if not parts:
        for key in ("navigation_findings", "navigation_analysis"):
            if key in result:
                return f"Produced {key}"
    return "\n".join(parts[-5:]) if parts else "(completed)"


def _count_tool_calls(result: dict | None) -> int:
    """Count ToolMessage entries in result."""
    if not result:
        return 0
    messages = result.get("messages") or []
    return sum(1 for m in messages if m.__class__.__name__ == "ToolMessage")


# --- [wave-89] MS Teams notifications -----------------------------------
# Cards: scraper/teams_cards.py (pure builders). Delivery: scraper/teams.py
# (single POST site + delivery log). Webhooks: TeamsWebhook rows (DB-config,
# no env vars) — every task below no-ops when nothing is configured/enabled,
# so an owner who never configures Teams pays nothing but a beat tick.


@shared_task
def teams_send_card(webhook_id: int, kind: str, envelope: dict) -> None:
    """Deliver one card to one webhook (the only HTTP POSTer). Raises
    nothing — send_card logs the outcome to TeamsDeliveryLog."""
    from .teams import send_card

    send_card(webhook_id, kind, envelope)


@shared_task
def teams_notify_maintenance(enabled: bool, actor: str, reason: str) -> None:
    """[wave-89] The maintenance-lock flip card — both toggle paths
    (intake_maintenance + MaintenanceLockAdmin.save_model) fire this via
    queue_teams_maintenance. Fan-out to every enabled webhook opted in."""
    from .models import TeamsWebhook
    from .teams_cards import maintenance_card

    envelope = maintenance_card(
        enabled=enabled,
        actor=actor,
        reason=reason,
        when=timezone.localtime().strftime("%Y-%m-%d %H:%M %Z"),
    )
    for webhook in TeamsWebhook.objects.filter(
        enabled=True, notify_maintenance=True
    ).only("id"):
        teams_send_card.delay(
            webhook_id=webhook.id, kind="maintenance", envelope=envelope
        )


def queue_teams_maintenance(enabled: bool, actor: str, reason: str) -> None:
    """Fire-and-forget dispatch for the toggle hooks: a dead broker must
    never break or block a maintenance toggle (try/except, tolerated)."""
    try:
        teams_notify_maintenance.delay(enabled, actor, reason)
    except Exception:
        logger.warning(
            "teams maintenance dispatch failed (tolerated)", exc_info=True
        )


@shared_task
def teams_daily_digest(webhook_ids: list[int] | None = None) -> None:
    """[wave-89] Daily digest (beat 13:30 UTC / 19:00 IST): last-24h job
    stats across ALL users, source split incl. MCP-derived. Sends to every
    enabled webhook opted in — or, when webhook_ids is passed (the admin
    "Send digest now" action), to exactly those enabled webhooks regardless
    of the per-event toggle (explicit user intent outranks the toggle)."""
    from .models import TeamsWebhook
    from .teams import compute_digest_stats
    from .teams_cards import digest_card

    stats = compute_digest_stats()
    envelope = digest_card(
        stats=stats,
        window_label=f"last 24h to {timezone.localtime().strftime('%Y-%m-%d %H:%M %Z')}",
    )
    if webhook_ids:
        targets = TeamsWebhook.objects.filter(
            enabled=True, id__in=list(webhook_ids)
        )
    else:
        targets = TeamsWebhook.objects.filter(
            enabled=True, notify_daily_digest=True
        )
    for webhook in targets.only("id"):
        teams_send_card.delay(
            webhook_id=webhook.id, kind="daily_digest", envelope=envelope
        )


HEALTH_QUIET_CACHE_KEY = "teams:health:prev_bad"


@shared_task
def teams_hourly_health() -> None:
    """[wave-89/90] Hourly health check — QUIET UNLESS BAD (owner ask
    2026-12-06: hourly green cards are noise). The checks still run every
    tick; a card is sent ONLY when something is not as expected (any service
    not "up", or the queue firing alerts). One green card is sent on the
    bad→good TRANSITION ("recovered") so nobody is left wondering whether
    the alert cleared; steady-state green sends nothing at all. The
    transition bit lives in the Redis cache (best-effort: a lost bit costs
    either one redundant recovery card or one missed recovery card — never
    a missed ALERT)."""
    from django.core.cache import cache

    from .models import TeamsWebhook
    from .teams_cards import health_card
    from .views import run_health_checks

    services = run_health_checks()
    bad = any(
        (check or {}).get("status") not in (None, "up")
        for name, check in services.items()
        if name != "maintenance_lock"
    ) or (services.get("queue", {}) or {}).get("alerts")
    was_bad = cache.get(HEALTH_QUIET_CACHE_KEY) is True
    if not bad:
        cache.set(HEALTH_QUIET_CACHE_KEY, False, 3600)
        if not was_bad:
            return  # steady-state green: silence
        recovered = True
    else:
        cache.set(HEALTH_QUIET_CACHE_KEY, True, 3600)
        recovered = False
    envelope = health_card(
        services=services,
        generated_at=timezone.localtime().strftime("%Y-%m-%d %H:%M %Z"),
        recovered=recovered,
    )
    for webhook in TeamsWebhook.objects.filter(
        enabled=True, notify_health=True
    ).only("id"):
        teams_send_card.delay(
            webhook_id=webhook.id, kind="health", envelope=envelope
        )
