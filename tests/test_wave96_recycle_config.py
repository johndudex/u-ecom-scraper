"""[wave-96 A1+A1b] Boot-time recycle-config visibility + 850MB geometry.

Spec: docs/plans/wave96-stability-package-plan.md REV 2 §3.1 / §3.2 / §4
(A1+A1b test list).

RED-first discipline: the geometry test failed on the old 1228800 default;
the hook/cgroup tests failed on the missing ``_log_recycle_config`` /
``_read_cgroup_memory_limit`` attributes. GREEN-pin tests passed before AND
after — they pin the settings→celery mapping and the ``app.conf.imports``
tuple (a wrong write there silently deregisters the events/retention
modules; this suite only ever READS it).

The hook must never fail worker boot (C5) and must warn when
concurrency × max_memory_per_child exceeds the container cgroup memory
limit (R2-C4) — the geometry under which the memory knob structurally
cannot fire before the kernel OOM-killer.
"""

from __future__ import annotations

import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import config.celery as celery_mod  # noqa: E402
from django.conf import settings  # noqa: E402

EXPECTED_IMPORTS_TUPLE = (
    "scraper.events.dispatcher",
    "scraper.events.reconciler",
    "scraper.retention",
)


def _recycle_config_records(caplog):
    return [r for r in caplog.records if "recycle config:" in r.getMessage()]


def _geometry_warning_records(caplog):
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "recycle geometry:" in r.getMessage()
    ]


def test_memory_geometry_default_is_850mb():
    """[A1b] 850 MB per child (870400 KB): 2 × 850 MB + parent < 2 GB prod."""
    assert settings.CELERY_WORKER_MAX_MEMORY_PER_CHILD == 870400


def test_worker_ready_logs_effective_recycle_config(caplog):
    """[A1] The hook logs the ONE recycle-config line with effective values."""
    with caplog.at_level(logging.INFO, logger="config.celery"):
        celery_mod._log_recycle_config()
    recs = _recycle_config_records(caplog)
    assert recs, "expected the 'recycle config:' line at worker_ready"
    line = recs[0].getMessage()
    assert "max_tasks_per_child=10" in line
    assert "max_memory_per_child=870400KB" in line
    assert "acks_late=False" in line


def test_worker_ready_hook_never_raises(caplog, monkeypatch):
    """[A1 C5] Internals raising → hook swallows; no exception escapes."""
    monkeypatch.setattr(
        celery_mod,
        "_read_cgroup_memory_limit",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with caplog.at_level(logging.INFO, logger="config.celery"):
        celery_mod._log_recycle_config()  # must not raise


def test_recycle_geometry_warns_when_children_exceed_cgroup_limit(caplog, monkeypatch):
    """[R2-C4] concurrency × max_memory_per_child > cgroup limit → WARNING.

    2 children × 870400 KB ≈ 1.66 GiB against a 1 GiB fake limit.
    """
    monkeypatch.setattr(celery_mod, "_read_cgroup_memory_limit", lambda: 1024**3)
    monkeypatch.setenv("CELERY_CONCURRENCY", "2")
    with caplog.at_level(logging.INFO, logger="config.celery"):
        celery_mod._log_recycle_config()
    warns = _geometry_warning_records(caplog)
    assert warns, "expected geometry WARNING when 2x850MB exceeds a 1GiB limit"


def test_recycle_geometry_skips_when_cgroup_limit_unknown(caplog, monkeypatch):
    """[R2-C4] Missing/unlimited cgroup value → no WARNING, no crash."""
    monkeypatch.setattr(celery_mod, "_read_cgroup_memory_limit", lambda: None)
    monkeypatch.setenv("CELERY_CONCURRENCY", "2")
    with caplog.at_level(logging.INFO, logger="config.celery"):
        celery_mod._log_recycle_config()  # must not raise, must not warn
    assert not _geometry_warning_records(caplog)


def test_celery_app_conf_binds_settings():
    """[GREEN-pin] config_from_object(namespace="CELERY") binds both knobs."""
    conf = celery_mod.app.conf
    assert (
        conf.worker_max_tasks_per_child == settings.CELERY_WORKER_MAX_TASKS_PER_CHILD
    ), "CELERY_WORKER_MAX_TASKS_PER_CHILD did not map to app.conf"
    assert (
        conf.worker_max_memory_per_child == settings.CELERY_WORKER_MAX_MEMORY_PER_CHILD
    ), "CELERY_WORKER_MAX_MEMORY_PER_CHILD did not map to app.conf"


def test_imports_tuple_untouched():
    """[GREEN-pin] app.conf.imports must stay byte-exact (read-only here)."""
    assert celery_mod.app.conf.imports == EXPECTED_IMPORTS_TUPLE
