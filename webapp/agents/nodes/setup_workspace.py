"""Create the workspace and output directories required by downstream nodes.

The LOCAL ``workspace/{slug}/`` tree stays on the worker's own volume (internal
pipeline scratch). Published artifacts (``scrapers/``) live in the File Master —
so workspace↔scrapers moves are now local↔FM round-trips.
"""

import json
import logging
import os
import shutil
from typing import Any

from ..state import ScrapeState

logger = logging.getLogger(__name__)

PRESERVE_FILES: set[str] = set()


def _get_project_root() -> str:
    try:
        from django.conf import settings

        if hasattr(settings, "PROJECT_ROOT"):
            return str(settings.PROJECT_ROOT)
    except Exception:
        pass
    return os.getcwd()


def _filter_seed_urls(urls: list, job_url: str) -> list[str]:
    """[A4] Sanitize the seed URL list before it reaches the scraper.

    Job 45 burned ~17 minutes of test cycles on a seed list polluted with
    non-item URLs (pagination links, nav links, a different domain). Job-133
    (athleta.gap.com) then showed the registrable-domain rule was too loose —
    gap.com family links passed it and poisoned every downstream phase.

    [wave-14 job-133] The rule now lives in ``src/seed_urls.py`` and is
    FULL-HOST equality (www-stripped) — shared by every surface that writes,
    redirects, or promotes an ``input_urls.json`` so the intake path, the FM
    sync, the re-run view, and the run_scraper hygiene belt can never
    disagree about what a legitimate seed is.
    """
    from src.seed_urls import dropped_summary, seed_report

    kept, dropped = seed_report(urls, job_url)
    if dropped:
        logger.warning(
            "setup_workspace: filtered seed URLs — kept %d, dropped %s",
            len(kept),
            dropped_summary(dropped),
        )
    return kept


def _publish_leftover_outputs(workspace_dir: str, slug: str) -> int:
    """Publish any leftover workspace output_*.json to the File Master.

    Safety net for outputs left in workspace by a crashed prior run (the normal
    publish happens in _finalize_job). Reads local, writes FM key, removes local.
    """
    import src.artifacts as artifacts

    moved = 0
    if not os.path.isdir(workspace_dir):
        return moved
    for fname in os.listdir(workspace_dir):
        if fname.startswith("output_") and fname.endswith(".json"):
            src = os.path.join(workspace_dir, fname)
            if os.path.isfile(src):
                try:
                    with open(src, "rb") as _f:
                        artifacts.write(artifacts.scrapers_key(slug, fname), _f.read())
                    os.remove(src)
                    moved += 1
                except Exception as exc:
                    logger.warning("setup_workspace: failed to publish %s: %s", src, exc)
    return moved


def _clean_stale_artifacts(workspace_dir: str, preserve: set[str] | None = None) -> int:
    removed = 0
    if not os.path.isdir(workspace_dir):
        return removed
    skip = preserve if preserve is not None else PRESERVE_FILES
    for fname in os.listdir(workspace_dir):
        if fname not in skip:
            fpath = os.path.join(workspace_dir, fname)
            try:
                if os.path.isfile(fpath):
                    os.remove(fpath)
                    removed += 1
                elif os.path.isdir(fpath):
                    shutil.rmtree(fpath)
                    removed += 1
            except Exception as exc:
                logger.warning("setup_workspace: failed to remove %s: %s", fpath, exc)
    return removed


