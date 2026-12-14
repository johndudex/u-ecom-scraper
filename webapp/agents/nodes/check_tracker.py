"""Check the site tracker and decide how to proceed.

Uses the ``Site`` Django model as the single source of truth.
"""

import json
import logging
import os

from langgraph.types import Command, interrupt

from src.seed_urls import first_criteria_url

from ..decisions import _parse_decision, build_decisions, is_cancel
from ..state import ScrapeState

logger = logging.getLogger(__name__)


def _get_project_root() -> str:
    try:
        from django.conf import settings
        return str(settings.PROJECT_ROOT)
    except Exception:
        pass
    return os.getcwd()


def _report_dict_passes(report) -> bool:
    """[wave-94 R31] Verdict predicate at the dict level — the PASS check
    shared by the file-based and FM-based evidence readers."""
    if not isinstance(report, dict):
        return False
    return str(report.get("overall_assessment") or "").strip().upper() == "PASS"


def _test_report_passes(path: str) -> bool:
    """[wave-93.2 D4] True when the report file exists AND its verdict is
    PASS (the route_after_testing verdict field). A FAIL report — prod 2647
    carried overall_assessment FAIL at confidence 0.90 — is evidence AGAINST
    reuse, never for it."""
    try:
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
    except (OSError, ValueError):
        return False
    return _report_dict_passes(report)


def _passing_generation_tier(slug: str, root: str, site=None) -> str | None:
    """[wave-94] The tier-returning sibling of ``_has_passing_generation`` —
    the ONE source of the SEAM v2 #9 eligible-evidence vocabulary (the
    create surfaces quote the returned string verbatim into the 409/422
    payloads and the decision artifact):

    - ``"passing test report"`` — a workspace or archive test_report.json
      whose verdict is PASS (the strongest artifact evidence);
    - ``"promoted scraper"`` — bare ``Site.has_scraper`` (the production key
      exists; a weaker proxy whose promotion may describe a generation other
      than the archived report's);
    - ``None`` — no evidence at all.
    """
    workspace_dir = os.path.join(root, "workspace", slug)
    if _test_report_passes(os.path.join(workspace_dir, "test_report.json")):
        return "passing test report"
    if _test_report_passes(
        os.path.join(root, "scrapers", slug, "analysis", "test_report.json")
    ):
        return "passing test report"
    if site is not None and bool(getattr(site, "has_scraper", False)):
        return "promoted scraper"
    return None


def _has_passing_generation(slug: str, root: str, site=None) -> bool:
    """[wave-93.2 D4] Evidence that some prior attempt produced a PASSING
    generation. Finalize publishes the analysis archive (test_report.json
    included) for EVERY job regardless of outcome, so bare artifact
    existence proves nothing — a failed attempt's artifacts must trigger
    full regeneration, never reuse. Evidence, strongest first:

    - workspace test_report.json with overall_assessment == "PASS": a run
      whose own testing passed — a watchdog re-drive may continue it;
    - scrapers/{slug}/analysis/test_report.json with PASS: the published
      archive of a passing attempt;
    - Site.has_scraper on the CALLER'S already-fetched row: set only when
      the FM production key exists, and the production key is written only
      from a SUCCESS finalize (graph._promote_scraper) — the proxy for "a
      valid scraper exists". Deliberately NO new query here: check_tracker
      hands the row it already loaded (keeps the wave-55 slug-reader census
      frozen).

    [wave-94 R21 NEW-2] single-derivation delegation: the tier logic lives
    ONLY in ``_passing_generation_tier`` — this predicate is its boolean
    view (behavior-identical for its frozen callers).
    """
    return _passing_generation_tier(slug, root, site=site) is not None


def _find_site(url: str):
    try:
        # [wave-76 G1] Delegate to the shared ladder: exact rstrip ->
        # scheme/slash variants -> slug arm with host equality. URL-exact
        # matches behave byte-identically; a drifted-URL re-run now finds
        # the Site row instead of silently full-rebuilding (prod 735).
        from scraper.site_match import find_site
        return find_site(url)
    except Exception as exc:
        logger.warning("check_tracker: could not query Site model: %s", exc)
        return None


def _clean_workspace(root: str, slug: str, keep_draft: bool = False,
                     exclude_job_id: int | None = None) -> None:
    import shutil

    from agents import invocation_registry

    workspace_dir = os.path.join(root, "workspace", slug)
    scrapers_dir = os.path.join(root, "scrapers", slug)

    # [wave-40 T11] This wipe is the other half of the workspace-vanish class
    # (prod 765/807): a same-slug sibling (783/790 accessorize ran
    # concurrently on different URLs — invisible to the URL-scoped dispatch
    # guard) must not lose its artifacts to this run's cleanup. Blocked →
    # tombstone the whole directory (same-filesystem rename into
    # workspace/_trash/, nothing lost) and leave the scrapers sweep alone
    # too; the sibling keeps a coherent tree and a later unblocked run
    # cleans again.
    blocked = invocation_registry.delete_blocked_reason(slug, exclude_job_id)
    if blocked:
        _where = invocation_registry.tombstone_into_trash(
            workspace_dir, slug, exclude_job_id
        )
        logger.warning(
            "check_tracker: workspace/%s NOT wiped — %s (%s)",
            slug, blocked, _where or "left in place",
        )
        return

    if os.path.isdir(workspace_dir):
        for fname in os.listdir(workspace_dir):
            # [wave-13 B1] ``keep_draft`` arms (re-drive re-entry) must not
            # destroy a draft THIS job wrote — setup_workspace's mtime guard
            # and per-job FM restore exist precisely for that work. The
            # force_full arm keeps keep_draft=False: a user-declared full
            # re-run must be able to kill a poisoned prior draft (job-12
            # class), so the sledgehammer stays available there.
            if keep_draft and fname == "scraper_draft.py":
                continue
            fpath = os.path.join(workspace_dir, fname)
            try:
                if os.path.isfile(fpath):
                    os.remove(fpath)
                elif os.path.isdir(fpath):
                    shutil.rmtree(fpath)
            except Exception as exc:
                logger.warning("check_tracker: failed to remove %s: %s", fpath, exc)
        logger.info("check_tracker: cleaned workspace/%s", slug)

    if os.path.isdir(scrapers_dir):
        for fname in os.listdir(scrapers_dir):
            if fname.startswith("output_") and fname.endswith(".json"):
                continue
            # [wave-13 B1] jobs/ is the per-job draft archive code_writer
            # snapshots to the FM and setup_workspace restores from — wiping
            # the local mirror destroyed the restore source mid-job. Never
            # sweep it here; FM-side retention is governed by artifacts.
            if fname == "jobs":
                continue
            fpath = os.path.join(scrapers_dir, fname)
            try:
                if os.path.isfile(fpath):
                    os.remove(fpath)
                elif os.path.isdir(fpath):
                    shutil.rmtree(fpath)
            except Exception as exc:
                logger.warning("check_tracker: failed to remove %s: %s", fpath, exc)
        logger.info("check_tracker: cleaned scrapers/%s (kept output files)", slug)


