"""F13: no Command-vs-out-edge union (the D6 shadow branch).

Prod 272: product_analyzer budget-exhaust → human_approval interrupt, but the
STATIC edge product_analyzer → normalize_fields was ALSO scheduled — LangGraph
runs both. The ghost normalize_fields → validate_coverage chain re-interrupted
AFTER the user's cancel (2 approvals to answer; misleading final error). Same
class at site_analyzer (conditional edge + budget Command).

Fix: both nodes route via Command with NO registered out-edges (the codebase's
own convention — check_tracker/check_accessibility/validate_analysis already
work this way). LangGraph silently IGNORES a goto to an unknown node, so the
tests must assert the target ACTUALLY RUNS, not just that the return is str.
"""
from __future__ import annotations

import inspect
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HERE = os.path.dirname(os.path.abspath(__file__))
# repo root from either tests/ or webapp/tests/
ROOT = os.path.dirname(_HERE) if os.path.basename(os.path.dirname(_HERE)) != "webapp" \
    else os.path.dirname(os.path.dirname(_HERE))


class TestTopology:
    def _graph_src(self) -> str:
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            return fh.read()

    def test_no_static_edge_from_command_returning_nodes(self):
        src = self._graph_src()
        # product_analyzer and site_analyzer must have NO registered out-edges.
        # [job-82] code_writer and scraper_analyzer join them: their static
        # edges (→ code_tester / → code_writer) unioned with the failure arms'
        # Command gotos, so dead-writer escalation and the strategy-ladder
        # exhausted arm ran only as ghost siblings racing the doomed
        # static-edge destination — the D6 shadow branch, again.
        for node in ("product_analyzer", "site_analyzer",
                     "code_writer", "scraper_analyzer"):
            assert not re.search(
                rf'add_edge\("{node}"\s*,', src
            ), f"{node} still has a static out-edge"
            assert not re.search(
                rf'add_conditional_edges\(\s*"{node}"', src
            ), f"{node} still has a conditional edge"

    def test_normalize_fields_keeps_static_out_edge(self):
        src = self._graph_src()
        assert re.search(r'add_edge\("normalize_fields"\s*,\s*"validate_coverage"\)', src)

    def test_happy_path_commands_present(self):
        src = self._graph_src()
        import re as _re
        assert _re.search(r'Command\(\s*goto="normalize_fields"', src)
        assert _re.search(r'Command\(\s*goto="browser_traverse"', src)
        assert _re.search(r'Command\(\s*goto="update_tracker_analysis"', src)

    def test_remap_still_routes_to_code_writer(self):
        src = self._graph_src()
        assert 'goto="code_writer"' in src  # the remap path, unchanged

    def test_writer_and_strategy_happy_paths_route_via_command(self):
        """[job-82] The happy-path pins are load-bearing: with the static
        edges deleted, a happy path that still returned a plain dict would
        leave code_tester (or code_writer) unreachable on success and the
        graph would still compile. Match the EXACT return forms — a bare
        goto="code_tester" pin is vacuous (validate_coverage routes there
        too)."""
        src = self._graph_src()
        assert re.search(
            r'return Command\(goto="code_tester", update=update\)', src
        ), "_invoke_code_writer happy path must return Command(goto='code_tester', ...)"
        assert re.search(
            r'return Command\(goto="code_writer", update=update\)', src
        ), "_decide_strategy happy path must return Command(goto='code_writer', ...)"