def _restore_from_archive(
    slug: str,
    workspace_dir: str,
    filename: str,
    status: dict[str, str] | None = None,
) -> bool:
    """Re-hydrate an artifact from the File Master (scrapers/{slug}/analysis/)
    into the LOCAL workspace, if the workspace copy is missing (selective re-run
    — the workspace was rmtree'd by _finalize_job).

    M4 copy-path guard: a corrupt FM copy is quarantined (``.corrupt``) rather
    than faithfully restored — re-hydrating corrupt bytes is how corruption
    became durable across jobs (job 10's author consumed a poisoned artifact
    this way). Repairable bytes land repaired; unrepairable bytes never land.

    S5 salvage honesty: repair passes 2/2b/3 are LOSSY (content after the
    parse-error position is dropped; every lossy note says "salvage"). A
    lossy-salvaged FM copy is REFUSED and ``status[filename]`` is set to
    ``"salvage-refused"`` so the caller can clear the skip flag — the phase
    must re-run fresh rather than trust a 1-of-N artifact (job-12 round 2:
    stale-artifact re-injection). Lossless repairs (0b control chars, 1 bad
    escapes) still re-hydrate repaired."""
    import src.artifacts as artifacts

    dst = os.path.join(workspace_dir, filename)
    if os.path.isfile(dst):
        return False
    key = artifacts.scrapers_key(slug, "analysis", filename)
    try:
        if artifacts.exists(key):
            _bytes = artifacts.read(key)
            if filename.endswith(".json"):
                try:
                    from ..tools.filesystem_tools import guard_json_bytes
                except Exception as exc:  # pragma: no cover
                    logger.warning(
                        "setup_workspace: guard unavailable for %s: %s", filename, exc
                    )
                    guard_json_bytes = None
                if guard_json_bytes is not None:
                    guarded, note = guard_json_bytes(_bytes)
                    if guarded is None:
                        logger.error(
                            "setup_workspace: FM copy of %s is corrupt and "
                            "unrepairable (%s) — NOT re-hydrated; downstream "
                            "will treat the artifact as missing", filename, note,
                        )
                        return False
                    if note and "salvage" in note:
                        if status is not None:
                            status[filename] = "salvage-refused"
                        logger.error(
                            "setup_workspace: FM copy of %s is a LOSSY salvage "
                            "(%s) — NOT re-hydrated; clearing the skip flag so "
                            "the phase re-runs fresh", filename, note,
                        )
                        return False
                    if note:
                        logger.warning(
                            "setup_workspace: FM copy of %s was corrupt — "
                            "re-hydrating REPAIRED version (%s)", filename, note,
                        )
                    _bytes = guarded
            os.makedirs(workspace_dir, exist_ok=True)
            with open(dst, "wb") as _f:
                _f.write(_bytes)
            logger.info("setup_workspace: re-hydrated %s from FM analysis/", filename)
            return True
    except Exception as exc:
        logger.warning("setup_workspace: failed to re-hydrate %s: %s", filename, exc)
    return False


def _restore_job_draft_from_fm(state: dict, slug: str, workspace_dir: str) -> None:
    """Restore THIS job's own draft archive when the workspace draft is gone.

    [jobs-79/80] code_writer snapshots every draft it completes to
    ``scrapers/{slug}/jobs/scraper-draft-{job_id}.py`` — promotion to
    production only happens at cleanup, which a wedged run never reaches.
    [wave-32 D3] When the latest archive does not parse (a broken snapshot
    must not become the resume base), prefer the known-good ``-good`` freeze.
    """
    _draft_in_ws = os.path.join(workspace_dir, "scraper_draft.py")
    if os.path.isfile(_draft_in_ws) or not state.get("job_id"):
        return
    try:
        import src.artifacts as artifacts

        from ..draft_safety import draft_good_key, payload_parses

        _per_job_key = artifacts.scrapers_key(
            slug, "jobs", f"scraper-draft-{state.get('job_id')}.py"
        )
        if not artifacts.exists(_per_job_key):
            return
        _payload = artifacts.read(_per_job_key)
        if not payload_parses(_payload):
            _good_key = draft_good_key(slug, state.get("job_id"))
            if artifacts.exists(_good_key):
                _good_payload = artifacts.read(_good_key)
                if payload_parses(_good_payload):
                    _payload = _good_payload
                    logger.info(
                        "setup_workspace: latest archive unparseable — using the "
                        "known-good freeze (job %s)", state.get("job_id"),
                    )
        with open(_draft_in_ws, "wb") as _f:
            _f.write(_payload)
        logger.info(
            "setup_workspace: restored scraper_draft.py from THIS job's FM "
            "draft archive (job %s)", state.get("job_id"),
        )
    except Exception as exc:
        logger.warning("setup_workspace: per-job draft restore failed: %s", exc)


