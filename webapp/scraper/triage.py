"""Rerun-triage layer (waves 78-80) — deterministic + LLM-cheap lane routing.

Layer 0 (this module's pure core, plan §1.2 + AMENDMENTS A3/A13): a
re-run whose only schema change is a DROP / REORDER / ALIAS-RENAME of
already-resolved chips is lane ``1_project`` (PROJECT-ONLY re-projection)
— classified deterministically, synchronously, in ``job_restart`` BEFORE
the row is created. Anything else (added field, unresolvable chip,
identical schema, no prior) is left untriaged for Layer 1 (wave 79, one
cheap small-model call in the celery task) or for today's path.

Kill switch (A3): ``RERUN_TRIAGE`` ∈ {off, observe, on}, default **on**
at merge, read AT CALL TIME (never cached — ops flips it without a
redeploy; unknown values degrade to the default). ``off`` = every triage
entry point is inert — byte-identical pipeline. ``observe`` = decisions
are logged (``[TRIAGE-OBSERVE] would run ...``) but never stamped.
``on`` = stamp + route.

The honest-reply short-circuit (user directive, A13): a chip the prior
run DECLARED unavailable is excluded from the lane math — it is an honest
reply, not work. Sole-delta-unavailable → lane 1 (execution stamps the
field and runs nothing); a real delta beside it escalates as usual.

Pure core rules: ``classify_schema_diff`` / ``schema_diff_breakdown`` /
``restart_changed_vs_prior`` do NO Django, NO I/O, NO LLM. Django and the
File Master are imported lazily inside the I/O helpers so the module is
importable from anywhere (the twin-name import split, CLAUDE.md).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone

# Lane values — re-exported from the model (single source of truth).
LANE_PROJECT = "1_project"
LANE_REEXTRACT = "2_reextract"
LANE_PATCH = "3_patch"
LANE_SELECTIVE = "4_selective"
LANE_FULL = "5_full"

RERUN_TRIAGE_ENV = "RERUN_TRIAGE"


def triage_mode() -> str:
    """'off' | 'observe' | 'on' — read at CALL time, default 'on' (A3).

    Any unknown value degrades to the default: a typo in the env must
    never silently disable (or silently enable something unexpected).
    """
    raw = (os.environ.get(RERUN_TRIAGE_ENV) or "").strip().lower()
    if raw in ("off", "observe", "on"):
        return raw
    return "on"


# ─────────────────────── pure classifier (Layer 0) ──────────────────────────


def _mapping_targets(prior_mapping) -> dict[str, str]:
    """{chip.lower(): target} from a persisted prior mapping blob (accepts
    the full blob or the bare chip→entry mapping — mirrors
    ``src.field_mapping._blob_mapping``). Pure; never raises."""
    if not isinstance(prior_mapping, dict) or not prior_mapping:
        return {}
    inner = prior_mapping.get("mapping")
    src = inner if isinstance(inner, dict) else prior_mapping
    out: dict[str, str] = {}
    for chip, entry in src.items():
        if isinstance(entry, dict) and entry.get("target"):
            out[str(chip).strip().lower()] = str(entry["target"])
    return out


def _resolve_chip(chip: str, prior_set: set, mapping_targets: dict) -> str | None:
    """Deterministic chip resolution ladder — verbatim → prior-mapping
    target → the global alias table. Returns the canonical name ONLY when
    it lands inside the prior resolved set; else None (an addition)."""
    if chip in prior_set:
        return chip
    t = mapping_targets.get(chip.lower())
    if t and t in prior_set:
        return t
    try:
        from src.field_mapping import alias_lookup

        t = alias_lookup(chip)
    except Exception:
        t = None
    if t and t in prior_set:
        return t
    return None


def schema_diff_breakdown(
    prior_resolved, prior_mapping, new_chips, fields_unavailable=(),
) -> dict:
    """The A1 schema-diff breakdown with SEPARATE ``removed`` vs
    ``unavailable`` keys — a removed-by-user field is never conflated with
    a declared-unavailable one. Pure; never raises."""
    prior = [str(p).strip() for p in (prior_resolved or [])]
    prior_set = set(prior)
    mapping_targets = _mapping_targets(prior_mapping)
    unavail = [str(u).strip() for u in (fields_unavailable or []) if str(u).strip()]
    unavail_set = set(unavail)
    added: list[str] = []
    removed: list[str] = []
    renamed: list[list[str]] = []
    resolved_new: list[str] = []
    for chip in new_chips or []:
        c = str(chip).strip()
        if not c:
            continue
        if c in unavail_set:
            # A13: excluded from the lane math, but the chip IS an addition
            # vs the prior schema — the ``unavailable`` key records WHY it
            # does not escalate.
            if c not in added:
                added.append(c)
            continue
        target = _resolve_chip(c, prior_set, mapping_targets)
        if target is None:
            if c not in added:
                added.append(c)
            continue
        resolved_new.append(target)
        if target != c and [c, target] not in renamed:
            renamed.append([c, target])
    resolved_set = set(resolved_new)
    removed = [p for p in prior if p not in resolved_set]
    return {
        "added": added,
        "removed": removed,
        "renamed": renamed,
        "unavailable": unavail,
    }


def classify_schema_diff(
    prior_resolved, prior_mapping, new_chips, fields_unavailable=(),
) -> tuple[str | None, str]:
    """PURE Layer-0 verdict: ``(LANE_PROJECT, reason)`` or ``(None, reason)``.

    Lane 1 iff every resolvable chip lands inside ``set(prior_resolved)``
    (removal / reorder / alias-rename only — a strict subset). Identical
    schema → ``(None, "identical")`` — no lane, nothing runs (A3 proper
    diff). Any added or unresolvable chip → ``(None, reason naming it)``.
    Empty prior → ``(None, "no-prior")``. A chip in ``fields_unavailable``
    is EXCLUDED from the lane math (A13): sole delta → the honest-reply
    short-circuit ``(LANE_PROJECT, "unavailable-sole-delta ...")``; a real
    delta beside it still escalates.
    """
    prior = [str(p).strip() for p in (prior_resolved or [])]
    if not prior:
        return (None, "no-prior resolved contract — nothing to project (Layer 1)")
    prior_set = set(prior)
    mapping_targets = _mapping_targets(prior_mapping)
    unavail_set = {
        str(u).strip() for u in (fields_unavailable or []) if str(u).strip()
    }
    resolved_new: list[str] = []
    unavailable_seen: list[str] = []
    for chip in new_chips or []:
        c = str(chip).strip()
        if not c:
            continue
        if c in unavail_set:
            unavailable_seen.append(c)
            continue
        target = _resolve_chip(c, prior_set, mapping_targets)
        if target is None:
            return (
                None,
                f"added-or-unresolvable field '{c}' — Layer 1 decides (lane 2-5)",
            )
        resolved_new.append(target)
    if unavailable_seen and resolved_new == prior:
        return (
            LANE_PROJECT,
            "unavailable-sole-delta: re-adding declared-unavailable field(s) "
            + ", ".join(unavailable_seen)
            + " — honest reply, no run",
        )
    if not unavailable_seen and resolved_new == prior:
        return (None, "identical schema — no diff, nothing to project")
    if set(resolved_new) <= prior_set:
        why = "schema edit is a strict subset (drop/reorder/rename only)"
        if unavailable_seen:
            why += (
                "; declared-unavailable chip(s) excluded from the lane math (A13)"
            )
        return (LANE_PROJECT, why)
    return (
        None,
        "resolved schema is not a subset of the prior contract — Layer 1 decides",
    )


def restart_changed_vs_prior(
    old_job, *, notes, target_fields, field_notes, search_criteria, search_url
) -> bool:
    """A3 fix-shaped gate: True iff ANY of notes / target_fields /
    field_notes / search_criteria / search_url differ from the old row
    (the values ``job_restart`` is about to persist). Pure."""
    def _norm_fields(v):
        return [str(x).strip() for x in (v or []) if str(x).strip()]

    if _norm_fields(target_fields) != _norm_fields(getattr(old_job, "target_fields", None)):
        return True
    if (field_notes or {}) != (getattr(old_job, "field_notes", None) or {}):
        return True
    if (notes or "") != (getattr(old_job, "notes", None) or ""):
        return True
    if (search_criteria or "") != (getattr(old_job, "search_criteria", None) or ""):
        return True
    if (search_url or "") != (getattr(old_job, "search_url", None) or ""):
        return True
    return False


def is_fix_shaped_rerun(job) -> bool:
    """A3 fix-shaped gate, usable anywhere a rerun reaches a triage entry
    point (the celery router included): True iff the row's fix intent
    differs from its parent's — notes / target_fields / field_notes /
    search criteria / search URL. Keys on the REQUEST SHAPE (row vs
    parent), never on the intake channel — a restart dispatched by the web
    UI, the partner API or MCP produces the same row shape. A parent-less
    row is NEVER fix-shaped: fresh dispatches and re-dispatches pay no
    triage (O1 — today's path byte-for-byte)."""
    parent = getattr(job, "parent_job", None)
    if parent is None:
        return False
    return restart_changed_vs_prior(
        parent,
        notes=getattr(job, "notes", None) or "",
        target_fields=getattr(job, "target_fields", None) or [],
        field_notes=getattr(job, "field_notes", None) or {},
        search_criteria=getattr(job, "search_criteria", None) or "",
        search_url=getattr(job, "search_url", None) or "",
    )


def layer0_lane_for_restart(old_job, new_chips) -> tuple[str | None, str]:
    """Assemble the prior contract from the old row and classify.

    Prior resolved = ``old_job.field_mapping["resolved_fields"]`` fallback
    ``old_job.target_fields``; unavailable = ``old_job.fields_unavailable``.
    Pure given the row objects (no I/O)."""
    blob = getattr(old_job, "field_mapping", None)
    prior_resolved = None
    if isinstance(blob, dict):
        prior_resolved = blob.get("resolved_fields")
    if not prior_resolved:
        prior_resolved = list(getattr(old_job, "target_fields", None) or [])
    return classify_schema_diff(
        prior_resolved,
        blob,
        new_chips,
        fields_unavailable=list(getattr(old_job, "fields_unavailable", None) or []),
    )


# ───────────────────── audit + artifact helpers (I/O) ───────────────────────


def _slug_for_job(job) -> str:
    try:
        from .tasks import _generate_slug

        return _generate_slug(getattr(job, "url", "") or "")
    except Exception:
        return ""


def log_triage(job, layer, lane, rationale, *, observe=False) -> None:
    """One SessionLog audit row via lazy ``agents.graph._log_event_row``.
    Never raises."""
    try:
        prefix = "[TRIAGE-OBSERVE] would run" if observe else "[TRIAGE]"
        content = f"{prefix} layer={layer} lane={lane} rationale={rationale}"
        from agents.graph import _log_event_row

        _log_event_row(getattr(job, "id", 0) or 0, "triage", content)
    except Exception:
        pass


def build_decision(
    source_job, job, lane, *, layer, rationale, model=None, coverage=None,
    extra=None,
) -> dict:
    """The A1 ``triage_decision.json`` payload (keys pinned by the tests)."""
    try:
        blob = getattr(source_job, "field_mapping", None)
        prior_resolved = (
            blob.get("resolved_fields")
            if isinstance(blob, dict) else None
        ) or list(getattr(source_job, "target_fields", None) or [])
    except Exception:
        prior_resolved = []
    diff = schema_diff_breakdown(
        prior_resolved,
        getattr(source_job, "field_mapping", None),
        list(getattr(job, "target_fields", None) or []),
        fields_unavailable=list(
            getattr(source_job, "fields_unavailable", None) or []
        ),
    )
    decision = {
        "lane": lane,
        "layer": layer,
        "rationale": rationale,
        "schema_diff": diff,
        "source_job": {"id": getattr(source_job, "id", None), "why": "lineage"},
        "coverage": coverage if coverage is not None else {},
        "fields_unavailable_cited": list(diff.get("unavailable") or []),
        "model": model,
        "input_digests": {
            "target_fields": hashlib.sha1(
                json.dumps(list(getattr(job, "target_fields", None) or []),
                           default=str).encode("utf-8")
            ).hexdigest()[:12],
            "prior_resolved": hashlib.sha1(
                json.dumps(prior_resolved, default=str).encode("utf-8")
            ).hexdigest()[:12],
        },
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        decision.update(extra)
    return decision


def write_triage_decision(job, decision) -> None:
    """A1: ``workspace/{slug}/triage_decision.json`` (local workspace copy;
    lane executors publish the FM analysis/ copy separately). Never raises."""
    try:
        from pathlib import Path

        from django.conf import settings

        slug = _slug_for_job(job)
        if not slug:
            return
        base = Path(str(settings.PROJECT_ROOT)) / "workspace" / slug
        base.mkdir(parents=True, exist_ok=True)
        (base / "triage_decision.json").write_text(
            json.dumps(decision, indent=2, default=str), encoding="utf-8"
        )
    except Exception:
        pass


def publish_triage_decision_fm(job, decision) -> None:
    """A1: publish the decision to FM ``scrapers/{slug}/analysis/`` — the
    surface check_tracker (wave 81+) and the lane executors read back.
    Best-effort: never raises (an FM outage must not fail a finalize)."""
    try:
        import src.artifacts as artifacts

        slug = _slug_for_job(job)
        if not slug:
            return
        artifacts.write_json(
            artifacts.scrapers_key(slug, "analysis", "triage_decision.json"),
            decision,
        )
    except Exception:
        pass


# ───────────────────────── Layer 1 (wave 79) ────────────────────────────────
# ONE cheap small-model call inside the celery task (pre-graph, never the
# view, never a graph node) choosing lanes 2-5 after Layer 0 left a
# fix-shaped re-run untriaged. Inputs bounded; parse strict; ANY failure →
# lane 4 (today's selective path) — never lane 5 (the archive wipe is
# user-initiated only; OPEN QUESTION 2).


_LANE_TAG_RE = re.compile(
    r"LANE\s*[:=]\s*([0-9]+)\s*(?:[-–—:]|\s)\s*(.*)", re.IGNORECASE
)
_LANE_MAP = {
    2: LANE_REEXTRACT,
    3: LANE_PATCH,
    4: LANE_SELECTIVE,
    5: LANE_FULL,
}


def _fm_read_json_best(key: str):
    """FM read through src.artifacts ONLY (A8/F6 — FM wins over any local
    workspace copy). Any failure → {} — the layer degrades, never raises."""
    try:
        import src.artifacts as artifacts

        return artifacts.read_json(key)
    except Exception:
        return {}


def _substantive(value) -> bool:
    """A value a downstream consumer would actually read (deterministic)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple)):
        return bool(value)
    return True


def coverage_scan(rows, cap: int = 50) -> dict:
    """Deterministic per-field coverage over the FIRST ``cap`` rows of the
    prior output (the primary hint — test_report.json is LLM-authored and
    unreliable per graph.py's own warning). Never raises."""
    out: dict[str, int] = {}
    try:
        for row in list(rows or [])[:cap]:
            if not isinstance(row, dict):
                continue
            for key, value in row.items():
                if _substantive(value):
                    out[key] = out.get(key, 0) + 1
    except Exception:
        return {}
    return out


def _coverage_for_job(prior) -> dict:
    key = (getattr(prior, "output_file", "") or "").strip() if prior else ""
    if not key:
        return {}
    data = _fm_read_json_best(key)
    rows = None
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for k in ("products", "jobs", "articles", "results", "items",
                  "threads", "pages"):
            v = data.get(k)
            if isinstance(v, list):
                rows = v
                break
    if not rows:
        return {}
    return coverage_scan(rows)


def _source_job(job):
    """A2 lineage binding for triage-stamped runs ONLY.

    1. ``job.parent_job`` when COMPLETED with an ``output_file`` →
       (row, why="lineage") — even when a NEWER completed sibling exists.
    2. else ``check_tracker._prior_completed_job`` (variant/host ladder) →
       logged ``lineage-miss`` row, why="newest-completed".
    3. else None. NEVER plain newest-wins ahead of the parent.
    """
    try:
        from scraper.models import ScrapeJob as _SJ
    except Exception:
        _SJ = None
    parent = getattr(job, "parent_job", None)
    if parent is not None:
        status = getattr(parent, "status", "")
        out = getattr(parent, "output_file", "") or ""
        completed = (
            status == (_SJ.STATUS_COMPLETED if _SJ else "completed")
        )
        if completed and out:
            return parent
    try:
        from agents.nodes.check_tracker import _prior_completed_job

        prior = _prior_completed_job(job.url or "", exclude_pk=job.pk)
    except Exception:
        prior = None
    if prior is not None:
        log_triage(
            job, 1, "",
            f"lineage-miss: parent job {getattr(parent, 'id', None)} "
            f"unusable (status={getattr(parent, 'status', '')!r}); "
            f"falling back to newest completed job {prior.id}",
        )
        return prior
    return None


def _source_why(job, prior) -> str:
    if prior is not None and getattr(prior, "id", None) == getattr(
        job, "parent_job_id", None
    ):
        return "lineage"
    return "newest-completed"


def build_layer1_context(job, prior) -> dict:
    """Bounded layer-1 inputs, all reads through src.artifacts (A8/F6).

    Keys: schema_diff (prior resolved vs new chips), field_map (the FM
    ``analysis/product_analysis.json``), coverage (deterministic scan of
    the prior output rows, first 50), fields_unavailable (the prior row's
    declaration), prompt (the rerun fix instruction = job.notes),
    source_job.
    """
    chips = [str(c).strip() for c in (getattr(job, "target_fields", None) or [])]
    blob = getattr(prior, "field_mapping", None) if prior else None
    prior_resolved = (
        blob.get("resolved_fields")
        if isinstance(blob, dict) else None
    ) or list(getattr(prior, "target_fields", None) or []) if prior else []
    diff = schema_diff_breakdown(
        prior_resolved,
        blob,
        chips,
        fields_unavailable=list(getattr(prior, "fields_unavailable", None) or []),
    )
    slug = _slug_for_job(job)
    field_map = _fm_read_json_best(
        f"scrapers/{slug}/analysis/product_analysis.json"
    ) if slug else {}
    return {
        "schema_diff": diff,
        "field_map": field_map,
        "coverage": _coverage_for_job(prior),
        "fields_unavailable": list(
            getattr(prior, "fields_unavailable", None) or []
        ),
        "prompt": getattr(job, "notes", "") or "",
        "source_job": {
            "id": getattr(prior, "id", None),
            "why": _source_why(job, prior),
        },
    }


def parse_layer1_decision(text) -> tuple[str | None, str]:
    """Strict: a JSON ``{"lane": 2|3|4|5, "rationale": ...}`` object or a
    final ``LANE: <n>[- ]<rationale>`` line. Lane 1 is Layer 0's verdict;
    anything else (no lane, out of range, garbage) → (None, reason)."""
    raw = str(text or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                lane_no = obj.get("lane")
                rationale = str(obj.get("rationale") or "").strip()
                try:
                    lane_no = int(lane_no)
                except (TypeError, ValueError):
                    return (None, "JSON reply carried no integer lane")
                if lane_no == 1:
                    return (None, "lane 1 is Layer 0's verdict (lanes 2-5 here)")
                if lane_no in _LANE_MAP:
                    return (_LANE_MAP[lane_no], rationale or "(no rationale)")
                return (
                    None,
                    f"lane {lane_no} out of the 2-5 layer-1 range",
                )
        except ValueError:
            pass
        matches = _LANE_TAG_RE.findall(raw)
        if matches:
            lane_no, rationale = matches[-1]
            lane_no = int(lane_no)
            rationale = rationale.strip()
            if lane_no == 1:
                return (None, "lane 1 is Layer 0's verdict (lanes 2-5 here)")
            if lane_no in _LANE_MAP:
                return (_LANE_MAP[lane_no], rationale or "(no rationale)")
            return (None, f"lane {lane_no} out of the 2-5 layer-1 range")
    return (None, "no parseable lane in the layer-1 reply (strict JSON or LANE tag)")


_LAYER1_PROMPT = (
    "You are the rerun-triage router. A user re-ran a completed scrape with a "
    "change. Choose ONE lane:\n"
    "2 = RE-EXTRACT: the existing scraper already captures the newly asked "
    "field(s); run it unchanged and re-project.\n"
    "3 = PATCH: a fix instruction (or a shape defect) that needs a "
    "tester-first edit cycle on the existing scraper.\n"
    "4 = SELECTIVE: today's selective rescrape diff path (default when "
    "unsure).\n"
    "5 = FULL: wipe + regenerate everything (last resort only).\n"
    # [wave-81 live fix, job 743] the example JSON braces are DOUBLED:
    # str.format treats {"lane": ...} as a replacement field, so EVERY
    # real layer-1 call raised KeyError('"lane"') before the LLM reply was
    # even read and degraded to lane 4. Doubled braces render the example
    # literally and survive .format(context=...).
    "Reply with STRICT JSON only: {{\"lane\": <2|3|4|5>, "
    "\"rationale\": \"one line\"}}\n\n"
    "Context:\n{context}"
)


def run_layer1_triage(job) -> str:
    """The ONE cheap layer-1 call: ``get_small_llm(0.0, 30)`` → lane value.

    Parse failure / timeout / ANY exception → ``LANE_SELECTIVE`` with the
    reason recorded (the conservative fallback — plan OPEN QUESTION 2).
    Stamps ``job.triage_lane``, writes the local decision artifact and
    publishes it to FM analysis/ (A1). The decision — success or fallback —
    is audited with one [TRIAGE] row. Never raises; NEVER finalizes the row
    (the caller owns the job's lifecycle)."""
    prior = _source_job(job)
    # [A3 observe, live-caught on job 759] observe = the decision is AUDITED
    # (one [TRIAGE-OBSERVE] would-run row) but NEVER stamped, never
    # artifacted, and the caller takes today's path ("" lane). The router
    # below already treats mode "off" separately; observe just needs the
    # stamp side inert.
    _observe = triage_mode() == "observe"
    lane, rationale, model = LANE_SELECTIVE, "", "small"
    try:
        from agents.llm import get_small_llm

        ctx = build_layer1_context(job, prior)
        prompt = _LAYER1_PROMPT.format(
            context=json.dumps(ctx, default=str)[:8000]
        )
        reply = get_small_llm(temperature=0.0, timeout=30).invoke(prompt)
        text = getattr(reply, "content", None)
        if not isinstance(text, str):
            text = str(reply)
        lane, rationale = parse_layer1_decision(text)
        if lane is None:
            lane, rationale = LANE_SELECTIVE, (
                f"unparseable layer-1 reply: {rationale}"
            )
    except Exception as exc:
        lane, rationale = LANE_SELECTIVE, f"layer-1 triage degraded: {exc}"
        model = None
    if _observe:
        log_triage(
            job, 1, lane,
            f"would run lane={lane}: {rationale}", observe=True,
        )
        return ""
    try:
        job.triage_lane = lane
        job.save(update_fields=["triage_lane"])
    except Exception:
        pass
    log_triage(job, 1, lane, rationale)
    decision = build_decision(
        prior or job, job, lane, layer=1, rationale=rationale, model=model,
        coverage=_coverage_for_job(prior),
        extra={"source_job": {
            "id": getattr(prior, "id", None),
            "why": _source_why(job, prior),
        }},
    )
    write_triage_decision(job, decision)
    publish_triage_decision_fm(job, decision)
    return lane