def _fields_changed(state, prior) -> bool:
    """[wave-36 F1] Resolved-vs-resolved when BOTH sides carry the mapping
    contract; either side legacy (no field_mapping blob) falls back to
    raw-vs-raw — today's byte-identical behavior. An alias-table change
    legitimately invalidates skip_code exactly once per deploy (plan F25):
    mapped state vs legacy prior reads as changed on the first re-drive."""
    state_resolved = state.get("resolved_fields")
    prior_blob = getattr(prior, "field_mapping", None)
    prior_resolved = (
        prior_blob.get("resolved_fields")
        if isinstance(prior_blob, dict) else None
    )
    if state_resolved is not None and prior_resolved is not None:
        return set(state_resolved) != set(prior_resolved)
    return set(state.get("target_fields") or []) != set(prior.target_fields or [])


def _prior_completed_job(url: str, exclude_pk: int | None = None):
    """The prior COMPLETED job for this URL the rescrape diff judges against —
    newest by ``completed_at``, never the running job itself. One definition,
    shared by the graph-side skip flags and the intake reuse gate, so the two
    can never disagree about which row is "prior".

    [wave-76 G1] URL drift (scheme/path variant — prod 735) missed the
    URL-exact filter entirely, so the selective diff saw "no prior" and paid
    a full run. Ladder now: (1) PRIMARY filter over the URL variant set
    {rstrip, rstrip+"/", scheme swap, scheme swap+"/"} — URL-exact matches
    keep today's behavior; (2) FALLBACK same-host, site-scoped newest-wins:
    ``url__icontains`` pulls a candidate SUPERSET only, exact netloc equality
    (www/port-stripped) is enforced in Python so a hostile URL that merely
    CONTAINS the victim hostname is never adopted."""
    from scraper.models import ScrapeJob
    from scraper.site_match import _url_host, _url_variants

    base = (url or "").rstrip("/")
    if not base:
        return None

    qs = ScrapeJob.objects.filter(
        url__in=sorted(_url_variants(url)),
        status=ScrapeJob.STATUS_COMPLETED,
    )
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    prior = qs.order_by("-completed_at").first()
    if prior is not None:
        return prior

    host = _url_host(url)
    if not host:
        return None
    candidates = ScrapeJob.objects.filter(
        url__icontains=host,
        status=ScrapeJob.STATUS_COMPLETED,
    )
    if exclude_pk:
        candidates = candidates.exclude(pk=exclude_pk)
    for prior in candidates.order_by("-completed_at"):
        if _url_host(prior.url) == host:
            return prior
    return None


def config_unchanged_since_prior(url: str, input_mode: str = "",
                                 search_criteria: str = "",
                                 target_fields=None) -> bool:
    """[wave-55 H4] True when the submitted config is identical to the newest
    prior COMPLETED job for this URL — the precondition for intake to opt into
    the selective-rescrape path instead of paying for a full rebuild.

    Raw-vs-raw by design: a job created at intake carries no field_mapping
    blob yet, so the resolved-vs-resolved arm of ``_fields_changed`` cannot
    apply (the same legacy fallback the graph-side diff uses).
    """
    prior = _prior_completed_job(url)
    if prior is None:
        return False
    if (input_mode or "") != (prior.input_mode or ""):
        return False
    if (search_criteria or "") != (prior.search_criteria or ""):
        return False
    return set(target_fields or []) == set(prior.target_fields or [])


def _archive_report_probe(slug: str, root: str) -> tuple[bool, bool, str]:
    """[wave-94 M5-b/D5; R31 accessor fix; critique D1 single-probe form] The
    GRAPH-side evidence probe: ONE FM roundtrip pair (``exists`` + ``read``,
    once) returning ``(passes, reachable, verdict)`` for the FM archive
    report (``scrapers/{slug}/analysis/test_report.json``).

    This is the one artifact setup_workspace actually re-hydrates on the
    reuse lane, so it is the only tier the drift arm accepts — a
    workspace-PASS a sibling blessed or a bare ``has_scraper`` promotion from
    a DIFFERENT generation never licenses the stamp.

    [R31] The accessor is ``src.artifacts`` (the File Master) — the SAME
    channel ``_restore_from_archive`` reads (setup_workspace), which the
    restore uses EXCLUSIVELY. The pre-fix implementation read the LOCAL
    ``root`` path instead, which on deployments where the FM storage is not
    the worker's local ``scrapers/`` tree (dev: FM volume vs container path;
    the local read was structurally dead — no local writer of this path
    exists) refused a restore-able PASS archive and fell the lane open to a
    full build. ``root`` stays in the signature for caller stability; it is
    no longer the evidence source.

    ``reachable=False`` means the probe ITSELF failed (FM down / malformed
    response) — the drift arm refuses with the DISTINCT
    ``archive_report_probe_failed`` reason so an RCA can tell "File Master
    down" from "no passing archive" (never silently conflated)."""
    try:
        import src.artifacts as artifacts

        key = artifacts.scrapers_key(slug, "analysis", "test_report.json")
        if not artifacts.exists(key):
            return False, True, ""
        report = json.loads(artifacts.read(key).decode("utf-8"))
    except Exception as exc:
        logger.warning(
            "check_tracker: FM archive report probe failed for %s (%s)", slug, exc
        )
        return False, False, ""
    if not isinstance(report, dict):
        return False, True, ""
    return (
        _report_dict_passes(report),
        True,
        str(report.get("overall_assessment") or "").strip().upper(),
    )