def _seed_urls_for_workspace(state: ScrapeState, input_urls: list[str]) -> list[str]:
    """Seed URLs to write as ``workspace/input_urls.json`` (may be emptied).

    [wave-51 T8] A search_term job's discovery is query-owned: the Site's
    stored URL list is the PREVIOUS job's discovery (job 499 inherited 497's
    20 electrical-category PDPs), and a stale seed poisons everything
    downstream — the tester's seed-driven VERIFICATION run (20/20
    real-but-wrong rows → ``PASS_VIA_SEED_ONLY``) and route_after_testing's
    ground-truth override (>=3 "real" items overriding the tester's FAIL).
    Never seed a search_term workspace; every other mode keeps the wave-14
    seed contract (their workspace seed is meaningful).

    [wave-94] Same rule for the listing-reuse lane: the reuse listing is the
    NEW listing — the Site's stored URL list is the PRIOR job's discovery.
    The file stays ABSENT (the wave-93.2 D3 materializer stages the NEW
    listing when a run forces a seed; never Site.input_urls).
    """
    if state.get("input_mode") == "search_term":
        if input_urls:
            logger.info(
                "setup_workspace: search_term job — NOT seeding input_urls.json "
                "(discovery is query-owned; the Site URL list belongs to prior jobs)"
            )
        return []
    if (state.get("reuse_listing") or {}).get("stage") == "baseline":
        if input_urls:
            logger.info(
                "setup_workspace: [LISTING-REUSE] reuse lane — NOT seeding "
                "input_urls.json (the new listing is staged by the D3 "
                "materializer when a run forces it; the Site URL list belongs "
                "to the prior job)"
            )
        return []
    return input_urls


def _sweep_foreign_src(root: str, job_created_ts: float | None) -> bool:
    """Remove ``workspace/src/`` when it is not THIS job's work.

    [wave-55 C1] Job 1156 minted a 4-module site-local ``src`` package there on
    2026-10-01 and it was still live on 2026-10-05: ``/app/workspace`` is a
    PERSISTENT Railway volume (on celery-worker AND celery-events), so nothing
    in the pipeline — and nothing in the deploy — ever removed it. The
    stale-artifact wipe below only clears ``workspace/{slug}/``, so the shadow
    sat outside every cleanup path and its "NO proxy anywhere" ladder both
    crashed 30/79 drafts at import and misled writers at read time.

    No file in the tree at/after THIS job's created_at (same 60s grace the
    draft guard uses) means it is cross-run residue, not live work — rmtree it
    before this job's directory is staged. No timestamp to judge against →
    leave it (a sweep must never guess at a concurrent job's files).
    """
    if not job_created_ts:
        return False
    shadow_dir = os.path.join(root, "workspace", "src")
    if not os.path.isdir(shadow_dir):
        return False
    floor = job_created_ts - 60
    for dirpath, _dirnames, filenames in os.walk(shadow_dir):
        for fname in filenames:
            try:
                if os.path.getmtime(os.path.join(dirpath, fname)) >= floor:
                    logger.info(
                        "setup_workspace: workspace/src has a file written by "
                        "THIS job (%s) — leaving it alone", fname,
                    )
                    return False
            except OSError:
                return False
    try:
        shutil.rmtree(shadow_dir)
        logger.warning(
            "setup_workspace: removed stale workspace/src/ shadow tree "
            "(no file newer than this job) — it shadows the pipeline's src/ "
            "package for every draft on this volume"
        )
        return True
    except OSError as exc:
        logger.warning("setup_workspace: could not remove workspace/src: %s", exc)
        return False


