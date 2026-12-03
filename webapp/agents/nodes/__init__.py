"""Deterministic (non-LLM) nodes for the LangGraph scraping workflow.

All node functions accept a ``ScrapeState`` TypedDict and return either a
partial state dict or a ``Command`` that carries routing information.
"""

import sys as _sys
import types as _types

from .check_tracker import check_tracker as _check_tracker_fn
from .field_confirmation import field_confirmation
from .human_approval import human_approval
from .normalize_fields import normalize_fields
from .parse_command import parse_command
from .pre_execution_approval import pre_execution_approval
from .route_after_cleanup import route_after_cleanup
from .route_after_testing import route_after_testing
from .run_execution import run_execution
from .setup_workspace import setup_workspace
from .update_tracker_analysis import update_tracker_analysis
from .validate_analysis import validate_analysis
from .validate_coverage import validate_coverage


# [wave-76 G1] ``check_tracker`` must be reachable BOTH ways:
# - ``from agents.nodes import check_tracker`` (graph.py's node registration
#   and every house caller) needs a CALLABLE;
# - ``import agents.nodes.check_tracker as ct`` (tests monkeypatching module
#   globals, e.g. ``ct.interrupt``) needs the MODULE — ``import a.b.c as x``
#   resolves through ``getattr`` on the package, so a plain re-export
#   ``from .check_tracker import check_tracker`` shadows the submodule
#   attribute with the function and the import-as spelling binds the
#   function (the wave-74 run_execution lesson, worked around test-side with
#   importlib there; here the implementation absorbs it). Swap the real
#   submodule's class so the module object itself is callable as the node —
#   one attribute, both consumers. The other re-exports above deliberately
#   keep today's function shadowing (tests pin it).
class _CallableNodeModule(_types.ModuleType):
    def __call__(self, state):
        return _check_tracker_fn(state)


try:
    _ct_mod = _sys.modules[__name__ + ".check_tracker"]
    _ct_mod.__class__ = _CallableNodeModule
    check_tracker = _ct_mod
except Exception:  # layout-constrained interpreter → today's binding
    check_tracker = _check_tracker_fn

__all__ = [
    "parse_command",
    "check_tracker",
    "setup_workspace",
    "update_tracker_analysis",
    "validate_analysis",
    "normalize_fields",
    "validate_coverage",
    "field_confirmation",
    "pre_execution_approval",
    "run_execution",
    "route_after_testing",
    "route_after_cleanup",
    "human_approval",
]