def _source_discovery_count(slug: str, root: str, prior=None) -> int | None:
    """[wave-94 M7 / R19 #4] The SOURCE generation's discovery count, for the
    route_after_testing yield-regression comparison. Ladder:

    - rung 0 ``prior.product_count`` — the source job's EXECUTED-RUN delivery
      count (int>0; not sample-bounded — the ``successful_extractions`` /
      ``sample_size`` fields are deliberately NOT read, both are
      tester-sample-bounded and would gut the check / false-fail small
      sites);
    - rungs 1-3 — the archive report's discovery-shaped fields (finalize
      publishes exactly these 5 files): ``discovery_coverage.discovered_urls``
      (int>0, or list→len>0), ``discovery_coverage.found`` (int>0),
      ``results.discovered_urls`` (int>0).

    Any absence/parse failure → None: the comparison is SKIPPED downstream
    (logged — never a false fail, never a false pass). The caller records
    WHICH rung supplied the count in ``evidence.source_discovered_rung``.
    """
    if prior is not None:
        try:
            pc = int(prior.product_count or 0)
        except (TypeError, ValueError):
            pc = 0
        if pc > 0:
            return pc
    try:
        # [R31 accessor fix] rungs 1-3 read the archive the same channel the
        # restore hydrates — src.artifacts (FM), not the local path.
        import src.artifacts as artifacts

        key = artifacts.scrapers_key(slug, "analysis", "test_report.json")
        if not artifacts.exists(key):
            return None
        report = json.loads(artifacts.read(key).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(report, dict):
        return None
    dc = report.get("discovery_coverage")
    if isinstance(dc, dict):
        v = dc.get("discovered_urls")
        if isinstance(v, list) and len(v) > 0:
            return len(v)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
        v = dc.get("found")
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    results = report.get("results")
    if isinstance(results, dict):
        v = results.get("discovered_urls")
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def listing_reuse_provenance(url: str) -> dict:
    """[wave-94 m3a] Provenance of the source generation the reuse lane adapts:
    ``{"source_job_id", "prior_listing", "owner_username"}`` or ``{}``.

    ``owner_username`` is written into the shared team artifact BY DESIGN
    (plan_v2 §2.6 — ``_prior_completed_job`` is not user-scoped, recorded and
    accepted). Used by the drift arm's meta and the confirm-site honesty
    writes."""
    from src.seed_urls import first_criteria_url

    prior = _prior_completed_job(url)
    if prior is None:
        return {}
    owner = ""
    try:
        if prior.user_id:
            owner = prior.user.username or ""
    except Exception:
        owner = ""
    return {
        "source_job_id": prior.id,
        "prior_listing": first_criteria_url(prior.search_criteria) or prior.url,
        "owner_username": owner,
    }


def listing_reuse_eligible(url, input_mode, search_criteria, target_fields,
                           page_type, site):
    """[wave-94] The ONE reuse-eligibility comparison for the DRIFT arm
    (plan_v2 §2.1, M1/M5/M6/D14; identity is the SEPARATE wave-55 comparator
    config_unchanged_since_prior — Resolution A ORs the two at the create
    surfaces). Returns (eligible, reason). Reason strings (also the artifact's
    refusal vocabulary): "passing test report" | "promoted scraper" |
    mode_not_list_page | site_not_found | site_not_complete | site_archived |
    no_passing_generation | fields_changed | page_type_changed |
    criteria_not_url_shaped | not_drifted.  [R19 #8/M4] force_full /
    triage_stamped are NOT returnable here — condition 6 is enforced
    caller-side (intake/partner: fresh creates, trivially satisfied;
    tasks._reuse_eligible: job.triage_lane; graph arm: state reads)."""
    # 1. wave-1 scope: the listing-reuse lane serves list_page jobs.
    if (input_mode or "") != "list_page":
        return False, "mode_not_list_page"
    # 2. the site row must be complete and live.
    if site is None:
        return False, "site_not_found"
    if (getattr(site, "status", "") or "") != "complete":
        return False, "site_not_complete"
    if bool(getattr(site, "is_archived", False)):
        return False, "site_archived"
    # 3. passing-generation evidence + tier. [M5 fix] the slug fallback is
    # ``site.slug`` alone — condition 2 guarantees site is not None and a
    # complete Site row always carries a slug.
    tier = _passing_generation_tier(
        str(site.slug or ""), _get_project_root(), site=site
    )
    if tier is None:
        return False, "no_passing_generation"
    # 4. field contract unchanged vs the source job — RAW-vs-RAW only (M6:
    # ``_fields_changed``'s resolved-vs-resolved is never consulted here).
    # ``url`` is the JOB URL — the sample URL the drift arm receives — so the
    # variant ladder + host-icontains fallback resolve the source generation.
    prior = _prior_completed_job(url)
    if prior is None:
        return False, "no_passing_generation"
    if set(target_fields or []) != set(prior.target_fields or []):
        return False, "fields_changed"
    if (page_type or "") != (prior.page_type or ""):
        return False, "page_type_changed"
    # 5. the new criteria must be URL-shaped and DRIFTED: an identical-config
    # resubmission is the IDENTITY arm's business (Resolution A — it prompts
    # via the OR'd comparator at the create surfaces and rides the EXISTING
    # config-diff arm at the graph with NO stamp).
    new_listing = first_criteria_url(search_criteria)
    if not new_listing:
        return False, "criteria_not_url_shaped"
    prior_listing = first_criteria_url(prior.search_criteria) or (prior.url or "")
    if new_listing.rstrip("/") == (prior_listing or "").rstrip("/"):
        return False, "not_drifted"
    return True, tier


def _listing_drift_reuse_arm(state, url: str, site):
    """[wave-94] The graph-side DRIFT arm — the ONE derivation behind the ONE
    ``reuse_listing`` writer (SEAM v2 #6 / M2 single-writer). Refuses
    ``force_full`` / ``triage_lane`` (condition 6, caller-side per R19 #8),
    then runs ``listing_reuse_eligible`` (ONE comparison definition), then
    its OWN evidence call ``_archive_report_passes`` — NOT the 3-tier helper
    (D5: the tier must be the artifact setup_workspace actually restores, and
    the bare ``has_scraper`` proxy's promotion may describe a different
    generation than the archived report). Returns ``(ok, reason, meta)``;
    ``meta`` is the provenance + graph-side evidence dict for the stamp."""
    if state.get("force_full") or (state.get("triage_lane") or ""):
        logger.warning(
            "check_tracker: reuse arm refused (condition 6 — force_full/"
            "triage-stamped runs are never listing-reuse runs)"
        )
        return False, "not_drifted", None
    try:
        ok, reason = listing_reuse_eligible(
            url,
            state.get("input_mode") or "",
            state.get("search_criteria") or "",
            state.get("target_fields"),
            state.get("page_type") or "",
            site,
        )
    except Exception as exc:
        logger.warning("check_tracker: reuse gate errored (%s)", exc)
        return False, "gate errored", None
    if not ok:
        return False, reason, None
    slug = str(getattr(site, "slug", "") or state.get("site_slug") or "")
    root = _get_project_root()
    # [critique D1] ONE probe (exists+read once) → (passes, reachable, verdict);
    # the FM-down refusal is DISTINCT from the not-passing refusal.
    archive_passes, archive_reachable, archive_verdict = _archive_report_probe(
        slug, root
    )
    if not archive_passes:
        if not archive_reachable:
            logger.warning(
                "check_tracker: [LISTING-REUSE] refused (archive_report_probe_failed) "
                "for %s — the File Master probe itself failed; refusing the lane "
                "loudly rather than silently full-building", slug,
            )
            return False, "archive_report_probe_failed", None
        logger.info(
            "check_tracker: [LISTING-REUSE] refused (archive_report_not_passing) "
            "for %s — the dispatch-time tier is stale at graph time", slug,
        )
        return False, "archive_report_not_passing", None
    # [R21 NEW-3(i)] the arm's prior fetch excludes the CURRENT job row —
    # a self-prior must never supply provenance (intake's fetch has no
    # exclusion; harmless asymmetry, re-derived here).
    prior = _prior_completed_job(url, exclude_pk=state.get("job_id", 0) or None)
    if prior is None:
        return False, "no_passing_generation", None
    count = _source_discovery_count(slug, root, prior=prior)
    rung = None
    if count is not None:
        try:
            if int(prior.product_count or 0) > 0:
                rung = "prior.product_count"
            else:
                rung = "archive_report"
        except (TypeError, ValueError):
            rung = "archive_report"
    meta = dict(listing_reuse_provenance(url))
    if not meta:
        return False, "no_passing_generation", None
    meta.update({
        "evidence_tier_graph": "archive_report_pass",
        "archive_report_verdict": archive_verdict,
        "archive_report_reachable": archive_reachable,
        "source_discovered": count,
        "source_discovered_rung": rung,
    })
    return True, reason, meta


def _compute_rescrape_skip_flags(state, url: str, site=None):
    """Compute selective skip flags for a rescrape based on config diff vs the
    prior completed job for this URL. Returns
    (skip_site, skip_product, skip_code, nav_changed).

    - site_analyzer is ALWAYS skippable (reads zero config fields; the site
      structure hasn't changed).
    - product_analyzer is skippable unless nav/search changed (the page-level
      field map is invariant to target_fields changes — normalize_fields re-filters).
    - code_writer is skippable unless fields or nav changed (the generated
      scraper bakes in the field map).

    [A5/wave-81] Scope authority inversion: for a triage-stamped patch run
    the stamp is AUTHORITATIVE over the diff — lane 3 forces
    skip_site_analysis=True, skip_product_analysis=True and
    skip_code_generation=False (the tester-first patch cycle needs the
    writer reachable even on an instruction-only rerun, whose diff would
    otherwise set skip_code=True → tester-pass → writer never runs). The
    check_accessibility ladder's lane-3 arm then routes straight to
    code_tester. Untriaged runs keep the diff-driven flags byte-identically.
    """
    if (state.get("triage_lane") or "") == "3_patch":
        logger.warning(
            "[TRIAGE] authority override — lane 3: tester-first patch cycle "
            "(skip_site_analysis/skip_product_analysis forced True, "
            "skip_code_generation forced False)"
        )
        # [wave-82 G3/P1] 4-tuple: nav_changed=False on an authority run —
        # the stamp is authoritative, the diff is not consulted.
        return True, True, False, False
    try:
        prior = _prior_completed_job(url, exclude_pk=state.get("job_id", 0))
        if not prior:
            logger.info("_compute_rescrape_skip_flags: no prior completed job → full run")
            return False, False, False, False

        fields_changed = _fields_changed(state, prior)
        nav_changed = (
            (state.get("input_mode") or "") != (prior.input_mode or "")
            or (state.get("search_criteria") or "") != (prior.search_criteria or "")
        )

        skip_site = True
        skip_product = not nav_changed
        skip_code = skip_product and not fields_changed
        # [wave-93.2 D4] The config diff proves the REQUEST is unchanged — it
        # proves nothing about the artifact set on disk, which finalize
        # publishes from the last attempt whatever its status. A failed
        # attempt's artifacts must regenerate, not reuse (prod 2647: a rerun
        # against a completed twin cascaded out on the stale FAIL 0.90
        # verdict without any generation).
        if skip_code and not _has_passing_generation(
            str(state.get("site_slug") or ""), _get_project_root(), site=site
        ):
            logger.info(
                "_compute_rescrape_skip_flags: stale-generation guard — no "
                "passing test report and no promoted scraper for %s; "
                "regenerating (skip_product/skip_code refused)",
                state.get("site_slug"),
            )
            skip_code = False
            skip_product = False

        logger.info(
            "_compute_rescrape_skip_flags: fields_changed=%s nav_changed=%s → skip(%s/%s/%s)",
            fields_changed, nav_changed, skip_site, skip_product, skip_code,
        )
        # [wave-82 G3] nav_changed rides out as the 4th flag — the ladder
        # re-walks navigation on it (graph.check_accessibility A12 arm).
        return skip_site, skip_product, skip_code, nav_changed
    except Exception as exc:
        logger.warning("_compute_rescrape_skip_flags: errored (%s) → full run", exc)
        return False, False, False, False


def _log_resume_invocation(state: ScrapeState, site_status: str, rescrape: bool) -> None:
    """[T3.13h] One SessionLog row when this invocation reuses a prior Site.

    During the 70-112 campaign, re-drives and new jobs against an EXISTING
    site were indistinguishable in the job log — "did this run re-inject the
    prior artifacts or start clean?" needed DB archaeology per job. Emitted
    once, at check_tracker, before any skip-flag resolution.
    """
    try:
        job_id = state.get("job_id")
        if not job_id:
            return
        from ..graph import _log_event_row

        _log_event_row(
            job_id,
            "check_tracker",
            "[RESUME-INVOCATION] site_status={status} rescrape={rescrape} "
            "force_full={force_full} input_mode={mode} — prior Site record "
            "reused (not a fresh site)".format(
                status=site_status,
                rescrape=rescrape,
                force_full=bool(state.get("force_full")),
                mode=state.get("input_mode", ""),
            ),
        )
    except Exception:
        pass


def _stamp_reuse_notes(job_id, meta: dict) -> None:
    """[wave-94] Read-modify-write the job's notes with the [LISTING-REUSE]
    stamp — the [SEEDS-FROM-FILE] channel shape (a ``.update()`` cannot
    append). Honesty must never fail the lane: wrapped try/except pass."""
    try:
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.filter(pk=job_id).first()
        if job is None:
            return
        line = (
            "\n[LISTING-REUSE] reusing the passing scraper for {slug} "
            "(source job #{sid}, listing {prior}) against the new listing "
            "{new}; baseline test runs before execution; failure falls back "
            "to a full build.".format(
                slug=meta.get("slug") or "",
                sid=meta.get("source_job_id") or "?",
                prior=str(meta.get("prior_listing") or "")[:200],
                new=str(meta.get("new_listing") or "")[:200],
            )
        )
        job.notes = ((job.notes or "") + line).strip()
        job.save(update_fields=["notes"])
    except Exception:
        pass


def _log_reuse_row(state, message: str) -> None:
    """[wave-94] One SessionLog row per reuse-lane event — verbatim
    ``_log_resume_invocation`` pattern. Honesty-only: never raises."""
    try:
        job_id = state.get("job_id")
        if not job_id:
            return
        from ..graph import _log_event_row

        _log_event_row(job_id, "check_tracker", "[LISTING-REUSE] " + str(message))
    except Exception:
        pass


def _write_reuse_decision(slug: str, decision: dict) -> None:
    """[wave-94] The ``write_triage_decision`` + ``publish_triage_decision_fm``
    TWO-function pattern for the reuse decision artifact: a workspace mirror
    (never raises) + the FM ``scrapers/{slug}/analysis/reuse_decision.json``
    key (best-effort). The fallback node and the tester node merge-read-update
    this same artifact via ``_merge_reuse_decision``."""
    try:
        from pathlib import Path

        from django.conf import settings

        base = Path(str(settings.PROJECT_ROOT)) / "workspace" / slug
        base.mkdir(parents=True, exist_ok=True)
        (base / "reuse_decision.json").write_text(
            json.dumps(decision, indent=2, default=str), encoding="utf-8"
        )
    except Exception:
        pass
    try:
        import src.artifacts as artifacts

        artifacts.write_json(
            artifacts.scrapers_key(slug, "analysis", "reuse_decision.json"),
            decision,
        )
    except Exception:
        pass


def _merge_reuse_decision(slug: str, updates: dict) -> dict:
    """[wave-94] Merge-read-update of the reuse decision artifact (workspace
    mirror first, then the FM key as the fallback source). Returns the merged
    dict (``{}`` when nothing existed). Best-effort — honesty writes never
    fail the lane."""
    existing: dict = {}
    try:
        from pathlib import Path

        from django.conf import settings

        p = Path(str(settings.PROJECT_ROOT)) / "workspace" / slug / "reuse_decision.json"
        if p.is_file():
            parsed = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
    except Exception:
        existing = {}
    if not existing:
        try:
            import src.artifacts as artifacts

            raw = artifacts.read(
                artifacts.scrapers_key(slug, "analysis", "reuse_decision.json")
            )
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:
            existing = {}
    # One-level deep merge for dict values: the tester/fallback updates target
    # sub-keys of ``evidence`` and must not clobber the confirm-site's
    # source_discovered / evidence_tier_graph entries.
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(existing.get(k), dict):
            merged = dict(existing[k])
            merged.update(v)
            existing[k] = merged
        else:
            existing[k] = v
    _write_reuse_decision(slug, existing)
    return existing


def check_tracker(state: ScrapeState) -> Command:
    """Read the Site model, set skip-flags, and route appropriately.

    Handles four cases:

    1. **Site not found** — create a new ``Site`` entry with status
       ``in_progress`` and proceed to ``setup_workspace``.
    2. **Site complete** — if ``full_extraction`` is implied, auto-proceed;
       otherwise interrupt with reason ``re_scrape`` (HIP #1).
    3. **Site failed** — interrupt with reason ``retry_failed`` (HIP #2).
    4. **Site in_progress** — clean workspace and start fresh.
    """
    url = state["url"]
    slug = state["site_slug"]
    sample_only: bool = state.get("sample_only", False)
    full_extraction = not sample_only
    rescrape: bool = state.get("rescrape", False)
    site_type: str = state.get("site_type", "shopping")
    input_mode: str = state.get("input_mode", "")

    root = _get_project_root()
    site = _find_site(url)

    if site is None:
        return _handle_new_site(url, slug, site_type)

    _log_resume_invocation(state, site.status, rescrape)

    # ── Selective rescrape: skip stages whose inputs didn't change ───────
    # Instead of wiping + re-running everything, compute a config diff vs the
    # prior completed job for this URL and set selective skip flags. The
    # existing check_accessibility cascade + setup_workspace preserve-set
    # handle the rest. DON'T call _clean_workspace (the force_full arm below
    # is the ONE exception) — preserve the analysis archive in
    # scrapers/{slug}/analysis/ for setup_workspace to re-hydrate.
    if rescrape and site.status in ("complete", "in_progress"):
        # [wave-94] the ONE reuse derivation + the ONE reuse_listing writer
        # live HERE (SEAM v2 #6 / M2 — no dispatch pre-stamp exists to
        # reconcile). ``_reuse_meta`` stays None on every non-reuse path:
        # force_full (condition 6, caller-side), a drift-arm refusal, or an
        # errored gate (a broken reuse gate costs pipeline time, never a
        # job — refusals fall open to the config-diff path below, and the
        # identity case lands there with NO stamp by design, Resolution A).
        _reuse_meta: dict | None = None
        if state.get("force_full"):
            # Full re-run (explicit user intent from the Full re-run button):
            # NO selective reuse, NO archive re-hydration. Wipe the workspace
            # AND the analysis archive (output_*.json history is kept) so a
            # killed/poisoned prior run can't re-inject stale artifacts
            # (job-12 class), then regenerate every phase. Note the flags must
            # be forced False HERE — _compute_rescrape_skip_flags would still
            # return True for a completed twin and setup_workspace re-hydrates
            # anything a True flag names.
            _clean_workspace(root, slug, exclude_job_id=state.get("job_id"))
            skip_site = skip_product = skip_code = False
            # [wave-82 G3] a full re-run re-walks everything — it must never
            # inherit a stale nav_changed from a previous state.
            nav_changed = False
            logger.info(
                "check_tracker: FULL re-run for '%s' — workspace + analysis "
                "archive wiped, every phase regenerates", slug,
            )
        else:
            # [wave-94] drift arm (M5/D5): consented + fully re-derived here —
            # one derivation site, one writer (SEAM v2 #6). Refusal falls
            # open to the config-diff path below (a broken reuse gate costs
            # pipeline time, never a job) — the identity case lands there
            # too (the arm refuses `not_drifted` for identical criteria).
            if state.get("reuse_consent") is True:
                try:
                    _ok, _why, _meta = _listing_drift_reuse_arm(state, url, site)
                    if _ok:
                        skip_site = skip_product = skip_code = True
                        nav_changed = False
                        _reuse_meta = _meta
                        logger.info(
                            "check_tracker: [LISTING-REUSE] drift arm confirmed "
                            "for '%s' (source job #%s) — baseline reuse lane armed",
                            slug, _meta.get("source_job_id"),
                        )
                    else:
                        logger.info(
                            "check_tracker: [LISTING-REUSE] refused (%s) for '%s' "
                            "→ config-diff path", _why, slug,
                        )
                except Exception as _exc:
                    logger.warning("check_tracker: reuse arm errored (%s) → config-diff", _exc)
            if _reuse_meta is None:
                skip_site, skip_product, skip_code, nav_changed = _compute_rescrape_skip_flags(state, url, site=site)
                logger.info(
                    "check_tracker: selective rescrape for '%s' → skip_site=%s skip_product=%s skip_code=%s nav_changed=%s",
                    slug, skip_site, skip_product, skip_code, nav_changed,
                )
        if site.status != "in_progress":
            site.status = "in_progress"
            site.save(update_fields=["status"])
        # [wave-94] the single reuse_listing stamp build (SEAM v2 #6). No
        # downstream gate can see stage=="baseline" unless THIS branch
        # stamped it; the declared-key None write is inert for every
        # == "baseline" gate.
        if _reuse_meta is not None:
            _new_listing = first_criteria_url(state.get("search_criteria") or "") or url
            _reuse_update = {
                "stage": "baseline",
                "source_job_id": _reuse_meta.get("source_job_id"),
                "prior_listing": _reuse_meta.get("prior_listing"),
                "new_listing": _new_listing,
                "evidence": {
                    "evidence_tier_graph": _reuse_meta.get("evidence_tier_graph"),
                    "source_discovered": _reuse_meta.get("source_discovered"),
                    "source_discovered_rung": _reuse_meta.get("source_discovered_rung"),
                },
                "baseline_attempts": 0,
            }
            _notes_meta = dict(_reuse_meta)
            _notes_meta.update({"slug": slug, "new_listing": _new_listing})
            _stamp_reuse_notes(state.get("job_id"), _notes_meta)
            _log_reuse_row(
                state,
                "reusing the passing scraper for {slug} (source job #{sid}, "
                "listing {prior}) against the new listing {new}; baseline "
                "test runs before execution; failure falls back to a full "
                "build.".format(
                    slug=slug,
                    sid=_reuse_meta.get("source_job_id") or "?",
                    prior=str(_reuse_meta.get("prior_listing") or "")[:200],
                    new=str(_new_listing)[:200],
                ),
            )
            _write_reuse_decision(slug, {
                "decision": "reuse_baseline",
                "source_job_id": _reuse_meta.get("source_job_id"),
                "source_job_owner": _reuse_meta.get("owner_username") or "",
                "prior_listing": _reuse_meta.get("prior_listing"),
                "new_listing": _new_listing,
                "evidence": {
                    "evidence_tier_graph": _reuse_meta.get("evidence_tier_graph"),
                    "archive_report_verdict": _reuse_meta.get("archive_report_verdict"),
                    "source_discovered": _reuse_meta.get("source_discovered"),
                    "source_discovered_rung": _reuse_meta.get("source_discovered_rung"),
                    # [D10] auditable one-shot counter — 0 at confirm,
                    # incremented by the fallback node's merge.
                    "baseline_attempts": 0,
                },
                "stage": "baseline",
                "outcome": "baseline_started",
            })
        else:
            _reuse_update = None
        # [wave-68 e2e RCA] known_site_rerun is the TRUE known-site marker —
        # nav_skill_review's only gate signal. It mirrors skip_site here
        # (force_full regenerates navigation, so its skills re-review) and is
        # deliberately NOT set by _accessibility_goto, whose skip_site_analysis
        # is a nav-mode latency optimization with no known-site semantics.
        return Command(
            update={
                "site_status": "in_progress",
                "skip_site_analysis": skip_site,
                "skip_product_analysis": skip_product,
                "skip_code_generation": skip_code,
                "known_site_rerun": skip_site,
                # [wave-82 G3] stamped so the check_accessibility ladder can
                # re-walk navigation (browser_traverse) on a nav-changed rerun
                # instead of validate_analysis against a stale/empty walk.
                "nav_changed": nav_changed,
                # [wave-94] the reuse stamp rides Command(update) as a NEW key
                # beside known_site_rerun/nav_changed — the pinned 4-tuple
                # stays 4-wide (wave82:328-342); state.py declares the key
                # (wave-36 M7 rule — undeclared keys are silently stripped).
                "reuse_listing": _reuse_update,
            },
            goto="setup_workspace",
        )

    if site.status == "complete":
        return _handle_complete(site, slug, full_extraction, state.get("skip_approvals", False))
    if site.status == "failed":
        return _handle_failed(site, slug, state.get("skip_approvals", False))
    if site.status == "in_progress":
        return _handle_in_progress(site, slug, root, input_mode,
                                   job_id=state.get("job_id"))

    logger.warning("check_tracker: unknown status '%s' for %s, treating as new", site.status, url)
    return _handle_new_site(url, slug, site_type)


def _handle_new_site(url: str, slug: str, site_type: str = "shopping") -> Command:
    try:
        from scraper.models import Site
        from scraper.site_match import find_site

        # [wave-76 G1] find_site (exact -> variants -> slug with host
        # equality) replaces the URL-variant-only lookup: this IS the
        # duplicate-slug adoption — a drifted-URL job on an existing slug is
        # adopted + unarchived here instead of the Site.objects.create below
        # dying on site_slug_unique (swallowed in prod 735 → the run
        # proceeded site-less, no skip flags). [wave-27 W27-3 trailing-slash
        # variants are subsumed by the ladder.]
        site = find_site(url)
        if site:
            if site_type and not site.site_type:
                site.site_type = site_type
            # [wave-27 W27-3] Explicit user intent beats a stale archive — a
            # newly submitted job for an archived site un-archives it so no
            # job is ever silently blocked by an old cleanup action.
            if getattr(site, "archived_at", None) is not None:
                site.archived_at = None
                logger.info(
                    "check_tracker: archived site '%s' auto-unarchived by new job",
                    slug,
                )
            site.status = "in_progress"
            site.save(update_fields=["status", "site_type", "archived_at"])
            logger.info(
                "check_tracker: existing site '%s' updated to in_progress (was %s)",
                slug,
                site.status,
            )
        else:
            Site.objects.create(
                url=url.rstrip("/"),
                name=slug,
                slug=slug,
                site_type=site_type,
                status="in_progress",
            )
            logger.info("check_tracker: new site created → %s (type=%s)", slug, site_type)
    except Exception as exc:
        logger.warning("check_tracker: failed to create/update site: %s", exc)

    return Command(
        update={
            "site_status": "in_progress",
        },
        goto="setup_workspace",
    )


def _handle_complete(site, slug: str, full_extraction: bool, skip: bool = False) -> Command:
    logger.info("check_tracker: site '%s' already complete", slug)

    # Intake jobs run unattended — skip the re-scrape confirmation, proceed.
    if skip:
        logger.info("check_tracker: skip_approvals → auto re-scrape '%s'", slug)
        site.status = "in_progress"
        site.save(update_fields=["status"])
        return Command(
            update={"site_status": "in_progress", "human_response": {"decision": "approve"}},
            goto="setup_workspace",
        )

    if full_extraction:
        return Command(
            update={
                "site_status": "in_progress",                "skip_site_analysis": False,
                "skip_product_analysis": False,
                "skip_code_generation": False,
            },
            goto="setup_workspace",
        )

    human_response = interrupt({
        "reason": "re_scrape",
        "message": f"Site '{slug}' was already scraped successfully. Re-scrape?",
        "site_entry": {"url": site.url, "status": site.status},
        "decisions": build_decisions(
            approve_label="Yes, re-scrape",
            reject_label="Cancel",
            reject_with_feedback=False,
        ),
    })

    decision = _parse_decision(human_response)
    if is_cancel(decision):
        return Command(
            update={
                "site_status": "complete",
                "human_response": decision,
            },
            goto="__end__",
        )

    site.status = "in_progress"
    site.save(update_fields=["status"])

    return Command(
        update={
            "site_status": "in_progress",
            "human_response": decision,
        },
        goto="setup_workspace",
    )


def _handle_failed(site, slug: str, skip: bool = False) -> Command:
    logger.info("check_tracker: site '%s' previously failed, asking user", slug)

    # Intake jobs run unattended — skip the retry confirmation, proceed.
    if skip:
        logger.info("check_tracker: skip_approvals → auto retry '%s'", slug)
        site.status = "in_progress"
        site.save(update_fields=["status"])
        return Command(
            update={"site_status": "in_progress", "human_response": {"decision": "approve"}},
            goto="setup_workspace",
        )

    human_response = interrupt({
        "reason": "retry_failed",
        "message": f"Site '{slug}' previously failed. Retry from the beginning?",
        "site_entry": {"url": site.url, "status": site.status},
        "decisions": build_decisions(
            approve_label="Yes, retry",
            reject_label="Cancel",
            reject_with_feedback=False,
        ),
    })

    decision = _parse_decision(human_response)
    if is_cancel(decision):
        return Command(
            update={
                "site_status": "failed",
                "human_response": decision,
            },
            goto="__end__",
        )

    return Command(
        update={
            "site_status": "in_progress",
            "human_response": decision,
        },
        goto="setup_workspace",
    )


def _handle_in_progress(site, slug: str, root: str, input_mode: str = "",
                        job_id: int | None = None) -> Command:
    logger.info("check_tracker: site '%s' in_progress from a previous run, checking for existing artifacts", slug)

    # For navigation mode, always start fresh — don't skip to product analysis
    # based on cached artifacts from a previous url_list run
    if input_mode == "navigation":
        logger.info(
            "check_tracker: navigation mode — starting fresh (ignoring cached artifacts)"
        )
        # keep_draft: a watchdog re-drive of a navigation job must not lose the
        # draft its own writer already produced (jobs-79/80 class).
        _clean_workspace(root, slug, keep_draft=True, exclude_job_id=job_id)
        return Command(
            update={
                "site_status": "in_progress",                "skip_site_analysis": False,
                "skip_product_analysis": False,
                "skip_code_generation": False,
            },
            goto="setup_workspace",
        )

    workspace_dir = os.path.join(root, "workspace", slug)
    skip_site = os.path.isfile(os.path.join(workspace_dir, "site_analysis.json"))
    skip_product = os.path.isfile(os.path.join(workspace_dir, "product_analysis.json"))
    skip_code = os.path.isfile(os.path.join(workspace_dir, "scraper_draft.py"))

    # [wave-93.2 D4] Stale-generation guard: bare artifact existence proves
    # nothing — finalize publishes analysis artifacts for EVERY attempt, so
    # a stuck in_progress site can carry a draft + a FAIL report from a
    # failed run (prod 2647: the rerun skipped the writer entirely and
    # cascaded out on the stale 0.90 FAIL verdict without any generation).
    # skip_code_generation (and the coupled content-analysis skip) must
    # require evidence of a PASSING generation; anything else regenerates.
    if skip_code and not _has_passing_generation(slug, root, site=site):
        logger.info(
            "check_tracker: stale-generation guard for %s — draft/analysis "
            "artifacts belong to a FAILED attempt (no passing test report, "
            "no promoted scraper); regenerating (skip_product/skip_code "
            "refused)", slug,
        )
        skip_code = False
        skip_product = False

    if skip_site and skip_product and skip_code:
        logger.info(
            "check_tracker: all artifacts exist for %s, skipping to testing (skip_site=%s, skip_product=%s, skip_code=%s)",
            slug, skip_site, skip_product, skip_code,
        )
        return Command(
            update={
                "site_status": "in_progress",                "skip_site_analysis": True,
                "skip_product_analysis": True,
                "skip_code_generation": True,
                "known_site_rerun": True,
            },
            goto="setup_workspace",
        )

    if skip_site and skip_product:
        logger.info("check_tracker: site+product analysis exist for %s, skipping to code gen", slug)
        return Command(
            update={
                "site_status": "in_progress",                "skip_site_analysis": True,
                "skip_product_analysis": True,
                "skip_code_generation": False,
                "known_site_rerun": True,
            },
            goto="setup_workspace",
        )

    if skip_site:
        logger.info("check_tracker: site analysis exists for %s, skipping to product analysis", slug)
        return Command(
            update={
                "site_status": "in_progress",                "skip_site_analysis": True,
                "skip_product_analysis": False,
                "skip_code_generation": False,
                "known_site_rerun": True,
            },
            goto="setup_workspace",
        )

    logger.info("check_tracker: no artifacts for %s, starting from scratch", slug)
    _clean_workspace(root, slug, keep_draft=True, exclude_job_id=job_id)

    return Command(
        update={
            "site_status": "in_progress",
            "skip_site_analysis": False,
            "skip_product_analysis": False,
            "skip_code_generation": False,
        },
        goto="setup_workspace",
    )
