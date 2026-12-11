from __future__ import annotations

import logging
import os

from celery import Celery
from celery.signals import worker_ready

logger = logging.getLogger(__name__)

# Container memory-limit probe paths ([R2-C4] geometry check): cgroup v2
# first, v1 fallback. v1's encoding of the "max" string is the ~9.2e18-byte
# sentinel — treated as unlimited (check skipped), never guessed against.
_CGROUP_MEMORY_LIMIT_PATHS = (
    ("/sys/fs/cgroup/memory.max", None),
    ("/sys/fs/cgroup/memory/memory.limit_in_bytes", 9223372036854771712),
)


def _read_cgroup_memory_limit():
    """Container memory limit in bytes, or None when unknown/unlimited.

    Missing file, the literal "max", or the v1 unlimited sentinel → None:
    the caller skips the geometry check rather than guess.
    """
    for path, unlimited_sentinel in _CGROUP_MEMORY_LIMIT_PATHS:
        try:
            with open(path) as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        if not raw or raw == "max":
            return None
        try:
            limit = int(raw)
        except ValueError:
            return None
        if unlimited_sentinel is not None and limit >= unlimited_sentinel:
            return None
        return limit
    return None


def _env_int(name):
    """Best-effort int env read (None when unset/unparseable)."""
    try:
        return int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return None


app = Celery("scraper")

app.config_from_object("django.conf.settings", namespace="CELERY")
app.autodiscover_tasks()
# Events dispatcher lives outside tasks.py (scraper/events/) — autodiscover
# only finds <app>.tasks. Explicit import so every worker (scrape + events
# queue) registers deliver_callback/dispatch_pending_callbacks; the third
# entry is the wave-55 tombstone sweep (scraper/retention.py), likewise
# outside tasks.py. Everything a worker must register at boot goes IN THIS
# TUPLE: it is the only ``imports`` source — a ``CELERY_IMPORTS`` setting
# does not append here, it replaces the tuple via config_from_object above
# and silently deregisters the other modules.
app.conf.imports = (
    "scraper.events.dispatcher",
    "scraper.events.reconciler",
    "scraper.retention",
)


@worker_ready.connect
def _seed_skills_store(**_kwargs):
    """Idempotently seed the File Master's skills/ namespace from the image.

    worker_ready (NOT AppConfig.ready): beat/flower lack FILE_MASTER_URL —
    an app-level hook would crash their boots; pytest also runs it. The
    seed never clobbers learned content (version-stamped; see
    src/skills_store.seed_from_image). ~15 HEADs + few PUTs once per boot.
    """
    import os

    if not os.environ.get("FILE_MASTER_URL"):
        logger.info("skills seed: FILE_MASTER_URL unset — skipping (beat/flower/test ctx)")
        return
    try:
        from src.skills_store import seed_from_image

        stats = seed_from_image(git_sha=os.environ.get("RAILWAY_GIT_COMMIT_SHA", ""))
        logger.info(
            "skills seed ready: %d seeded, %d refreshed, %d kept-learned",
            len(stats["seeded"]), len(stats["refreshed"]), len(stats["kept_learned"]),
        )
    except Exception as exc:  # never block worker boot on the seed
        logger.warning("skills seed failed (worker continues): %s", exc)


@worker_ready.connect
def _log_async_phase_allowlist(**_kwargs):
    """[wave-15 PR-2b] Log the effective async invoke allowlist at boot.

    Deliberately does NOT import agents.graph (pulls LangGraph + every node
    module into beat/flower boot just for one env read) — the resolution
    logic is 5 lines and mirrored from graph._async_phase_allowlist.
    """
    import os

    from django.conf import settings

    allowlist = sorted(
        p.strip()
        for p in (os.environ.get("AGENT_ASYNC_PHASES") or "").split(",")
        if p.strip()
    )
    override = bool(getattr(settings, "LLM_ASYNC_EXECUTION", False))
    logger.info(
        "async invoke: phases=%s all_phases_override=%s (empty allowlist = "
        "every phase runs sync; canary = AGENT_ASYNC_PHASES=code_writer)",
        allowlist or "none",
        override,
    )


@worker_ready.connect
def _log_recycle_config(**_kwargs):
    """[wave-96 A1] Log the effective child-recycle config at worker boot.

    Prod victims showed tasks-since-spawn 14/18/53 against a configured max
    of 10 — the knob did not bind (a stale Railway env override — a 0 value
    disables recycling entirely — a CLI flag beating config, or a non-prefork
    pool silently ignoring both knobs). One grep-able line makes "what is
    the worker actually running" a deploy-day check instead of an RCA.

    [R2-C4] Also warns when concurrency × max_memory_per_child exceeds the
    container cgroup memory limit — the geometry in which the warm-recycle
    knob structurally cannot fire before the kernel OOM-killer. WARNING
    only, never fatal.

    Lazy reads only (worker process only — beat/flower never fire this).
    concurrency: app.conf is None when set only via CLI — logged honestly;
    the CELERY_CONCURRENCY env var is the argv-independent fallback.
    """
    try:
        conf = app.conf
        concurrency = conf.worker_concurrency or _env_int("CELERY_CONCURRENCY")
        logger.info(
            "recycle config: max_tasks_per_child=%s max_memory_per_child=%sKB "
            "acks_late=%s reject_on_worker_lost=%s prefetch=%s concurrency=%s "
            "pool=%s",
            conf.worker_max_tasks_per_child,
            conf.worker_max_memory_per_child,
            conf.task_acks_late,
            conf.task_reject_on_worker_lost,
            conf.worker_prefetch_multiplier,
            concurrency,
            conf.worker_pool,
        )
        limit = _read_cgroup_memory_limit()
        if limit is None or not concurrency:
            return
        max_mem_kb = conf.worker_max_memory_per_child or 0
        projected = int(concurrency) * int(max_mem_kb) * 1024
        if projected > int(limit):
            logger.warning(
                "recycle geometry: concurrency=%s x max_memory_per_child=%sKB "
                "= %d MB exceeds container cgroup limit %d bytes (%d MB) — the "
                "child-recycle knob cannot fire before the kernel OOM-killer; "
                "pair --concurrency down or raise the limit",
                concurrency,
                max_mem_kb,
                projected // (1024 * 1024),
                int(limit),
                int(limit) // (1024 * 1024),
            )
    except Exception as exc:  # never block worker boot on a log line
        logger.warning("recycle config log failed (worker continues): %s", exc)


@app.task(bind=True)
def debug_task(self):
    print(f"Request: {self.request!r}")
