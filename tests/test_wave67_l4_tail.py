"""[wave-67 L4] Async skill_learner + terminal-tail idempotency.

Prod proof: 1309 (cotswoldco) — cleanup ran ×2 (12:39:16 + 12:40:22) and
skill-learner ×3 (12:40:05, 12:41:10, third cut off by completion); the
learner tail alone cost 7.6min of the job's last mile. Plan line: "Learner →
post-terminal celery task; cleanup idempotent. Learner crash cannot fail the
job."

Design: the learner node keeps its guards + writer-memory capture and
DISPATCHES ``scraper.tasks.run_skill_learning`` (agent invoke + FM
preservation + proposal auto-apply move into the task — the learning report
only exists after the agent runs, so preservation must move with it). The
dispatch is crash-isolated: a broker hiccup logs, it can never fail the job.
Cleanup latches ``cleanup_done`` on success and no-ops on re-entry.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_l4_tail.py -q'
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph = importlib.import_module("agents.graph")  # noqa: E402
tasks_mod = importlib.import_module("scraper.tasks")  # noqa: E402
skill_nodes = importlib.import_module("agents.nodes.skill_learner")  # noqa: E402
state_mod = importlib.import_module("agents.state")  # noqa: E402

SLUG = "l4-tail-example-com"


def _base_state(**over):
    st = {
        "job_id": 0,
        "site_slug": SLUG,
        "url": f"https://{SLUG.replace('-example-com', '.com')}",
        "platform": "shopify",
        "execution_status": "SUCCESS",
        "product_count": 42,
        "messages": [],
    }
    st.update(over)
    return st


@pytest.fixture()
def quiet_graph(monkeypatch):
    """Silence the cleanup/learner node's side channels."""
    monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: None)
    monkeypatch.setattr(graph, "set_tool_context", lambda *a, **k: None)
    monkeypatch.setattr(graph, "clear_tool_context", lambda: None)
    monkeypatch.setattr(graph, "_log_agent_context", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_persist_agent_logs", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_start_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_stop_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_archive_existing_scraper", lambda slug: "")
    monkeypatch.setattr(graph, "_archive_failure_evidence", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_record_writer_memory", lambda *a, **k: None)
    monkeypatch.setattr(
        graph, "_stamp_cleanup_report_extracted", lambda *a, **k: None
    )
    monkeypatch.setattr(
        graph, "build_cleanup_message", lambda state: []
    )
    monkeypatch.setattr(
        graph, "_invoke_agent_with_timeout",
        lambda agent, messages, cfg, name, job_id: {"messages": ["ok"]},
    )


class TestCleanupIdempotency:
    def test_cleanup_reentry_is_a_noop(self, quiet_graph, monkeypatch):
        """A second cleanup entry (1309 ran it twice) must not re-run the LLM
        agent or the promotion — the first pass finalized the job."""
        calls = []

        def _boom(*a, **k):
            calls.append(1)
            raise AssertionError("cleanup agent must not run on re-entry")

        monkeypatch.setattr(graph, "create_cleanup_agent", _boom)
        monkeypatch.setattr(
            graph, "_promote_scraper",
            lambda *a, **k: calls.append(2) or "/tmp/x",
        )
        out = graph._invoke_cleanup(_base_state(cleanup_done=True), {})
        assert out == {} or out.get("messages") == []
        assert calls == [], "re-entry is a pure no-op"

    def test_cleanup_success_stamps_the_latch(self, quiet_graph, monkeypatch):
        monkeypatch.setattr(
            graph, "create_cleanup_agent", lambda site_slug: SimpleNamespace()
        )
        monkeypatch.setattr(
            graph, "_promote_scraper", lambda *a, **k: "/tmp/scraper.py"
        )
        out = graph._invoke_cleanup(_base_state(), {})
        assert out.get("cleanup_done") is True, (
            "the latch rides the node's state update (checkpoint-persisted)"
        )

    def test_state_field_declared(self):
        assert "cleanup_done" in state_mod.ScrapeState.__annotations__


class TestLearnerDispatch:
    def test_node_dispatches_post_terminal_task(self, monkeypatch):
        """The LLM work moves OUT of the graph: the node dispatches the
        post-terminal celery task and returns immediately."""
        dispatched = []

        class _Stub:
            def delay(self, *a, **k):
                dispatched.append((a, k))

        import scraper.tasks as st

        monkeypatch.setattr(st, "run_skill_learning", _Stub())
        out = graph._invoke_skill_learner(_base_state(), {})
        assert out == {"messages": []}
        assert len(dispatched) == 1
        args = dispatched[0][0]
        assert args[0] == 0  # job_id
        payload = args[1]
        assert payload["site_slug"] == SLUG
        json.dumps(payload), "the payload must be JSON-safe"

    def test_node_never_constructs_the_agent(self, monkeypatch):
        def _boom(*a, **k):
            raise AssertionError("the learner agent must not run in-graph")

        import scraper.tasks as st

        monkeypatch.setattr(graph, "create_skill_learner", _boom)

        class _Stub:
            def delay(self, *a, **k):
                return None

        monkeypatch.setattr(st, "run_skill_learning", _Stub())
        out = graph._invoke_skill_learner(_base_state(), {})
        assert out == {"messages": []}

    def test_dispatch_failure_is_isolated(self, monkeypatch):
        """A broker hiccup at dispatch time must never fail the job — log and
        continue (the learner is advisory)."""
        import scraper.tasks as st

        class _Dead:
            def delay(self, *a, **k):
                raise RuntimeError("broker down")

        monkeypatch.setattr(st, "run_skill_learning", _Dead())
        out = graph._invoke_skill_learner(_base_state(), {})
        assert out == {"messages": []}

    def test_no_dispatch_on_non_success(self, monkeypatch):
        import scraper.tasks as st

        dispatched = []

        class _Stub:
            def delay(self, *a, **k):
                dispatched.append(1)

        monkeypatch.setattr(st, "run_skill_learning", _Stub())
        graph._invoke_skill_learner(_base_state(execution_status="FAILED"), {})
        assert dispatched == [], "learning from a failed scrape injects garbage"

    def test_no_dispatch_when_code_generation_skipped(self, monkeypatch):
        import scraper.tasks as st

        dispatched = []

        class _Stub:
            def delay(self, *a, **k):
                dispatched.append(1)

        monkeypatch.setattr(st, "run_skill_learning", _Stub())
        graph._invoke_skill_learner(
            _base_state(skip_code_generation=True), {}
        )
        assert dispatched == []


class TestPostTerminalTask:
    def test_task_runs_agent_preserves_reports_applies_proposals(
        self, tmp_path, monkeypatch
    ):
        """The celery task owns what the node used to do inline: the agent
        invoke, the guarded FM preservation, and the proposal auto-apply —
        post-terminal, where a crash cannot fail the job."""
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True)
        (ws / "learning_report.json").write_text('{"proposals": []}')

        from django.conf import settings

        monkeypatch.setattr(
            settings, "PROJECT_ROOT", str(tmp_path), raising=False
        )
        invoked = []

        class _FakeAgent:
            def invoke(self, messages):
                invoked.append(messages)
                return {"messages": ["learned"]}

        monkeypatch.setattr(
            graph, "create_skill_learner", lambda site_slug: _FakeAgent()
        )
        monkeypatch.setattr(
            graph, "build_skill_learner_message", lambda state: ["msg"]
        )
        monkeypatch.setattr(
            graph, "_invoke_agent_with_timeout",
            # pass through to the agent — the fake agent is the observer that
            # proves the invoke (via the timeout wrapper) runs inside the task
            lambda agent, messages, cfg, name, job_id: agent.invoke(messages),
        )
        applied = []
        monkeypatch.setattr(
            skill_nodes, "apply_learning_proposals",
            # real shape: {"applied": [...], "skipped": [...]}
            lambda state: (
                applied.append(1)
                or {"applied": ["p1"], "skipped": []}
            ),
        )
        # artifacts.write is the File Master HTTP client — land the bytes at
        # tmp_path/<key> so the preservation is observable on disk.
        import src.artifacts as artifacts_mod

        def _fake_write(key: str, data: bytes) -> int:
            dest = tmp_path / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            return len(data)

        monkeypatch.setattr(artifacts_mod, "write", _fake_write)

        tasks_mod.run_skill_learning(
            0,
            {"job_id": 0, "site_slug": SLUG, "url": "https://x.com", "platform": "shopify"},
        )
        assert invoked == [["msg"]], "the agent runs inside the task"
        dest = tmp_path / "scrapers" / SLUG / "analysis" / "learning_report.json"
        assert dest.is_file(), "the FM preservation runs inside the task"
        assert applied == [1], "high-confidence proposals auto-apply"

    def test_task_never_raises(self, tmp_path, monkeypatch):
        from django.conf import settings

        monkeypatch.setattr(
            settings, "PROJECT_ROOT", str(tmp_path), raising=False
        )
        monkeypatch.setattr(
            graph, "create_skill_learner",
            lambda site_slug: (_ for _ in ()).throw(RuntimeError("llm dead")),
        )
        # must not raise — post-terminal, nothing downstream to protect
        tasks_mod.run_skill_learning(0, {"job_id": 0, "site_slug": SLUG})


class TestL4SourcePins:
    def test_cleanup_guard_precedes_the_agent(self):
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            src = fh.read()
        fn = src[src.index("def _invoke_cleanup(") : src.index("def _invoke_skill_learner(")]
        i_guard = fn.index('state.get("cleanup_done")')
        i_agent = fn.index("create_cleanup_agent")
        assert i_guard < i_agent, "the idempotency guard fires before any work"

    def test_task_is_a_shared_task(self):
        assert hasattr(tasks_mod, "run_skill_learning")
        from celery import shared_task  # noqa: F401  (style anchor)

        assert getattr(
            tasks_mod.run_skill_learning, "name", ""
        ).endswith("run_skill_learning")
