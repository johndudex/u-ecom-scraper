"""[wave-67 L1] Execution-lease loss broadcast.

Prod 1371: a run whose ``JobExecutionLock`` renewal stopped succeeding kept
running as a 2700s zombie — it overwrote a VERIFIED draft mid-test and its
graph's PASS was discarded. The heartbeat knew (warning logged); nothing
else did.

This module is the channel between the heartbeat thread (tasks.py) and the
tool-error wrappers (webapp/agents/tools/guards.py): the heartbeat arms a
process-global event on a DEFINITIVE loss (foreign owner / lost reclaim
race), and every wrapped tool hard-exits the run at its next boundary by
raising ``ExecutionLeaseLostError`` — which ``_invoke_agent_with_timeout``
re-raises so the graph unwinds to the task's honest-failure finalize.

Process-global (not per-job-keyed, not a ContextVar) is deliberate: a celery
prefork child runs ONE task at a time, mirroring ``RedisLogHandler.set_job_id``.
The only exposure is a leaked daemon thread from a previous task in the same
child observing the new task's event — an abandoned walk dying is its best
outcome. Stdlib only: both importers sit on opposite sides of a package
boundary, and neither may import the other.
"""
from __future__ import annotations

import threading


class ExecutionLeaseLostError(RuntimeError):
    """Raised at the next tool boundary by a superseded execution."""


_mu = threading.Lock()
_current: threading.Event | None = None


def arm_execution_lease() -> threading.Event:
    """Arm a fresh lease-lost event for this process's current task."""
    global _current
    with _mu:
        ev = threading.Event()
        _current = ev
        return ev


def disarm_execution_lease(ev: threading.Event | None = None) -> None:
    """Disarm on task exit. Token-scoped: a stale/foreign event never
    unarms someone else's live invocation (the ghost class this wave kills)."""
    global _current
    with _mu:
        if ev is None or _current is ev:
            _current = None


def current_lease_event() -> threading.Event | None:
    with _mu:
        return _current


def execution_lease_lost() -> bool:
    with _mu:
        return _current is not None and _current.is_set()