def setup_workspace(state: ScrapeState) -> dict[str, Any]:
    """Ensure ``workspace/{slug}/`` and ``logs/`` exist (LOCAL), publish any
    leftover outputs to the File Master, and re-hydrate skipped analysis
    artifacts from FM for selective re-runs.

    All directory creation is idempotent (``exist_ok=True``). ``workspace/`` is
    the worker's own scratch volume; ``scrapers/`` lives in the File Master.
    """
    slug = state["site_slug"]
    root = _get_project_root()

    workspace_dir = os.path.join(root, "workspace", slug)

    for d in (workspace_dir, os.path.join(root, "logs")):
        os.makedirs(d, exist_ok=True)

    moved = _publish_leftover_outputs(workspace_dir, slug)
    if moved:
        logger.info("setup_workspace: published %d leftover output files to FM for %s", moved, slug)

    skip_files: set[str] = set(PRESERVE_FILES)
    if state.get("skip_site_analysis"):
        skip_files.add("site_analysis.json")
    if state.get("skip_product_analysis"):
        skip_files.add("product_analysis.json")
    if state.get("skip_code_generation"):
        skip_files.add("scraper_draft.py")

    # [jobs-79/80] A watchdog re-drive of the SAME job must not destroy the
    # job's own in-flight work: on a first-time site no skip_* flags are set,
    # so the wipe below deleted `scraper_draft.py` that this job's writer had
    # written (and the tester had already validated) — the re-drive then
    # depended on a code_writer no-op regenerating it, 3 tester cycles
    # CRASHed on the missing file, and the job died "cascade exhausted" with
    # a working draft it had owned an hour earlier. A draft written after
    # THIS job was created is live work, not stale cross-run residue; older
    # drafts (prior jobs / user full re-runs, new created_at) still wipe.
    # discovered_urls_checkpoint.json is deliberately NOT protected — the H3
    # contamination bug depends on it never surviving into a fresh run.
    _job_created = None
    try:
        from scraper.models import ScrapeJob

        _job = ScrapeJob.objects.filter(pk=state.get("job_id")).only("created_at").first()
        if _job is not None:
            _job_created = _job.created_at.timestamp()
    except Exception as exc:
        logger.warning("setup_workspace: could not read job created_at: %s", exc)
    _draft_in_ws = os.path.join(workspace_dir, "scraper_draft.py")
    if not state.get("skip_code_generation") and os.path.isfile(_draft_in_ws) and _job_created:
        try:
            if os.path.getmtime(_draft_in_ws) >= _job_created - 60:
                skip_files.add("scraper_draft.py")
                logger.info(
                    "setup_workspace: preserving scraper_draft.py written by THIS job "
                    "(mtime >= job created_at) — watchdog re-drive, not stale residue"
                )
        except OSError:
            pass

    # [wave-40 T11] The stale-artifact wipe honours the same slug-scoped guard
    # as finalize's disposal (prod 765/807): a same-slug sibling or an
    # abandoned walk still needs this directory. Blocked → tombstone the whole
    # workspace (rename into workspace/_trash/, nothing lost) and recreate a
    # fresh empty one — this run's own makedirs below and the FM re-hydration
    # repopulate it, and the zombie's os.makedirs recreates a harmless empty
    # dir too. Never a silent skip.
    from agents import invocation_registry

    blocked = invocation_registry.delete_blocked_reason(
        slug, state.get("job_id")
    )
    if blocked:
        _where = invocation_registry.tombstone_into_trash(
            workspace_dir, slug, state.get("job_id")
        )
        logger.warning(
            "setup_workspace: workspace/%s NOT wiped — %s (%s)",
            slug, blocked, _where or "left in place",
        )
        os.makedirs(workspace_dir, exist_ok=True)
    else:
        removed = _clean_stale_artifacts(workspace_dir, skip_files)
        if removed:
            logger.info("setup_workspace: cleaned %d stale artifacts from %s", removed, slug)

    # [wave-55 C1] A workspace/src/ shadow predating this job is residue from a
    # previous run on a persistent volume — remove it before this run's draft
    # can import it.
    _sweep_foreign_src(root, _job_created)

    # [jobs-79/80] If the draft is gone anyway (_finalize_job rmtree's
    # workspace/{slug}/ at the end of a run; workspace/ is a PERSISTENT Railway
    # volume, so a redeploy does NOT reset it), restore THIS job's own archive:
    # code_writer snapshots every draft it completes to
    # scrapers/{slug}/jobs/scraper-draft-{job_id}.py. The key is per-job, so a
    # fresh user re-run (new job id) can never inherit a stale draft from it.
    _restore_job_draft_from_fm(state, slug, workspace_dir)

    # [wave-81 lane 3] A triage-stamped patch run keeps skip_code_generation
    # False (the writer MUST run) but still needs the production scraper back
    # in the workspace — the restored draft is the EDIT BASE the tester-first
    # cycle tests and the writer then patches.
    _lane3_patch = state.get("triage_lane") == "3_patch"
    # [wave-94] The reuse-lane belt: the stamp was confirmed by check_tracker
    # BEFORE this node ran, so the restore behavior below must not let the
    # stale listing wear a navigator-verified uniform (the nav restore is
    # skipped), and a salvage-refused restore kills the lane (B5).
    _reuse = (state.get("reuse_listing") or {}).get("stage") == "baseline"
    if state.get("skip_code_generation") or _lane3_patch:
        draft_in_ws = os.path.join(workspace_dir, "scraper_draft.py")
        if not os.path.isfile(draft_in_ws):
            import src.artifacts as artifacts
            try:
                _key = artifacts.scrapers_key(slug, "scraper.py")
                if artifacts.exists(_key):
                    with open(draft_in_ws, "wb") as _f:
                        _f.write(artifacts.read(_key))
                    logger.info(
                        "setup_workspace: restored scraper_draft.py from FM scraper.py (%s)",
                        "triage lane 3_patch edit base" if _lane3_patch
                        else "skip_code_generation",
                    )
            except Exception as exc:
                logger.warning("setup_workspace: failed to restore scraper_draft.py: %s", exc)

    # Re-hydrate analysis artifacts from FM (scrapers/{slug}/analysis/) for the
    # selective re-run case (workspace was rmtree'd by _finalize_job last run).
    # S5: when the only FM copy is a LOSSY salvage, the restore refuses — clear
    # the governing skip flag so the producing phase re-runs instead of the job
    # consuming a 1-of-N artifact under a "skip" it no longer earned.
    update: dict[str, Any] = {}

    def _restore(filename: str, flag: str) -> None:
        nonlocal _salvage_refused
        _status: dict[str, str] = {}
        _restore_from_archive(slug, workspace_dir, filename, _status)
        if _status.get(filename) == "salvage-refused":
            update[flag] = False
            _salvage_refused = True

    _salvage_refused = False

    if state.get("skip_site_analysis"):
        _restore("site_analysis.json", "skip_site_analysis")
    if state.get("skip_product_analysis"):
        _restore("product_analysis.json", "skip_product_analysis")
        # [wave-94 B1 belt / R11 fix 3] The stale listing must not wear a
        # navigator-verified uniform: product_analysis.json still restores
        # (the field map is listing-independent), but the archived
        # navigation_analysis.json describes the PRIOR listing's walk and
        # would re-arm the promotion entry the reuse chains suppress.
        if not _reuse:
            _restore("navigation_analysis.json", "skip_product_analysis")
        else:
            logger.info(
                "setup_workspace: [LISTING-REUSE] navigation_analysis.json "
                "NOT restored (reuse lane)"
            )
    if state.get("skip_code_generation"):
        _restore("scraper_analysis.json", "skip_code_generation")
        _restore("test_report.json", "skip_code_generation")

    # [wave-94 R19 #5 / B5] A lossy FM salvage must not be consumed under a
    # skip it no longer earned (S5 flips the flag) — on the reuse lane the
    # confirm site already ran, so the refusing restore would leave a hybrid
    # run wearing an active reuse stamp. Clear it: the lane is dead, the run
    # degrades to today's honest partial rebuild.
    if _reuse and _salvage_refused:
        update["reuse_listing"] = None
        logger.info(
            "setup_workspace: [LISTING-REUSE] restore refused → stamp cleared"
        )

    input_urls = _filter_seed_urls(state.get("input_urls") or [], state.get("url", ""))
    input_urls = _seed_urls_for_workspace(state, input_urls)
    if input_urls:
        input_path = os.path.join(workspace_dir, "input_urls.json")
        try:
            with open(input_path, "w", encoding="utf-8") as fh:
                json.dump({"urls": input_urls}, fh, indent=2, ensure_ascii=False)
            logger.info("setup_workspace: wrote %d URLs from Site model to %s", len(input_urls), input_path)
        except Exception as exc:
            logger.warning("setup_workspace: failed to write input_urls.json: %s", exc)

    # Fail-fast: a url_list job with NO urls anywhere would silently under-extract.
    if (state.get("input_mode") == "url_list") and not input_urls:
        raise RuntimeError(
            f"url_list job for '{slug}' has no input URLs — Site.input_urls is empty "
            f"and no scrapers/{slug}/input_urls.json exists. Provide a URL list or use "
            f"a different input_mode (navigation/search_term)."
        )

    logger.info("setup_workspace: ensured directories for %s", slug)

    return update
