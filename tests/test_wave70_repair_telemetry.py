"""[wave-70 D5] [REPAIR] telemetry — the wave-69 lesson: no bar is provable
without telemetry.

Per repair window exit one SessionLog row:
  [REPAIR] cycle=N policy=patch|legacy calls=N in=X out=Y
           diff_lines=+a/-d verdict_in=C
The 1645 RCA was only possible because wave-69's [MODEL] window summaries
landed in SessionLog; repair-window economics (calls vs diff size) deserve
the same first-class row. Window-level aggregation is NEW plumbing: [MODEL]
lines are per-window but emitted by the LLM layer — here we sum
usage_metadata off the invocation's own message transcript at the node.
Telemetry must NEVER break the node (all failures swallowed).
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import agents.graph as g  # noqa: E402


class _Msg:
    def __init__(self, type_="ai", usage=None):
        self.type = type_
        self.usage_metadata = usage


class TestUsageSums:
    def test_sums_usage_metadata_across_messages(self):
        msgs = [
            _Msg("human"),
            _Msg("ai", {"input_tokens": 100, "output_tokens": 10}),
            _Msg("tool"),
            _Msg("ai", {"input_tokens": 230, "output_tokens": 15}),
        ]
        assert g._repair_usage_sums(msgs) == (330, 25)

    def test_missing_or_none_usage_ignored(self):
        msgs = [
            _Msg("ai"),
            _Msg("ai", None),
            _Msg("ai", {"input_tokens": 5, "output_tokens": None}),
        ]
        assert g._repair_usage_sums(msgs) == (5, 0)

    def test_empty_transcript(self):
        assert g._repair_usage_sums([]) == (0, 0)


class TestRepairTelemetryEmission:
    def _tmp_root(self, monkeypatch, post_bytes):
        """Point _get_project_root at a temp workspace holding the post-window
        draft — the helper re-reads the draft from disk."""
        import tempfile

        tmp = tempfile.mkdtemp()
        ws = os.path.join(tmp, "workspace", "telemetry-probe")
        os.makedirs(ws)
        with open(os.path.join(ws, "scraper_draft.py"), "wb") as fh:
            fh.write(post_bytes)
        monkeypatch.setattr(g, "_get_project_root", lambda: tmp)
        return tmp

    def test_emits_row_on_fix_cycle(self, monkeypatch):
        rows = []
        monkeypatch.setattr(g, "_log_event_row", lambda *a, **k: rows.append(a))
        self._tmp_root(monkeypatch, b"def a():\n    return 2\n")
        pre = b"def a():\n    return 1\n"
        state = {
            "job_id": 99,
            "site_slug": "telemetry-probe",
            "test_retry_count": 1,
            "test_report": {"confidence": 0.82},
        }
        msgs = [_Msg("ai", {"input_tokens": 1000, "output_tokens": 50})]
        g._emit_repair_telemetry(state, "patch", pre, msgs)
        assert len(rows) == 1
        content = rows[0][2]
        assert content.startswith("[REPAIR]")
        for needle in (
            "cycle=1",
            "policy=patch",
            "calls=1",
            "in=1000",
            "out=50",
            "diff_lines=+1/-1",
            "verdict_in=0.82",
        ):
            assert needle in content, f"missing {needle!r} in {content!r}"

    def test_no_pre_bytes_counts_full_write(self, monkeypatch):
        rows = []
        monkeypatch.setattr(g, "_log_event_row", lambda *a, **k: rows.append(a))
        self._tmp_root(monkeypatch, b"x = 1\ny = 2\n")
        g._emit_repair_telemetry(
            {
                "job_id": 99,
                "site_slug": "telemetry-probe",
                "test_retry_count": 0,
                "test_report": {},
            },
            "patch",
            None,
            [],
        )
        assert "diff_lines=+2/-0" in rows[0][2]

    def test_telemetry_never_raises(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("log sink down")

        monkeypatch.setattr(g, "_log_event_row", _boom)
        self._tmp_root(monkeypatch, b"a\n")
        # must swallow — telemetry must never break the writer node
        g._emit_repair_telemetry(
            {
                "job_id": 99,
                "site_slug": "telemetry-probe",
                "test_retry_count": 1,
                "test_report": {},
            },
            "patch",
            b"a\n",
            [],
        )

    def test_node_wires_emission_on_fix_cycles(self):
        path = os.path.join(ROOT, "webapp", "agents", "graph.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        body = src[
            src.index("def _invoke_code_writer("):src.index("def _invoke_code_tester(")
        ]
        assert "_emit_repair_telemetry(" in body
        at = body.index("_emit_repair_telemetry(")
        # the call must sit under a fix-cycle gate — scan the preceding lines
        preceding = body[max(0, at - 400):at]
        assert "_w24_fix" in preceding, (
            "emission gated on fix cycles — first-draft windows emit nothing"
        )