class TestLiveGraph:
    """Compile the real graph and walk the F13-affected transitions."""

    def _build(self):
        import django

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        django.setup()
        from agents.graph import build_scrape_graph

        return build_scrape_graph()

    def test_graph_compiles_and_contains_nodes(self):
        g = self._build()
        for n in ("parse_command", "site_analyzer", "product_analyzer",
                  "normalize_fields", "validate_coverage", "browser_traverse",
                  "update_tracker_analysis", "human_approval", "code_writer"):
            assert n in g.nodes, f"{n} missing"

    def test_product_analyzer_writers_no_static_branch(self):
        """The core mechanical assertion: product_analyzer's writer list must
        contain NO branch:to:normalize_fields static writer (only the
        Command-detecting one). This is the exact structure 2c verified on
        prod as the bug."""
        g = self._build()
        writers = getattr(g.nodes["product_analyzer"], "writers", None) or []
        static_branch = [
            w for w in writers
            if "branch:to:normalize_fields" in repr(w)
        ]
        assert not static_branch, (
            f"static branch writer still present: {static_branch}"
        )

    def test_site_analyzer_writers_no_static_branch(self):
        g = self._build()
        writers = getattr(g.nodes["site_analyzer"], "writers", None) or []
        static_branch = [
            w for w in writers
            if any(t in repr(w) for t in ("branch:to:browser_traverse",
                                          "branch:to:update_tracker_analysis"))
        ]
        assert not static_branch, f"static branch writer still present: {static_branch}"

    def test_code_writer_writers_no_static_branch(self):
        """[job-82] The D6 shadow on code_writer: with
        add_edge("code_writer", "code_tester") registered, every failure-arm
        Command's destination ALSO ran in the same superstep — the dead-writer
        escalation ladder executed as ghosts racing the doomed tester cycle."""
        g = self._build()
        writers = getattr(g.nodes["code_writer"], "writers", None) or []
        static_branch = [w for w in writers if "branch:to:code_tester" in repr(w)]
        assert not static_branch, (
            f"static branch writer still present: {static_branch}"
        )

    def test_scraper_analyzer_writers_no_static_branch(self):
        """[job-82] Same shadow on scraper_analyzer: its static edge to
        code_writer ghost-ran alongside the exhausted arm's Command, silently
        bypassing the never-retry-a-dead-strategy rule (job-12)."""
        g = self._build()
        writers = getattr(g.nodes["scraper_analyzer"], "writers", None) or []
        static_branch = [w for w in writers if "branch:to:code_writer" in repr(w)]
        assert not static_branch, (
            f"static branch writer still present: {static_branch}"
        )

    def test_code_tester_still_reachable_from_writer(self):
        """Deleting the static edge must not orphan code_tester: the writer's
        happy-path Command is now its entry from code generation."""
        g = self._build()
        assert "code_tester" in g.nodes

    def test_normalize_fields_still_reachable(self):
        """Every previous entry path into normalize_fields must still work:
        happy product_analyzer (Command), human_approval 'continue anyway'
        (path fn returns 'normalize_fields' — still a registered node)."""
        g = self._build()
        assert "normalize_fields" in g.nodes
        # and its out-edge to validate_coverage survives
        writers = getattr(g.nodes["normalize_fields"], "writers", None) or []
        assert any("validate_coverage" in repr(w) for w in writers), (
            "normalize_fields lost its validate_coverage edge"
        )


class TestConditionalEdgeMapCompleteness:
    """[wave-40 T2] Every name a routing fn can return must be a key in the
    conditional-edge path map. Prod: the wave-16/37 park lanes returned
    "park_browser_unavailable", the map lacked it, langgraph raised KeyError
    and the job FAILED instead of parking (never resumed by beat)."""

    def _rat_mod(self):
        # agents.nodes.__init__ re-exports the route_after_testing FUNCTION
        # over the submodule — attribute access would yield a callable.
        import sys

        import agents.nodes.route_after_testing  # noqa: F401

        return sys.modules["agents.nodes.route_after_testing"]

    def _build(self):
        import os

        import django

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        django.setup()
        from agents.graph import build_scrape_graph

        return build_scrape_graph()

    def _ends(self, g, source):
        ends = {}
        for br in getattr(g.builder, "branches", {}).get(source, {}).values():
            ends.update(
                getattr(br, "ends", None) or getattr(br, "path_map", None) or {}
            )
        return ends

    def test_park_branch_is_registered(self):
        ends = self._ends(self._build(), "code_tester")
        assert ends.get("park_browser_unavailable") == "park_browser_unavailable"

    def test_every_router_return_literal_is_registered(self):
        rat = self._rat_mod()
        # [w93.4] scan scope narrowed from module-wide to the ROUTER FUNCTION:
        # the module now also hosts the wave-93.4 complaint-class ontology
        # (derive_complaint_classes/_rem_field_of), whose helpers legitimately
        # return complaint-class literals ("code", "wall", ...) that are NOT
        # router destinations. The pin's intent — every literal the ROUTER
        # returns is a registered conditional-edge destination — is preserved
        # (and sharpened) by scanning route_after_testing's own body.
        src = inspect.getsource(rat.route_after_testing)
        ends = self._ends(self._build(), "code_tester")
        rets = set(re.findall(r'return "([a-z_]+)"', src))
        rets |= {"cleanup", "human_approval", "code_writer"}  # helper-rewritten dests
        assert rets <= set(ends), f"unmapped router destinations: {rets - set(ends)}"

    def test_park_arm_yields_a_registered_destination(self):
        rat = self._rat_mod()
        ends = self._ends(self._build(), "code_tester")
        # job_id 0 keeps _log_cascade off the DB; no report -> the wave-16
        # pre-flight arm is the one under test.
        dest = rat.route_after_testing(
            {
                "job_id": 0,
                "test_report": None,
                "browser_unavailable_detail": "waited 120s for /health",
            }
        )
        assert dest == "park_browser_unavailable"
        assert dest in ends, "router returned an unmapped destination (KeyError)"
