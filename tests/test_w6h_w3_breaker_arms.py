"""[w6h W3] Writer breaker arms — Fix A (identical-rejected-edit fixation)
+ Fix B (whole-window pre-write churn) + class telemetry.

Job 695 (royaldesign, the 681 control) burned FIVE writer windows to pc=0
across 3h23m, and the wave-68 breakers (ee5ca5b) were LIVE and SILENT
through all of them:

- **W1** (recursion/step-budget death): ~210 calls of which 159 were
  BYTE-IDENTICAL rejected ``edit_file`` calls (md5 x159) — ``old_string``
  targeted a region the model's own earlier successful edits had already
  rewritten, so "old_string not found" was deterministic and the retry
  carried zero information. No counter moved: ``marker_streak`` needs
  marker args (3, non-consecutive), ``no_progress_calls`` counts only
  SUCCESSFUL read/search. → Fix A counts the identical-rejected streak.
- **W4/W5** (2x 2700s INVOKE-TIMEOUT): 160 + 146 read-only calls with
  ZERO writes. ``no_progress_calls`` never armed because it arms on the
  FIRST write (``if b["has_written"]:``, filesystem_tools.py) — the whole
  window was pre-write. → Fix B counts successful read/search calls from
  window start; nudge at WRITER_PREWRITE_NUDGE (default 40), cap at
  WRITER_PREWRITE_MAX (default 80).

Both arms raise via the EXISTING pre-model hook mechanism (node context —
a tool raise would only be fed back), are NOT window-death strikes, and
draft-protection hands the on-disk draft to the tester. Telemetry: the
``[MODEL]`` ok=0 row gains ``err=<class>`` and breaker deaths emit a
``[LOOP-BREAKER]`` SessionLog row (plan §3).

No-harm controls (C1/C2) pin the healthy shapes: 681 (two windows, 56
edits + 9 writes, both ok=1) and 692 (33-call iterative writing
throughout) must never raise.

Plan: scratch/w6h_w3_plan.md (GUARDIAN row 29: commit 1 APPROVED
AS-WRITTEN). Harness: tests/test_wave68_writer_loop_breakers.py.
"""

from __future__ import annotations

import importlib
import inspect
import os
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

fs = importlib.import_module("agents.tools.filesystem_tools")  # noqa: E402
subagents = importlib.import_module("agents.subagents")  # noqa: E402


def _tools(root) -> dict:
    tools = fs.get_filesystem_tools(project_root=str(root), syntax_gate=True)
    return {t.name: t.func for t in tools}


@pytest.fixture(autouse=True)
def _fresh_breakers():
    """Breaker dict is module state (same exposure the wave-60 gate-0
    streak accepts); every test starts clean."""
    fs.reset_writer_loop_breakers()
    yield
    fs.reset_writer_loop_breakers()


def _seed_file(root, name: str = "scratch.py", body: str = "X = 1\n") -> str:
    d = Path(root) / "workspace" / "w6hw3"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(body, encoding="utf-8")
    return str(p)


# ─── Fix A: identical-rejected-edit fixation (695 W1 class) ──────────────────


class TestEditFixationBreaker:
    def test_identical_rejected_edits_streak_counts(self, tmp_path):
        """A1: three byte-identical rejected edits (old_string can never
        match the seeded bytes) must move the fixation streak to 3."""
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        for _ in range(3):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        st = fs.writer_loop_breaker_state()
        assert st["rejected_edit_streak"] == 3

    def test_edit_fixation_cap_raises_named_class(self, tmp_path):
        """A2: the default cap (10) terminates the window with the named
        class; the message names the mechanism, the way out, and the
        draft-protection salvage."""
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        for _ in range(10):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        with pytest.raises(fs.WriterEditFixation) as ei:
            fs.check_writer_loop_breakers()
        msg = str(ei.value)
        assert "identical rejected edit_file" in msg
        assert "read_file" in msg
        assert "draft-protection" in msg

    def test_env_cap_override_fixation(self, tmp_path, monkeypatch):
        """A3: WRITER_EDIT_FIXATION_MAX is read at call time (the
        _breaker_env_int contract — ops kill-switch without a revert)."""
        monkeypatch.setenv("WRITER_EDIT_FIXATION_MAX", "3")
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        for _ in range(2):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        assert fs.check_writer_loop_breakers() is None
        edit(path=path, old_string="X = 999", new_string="X = 1000")
        with pytest.raises(fs.WriterEditFixation):
            fs.check_writer_loop_breakers()

    def test_different_rejected_edit_restarts_streak(self, tmp_path):
        """A4: a model that VARIES the call between retries (681-style) does
        not trip — only the byte-identical retry is fixation."""
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        for _ in range(5):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        assert fs.writer_loop_breaker_state()["rejected_edit_streak"] == 5
        # one different-args rejected call restarts the streak
        edit(path=path, old_string="X = 999", new_string="X = 1001")
        assert fs.writer_loop_breaker_state()["rejected_edit_streak"] == 1
        for _ in range(4):
            edit(path=path, old_string="X = 999", new_string="X = 1001")
        st = fs.writer_loop_breaker_state()
        assert st["rejected_edit_streak"] == 5
        fs.check_writer_loop_breakers()  # no raise below the cap

    def test_successful_edit_resets_fixation_streak(self, tmp_path):
        """A5: a landed edit proves the model can act — the streak and the
        hash reset, and a fresh fixation run starts from zero."""
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        for _ in range(6):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        out = edit(path=path, old_string="X = 1", new_string="X = 2")
        assert out.startswith("Successfully replaced")
        assert fs.writer_loop_breaker_state()["rejected_edit_streak"] == 0
        for _ in range(6):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        st = fs.writer_loop_breaker_state()
        assert st["rejected_edit_streak"] == 6
        fs.check_writer_loop_breakers()  # 6 < 10 — no raise

    def test_successful_write_resets_fixation_streak(self, tmp_path):
        """A6: same reset contract on the write_file success path."""
        edit = _tools(tmp_path)["edit_file"]
        write = _tools(tmp_path)["write_file"]
        path = _seed_file(tmp_path)
        for _ in range(6):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        write(path=path, content="X = 2\n")
        assert fs.writer_loop_breaker_state()["rejected_edit_streak"] == 0
        for _ in range(6):
            edit(path=path, old_string="X = 999", new_string="X = 1000")
        st = fs.writer_loop_breaker_state()
        assert st["rejected_edit_streak"] == 6
        fs.check_writer_loop_breakers()  # no raise

    def test_marker_rejections_do_not_double_count(self, tmp_path):
        """A7: interaction guard — marker-arg rejections have their OWN
        streak with its own cap and remediation text; they must not also
        feed the fixation counter (double-counting would couple unrelated
        caps and fire the wrong class)."""
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        marker = (
            "SYSTEM MARKER — never write this text into any file. "
            "[elided 1234 chars — the file is on disk; read_file it if "
            "you need it]"
        )
        for _ in range(3):
            edit(path=path, old_string=marker, new_string="y")
        st = fs.writer_loop_breaker_state()
        assert st["marker_streak"] == 3
        assert st["rejected_edit_streak"] == 0

    def test_f821_rejections_do_not_count_toward_fixation(self, tmp_path, monkeypatch):
        """A8: scope pin — F821 gate rejections belong to the wave-22
        reset_syntax_reject_streak loop, not the fixation counter."""
        monkeypatch.setattr(
            fs, "_f821_outcome",
            lambda safe, content: ("REJECTED: undefined name 'foo'", None),
        )
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        for _ in range(6):
            # old_string MATCHES the seeded bytes — the rejection comes from
            # the F821 gate, not the match-failure seams Fix A counts.
            edit(path=path, old_string="X = 1", new_string="foo()")
        st = fs.writer_loop_breaker_state()
        assert st["rejected_edit_streak"] == 0

    def test_reset_at_create_code_writer_clears_fixation(self, monkeypatch):
        """A10: window-start hygiene — a terminal streak from one seam must
        never arm the breaker on the next seam's first turns (mirrors the
        wave-68 reset pin, extended to the new keys)."""
        fs._WRITER_LOOP_BREAKERS["rejected_edit_streak"] = 99
        fs._WRITER_LOOP_BREAKERS["last_rejected_edit_hash"] = "deadbeef"
        monkeypatch.setattr(subagents, "_build_agent", lambda *a, **k: object())
        subagents.create_code_writer(site_slug="w6hw3")
        st = fs.writer_loop_breaker_state()
        assert st["rejected_edit_streak"] == 0
        assert st["last_rejected_edit_hash"] == ""

    def test_695_w1_replay_trips_at_cap(self, tmp_path):
        """A11 — THE e2e-shape red: 695's W1 was productive (~10 successful
        edits) then looped ONE stale call 159 times to the step budget.
        With Fix A the identical loop dies at the cap (10) instead."""
        body = "PLACEHOLDER = 0\n" + "".join(
            f"VAL{i} = {i}\n" for i in range(1, 12)
        )
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path, body=body)
        # productive phase: 10 distinct successful edits (streak never builds;
        # PLACEHOLDER is defined at the top so the F821 gate passes the edits)
        for i in range(1, 11):
            out = edit(
                path=path,
                old_string=f"VAL{i} = {i}",
                new_string=f"VAL{i} = PLACEHOLDER",
            )
            assert out.startswith("Successfully replaced")
            fs.check_writer_loop_breakers()
        # fixation phase: the model re-issues the ALREADY-APPLIED first edit —
        # "VAL1 = 1" is gone from the file (now "VAL1 = PLACEHOLDER") and is
        # not a substring of any remaining line, so every retry is rejected.
        stale = dict(
            path=path, old_string="VAL1 = 1", new_string="VAL1 = PLACEHOLDER"
        )
        for i in range(1, 21):
            out = edit(**stale)
            assert "old_string not found" in out, (
                "the replay must be in the rejected-edit regime, not matching"
            )
            try:
                fs.check_writer_loop_breakers()
            except fs.WriterEditFixation:
                assert i <= 11, f"fixation cap must trip by call ~10, tripped at {i}"
                return
        pytest.fail(
            "no WriterEditFixation raise within 20 identical rejected edits "
            "(695 W1 burned 159 — the window is unbounded today)"
        )


# ─── Fix B: whole-window pre-write churn (695 W4/W5 class) ───────────────────


class TestPreWriteChurnBreaker:
    def test_prewrite_reads_count_when_no_write(self, tmp_path):
        """B1: pre-write read/search calls now COUNT (the ee5ca5b arming
        gate hid whole-window churn), but below the cap nothing raises."""
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        for _ in range(50):
            read(path=path)
        st = fs.writer_loop_breaker_state()
        assert st["pre_write_calls"] == 50
        fs.check_writer_loop_breakers()  # 50 < 80 — no raise

    def test_prewrite_cap_raises_named_class(self, tmp_path):
        """B2 — THE RCA red test: 81 successful read/search calls with ZERO
        writes must terminate the window with the named class (today the
        checker returns None and the window burns to the 2700s wall)."""
        read = _tools(tmp_path)["read_file"]
        search = _tools(tmp_path)["search_content"]
        searchf = _tools(tmp_path)["search_files"]
        path = _seed_file(tmp_path)
        for i in range(81):
            if i % 3 == 0:
                searchf(pattern="*.py", path=str(Path(path).parent))
            elif i % 3 == 1:
                search(pattern="X", path=str(Path(path).parent))
            else:
                read(path=path)
        with pytest.raises(fs.WriterPreWriteChurn) as ei:
            fs.check_writer_loop_breakers()
        msg = str(ei.value)
        assert "zero writes" in msg
        assert "draft-protection" in msg

    def test_prewrite_env_cap_override(self, tmp_path, monkeypatch):
        """B3: WRITER_PREWRITE_MAX is read at call time."""
        monkeypatch.setenv("WRITER_PREWRITE_MAX", "10")
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        for _ in range(9):
            read(path=path)
        assert fs.check_writer_loop_breakers() is None
        read(path=path)
        with pytest.raises(fs.WriterPreWriteChurn):
            fs.check_writer_loop_breakers()

    def test_prewrite_nudge_fires_once_at_threshold(self, tmp_path, monkeypatch):
        """B4: the one-time nudge rides the tool result the model reads and
        names both the action (write_file) and the class."""
        monkeypatch.setenv("WRITER_PREWRITE_NUDGE", "5")
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        for _ in range(4):
            out = read(path=path)
            assert "[SYSTEM] Progress note" not in out
        fifth = read(path=path)
        assert "[SYSTEM] Progress note" in fifth
        assert "write_file" in fifth
        assert "WriterPreWriteChurn" in fifth
        sixth = read(path=path)
        assert sixth.count("[SYSTEM] Progress note") == 0, (
            "the pre-write nudge is one-time per window"
        )

    def test_write_stops_prewrite_counting_and_resets(self, tmp_path):
        """B5: the first write switches counting to the POST-write regime —
        reads then feed no_progress_calls (today's contract), the pre-write
        counter goes inactive, and the next write resets both."""
        read = _tools(tmp_path)["read_file"]
        write = _tools(tmp_path)["write_file"]
        path = _seed_file(tmp_path)
        for _ in range(10):
            read(path=path)
        assert fs.writer_loop_breaker_state()["pre_write_calls"] == 10
        write(path=path, content="X = 2\n")
        for _ in range(10):
            read(path=path)
        st = fs.writer_loop_breaker_state()
        assert st["pre_write_calls"] == 0, (
            "after the first write the pre-write counter is inactive"
        )
        assert st["no_progress_calls"] == 10, (
            "post-write semantics byte-identical to today"
        )
        write(path=path, content="X = 3\n")
        st = fs.writer_loop_breaker_state()
        assert st["no_progress_calls"] == 0
        assert st["pre_write_calls"] == 0
        assert st["pre_write_nudged"] is False

    def test_postwrite_semantics_unchanged(self, tmp_path):
        """B6: explicit pin — pre-write reads never feed the POST-write
        counter; has_written stays False (the wave-68 contract, unchanged)."""
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        for _ in range(60):
            read(path=path)
        st = fs.writer_loop_breaker_state()
        assert st["no_progress_calls"] == 0
        assert st["has_written"] is False

    def test_failed_reads_do_not_count(self, tmp_path):
        """B7: only SUCCESSFUL read/search calls count — a failed call
        learned nothing about the code (mirrors the wave-68 docstring)."""
        read = _tools(tmp_path)["read_file"]
        _seed_file(tmp_path)
        read(path=str(Path(tmp_path) / "workspace" / "w6hw3" / "missing.py"))
        read(path=str(Path(tmp_path) / "workspace" / "w6hw3" / "scratch.py"), line=99999)
        st = fs.writer_loop_breaker_state()
        assert st["pre_write_calls"] == 0
        assert st["no_progress_calls"] == 0

    def test_695_w4_replay_trips_at_cap(self, tmp_path):
        """B9: the W4 replay — 160 read-only calls to the 2700s wall today;
        with Fix B the window dies at ~80 with the named class."""
        read = _tools(tmp_path)["read_file"]
        search = _tools(tmp_path)["search_content"]
        path = _seed_file(tmp_path)
        for i in range(1, 201):
            if i % 2:
                read(path=path)
            else:
                search(pattern="X", path=str(Path(path).parent))
            try:
                fs.check_writer_loop_breakers()
            except fs.WriterPreWriteChurn:
                assert i <= 81, f"cap must trip by call ~81, tripped at {i}"
                return
        pytest.fail(
            "no WriterPreWriteChurn raise within 200 read-only calls "
            "(695 W4/W5 burned 160 + 146 to the wall clock)"
        )

    def test_reset_clears_prewrite_keys(self, monkeypatch):
        """B10: window-start hygiene covers the pre-write keys too."""
        fs._WRITER_LOOP_BREAKERS["pre_write_calls"] = 99
        fs._WRITER_LOOP_BREAKERS["pre_write_nudged"] = True
        monkeypatch.setattr(subagents, "_build_agent", lambda *a, **k: object())
        subagents.create_code_writer(site_slug="w6hw3")
        st = fs.writer_loop_breaker_state()
        assert st["pre_write_calls"] == 0
        assert st["pre_write_nudged"] is False


# ─── No-harm controls: the healthy shapes must never raise ───────────────────


class TestNoHarmControls:
    def test_681_shape_two_windows_never_raise(self, tmp_path):
        """C1: the 681 control (PASS pc=10) — two windows, writes and
        DISTINCT edits throughout, read phases short of the caps. Every
        check stays silent. Must be GREEN before AND after the build."""
        edit = _tools(tmp_path)["edit_file"]
        write = _tools(tmp_path)["write_file"]
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path, name="draft681.py", body="S = 0\n")
        # window 1: ~30 distinct edits + 4 writes + ~20 reads
        for i in range(1, 31):
            out = edit(
                path=path, old_string=f"S = {i - 1}", new_string=f"S = {i}"
            )
            assert out.startswith("Successfully replaced"), out
            if i % 8 == 0:
                write(path=path, content=f"S = {i}\n")
            if i % 2 == 0:
                read(path=path)
            fs.check_writer_loop_breakers()
        fs.reset_writer_loop_breakers()  # create_code_writer boundary
        # window 2: ~26 distinct edits + 5 writes + ~20 reads
        for i in range(31, 57):
            out = edit(
                path=path, old_string=f"S = {i - 1}", new_string=f"S = {i}"
            )
            assert out.startswith("Successfully replaced"), out
            if i % 6 == 0:
                write(path=path, content=f"S = {i}\n")
            if i % 2 == 0:
                read(path=path)
            fs.check_writer_loop_breakers()

    def test_692_shape_iterative_writes_never_raise(self, tmp_path):
        """C2: the 692 control (PASS pc=6) — a 33-call iterative window
        writing throughout (read → edit → write per cycle). Silent."""
        edit = _tools(tmp_path)["edit_file"]
        write = _tools(tmp_path)["write_file"]
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path, name="draft692.py", body="S = 0\n")
        for i in range(1, 12):  # 11 cycles x 3 calls = 33
            read(path=path)
            out = edit(path=path, old_string=f"S = {i - 1}", new_string=f"S = {i}")
            assert out.startswith("Successfully replaced"), out
            write(path=path, content=f"S = {i}\n")
            fs.check_writer_loop_breakers()


# ─── Classification: breaker deaths are NOT window-death strikes ─────────────


class TestBreakerClassification:
    def test_all_four_breaker_classes_are_not_window_deaths(self):
        """A9/B8: the classification pin extended to the two new classes —
        a controlled, salvaged termination must not count as a window-hang
        strike (that would clamp the NEXT window to the fail-fast base) nor
        read as a recursion death. Also pins Ruling 4's build constraint:
        the raise messages must not contain the string
        _writer_window_death matches on ('wall-clock timeout')."""
        from agents.graph import _writer_recursion_death, _writer_window_death

        for cls in (
            fs.WriterMarkerTrap,
            fs.WriterNoProgress,
            fs.WriterEditFixation,
            fs.WriterPreWriteChurn,
        ):
            exc = cls("loop-breaker terminated the window")
            assert not _writer_recursion_death(str(exc), type(exc).__name__)
            assert not _writer_window_death(str(exc), type(exc).__name__)


# ─── Telemetry: the named class must be VISIBLE ──────────────────────────────


def _job(db):
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(
        url="https://w6hw3.example.com/", status="processing",
        input_mode="url_list", page_type="product",
    )


class TestBreakerTelemetry:
    def test_model_row_carries_err_class(self, db):
        """T1: the [MODEL] row carries the breaker class on dead rows (na on
        healthy rows) — 695's W1 showed only a bare ok=0."""
        import agents.graph as g

        ident = {
            "requested": "litellm/openrouter/z-ai/glm-5.3-flash",
            "effective": "litellm/openrouter/z-ai/glm-5.3-flash",
            "source": "admin",
            "ladder": "default",
        }
        job = _job(db)
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": [], "_error": "loop-breaker terminated the window",
             "_error_class": "WriterPreWriteChurn", "_model_identity": dict(ident)},
            "code_writer", {},
        )
        from scraper.models import SessionLog

        row = (
            SessionLog.objects.filter(job_id=job.id, content__startswith="[MODEL]")
            .order_by("seq")
            .first()
        )
        assert row is not None
        toks = dict(
            t.partition("=")[::2] for t in row.content[len("[MODEL] "):].split()
        )
        assert toks["ok"] == "0"
        assert toks["err"] == "WriterPreWriteChurn"
        # healthy row: err reads na
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": [{"type": "ai", "content": "x"}],
             "_model_identity": dict(ident)},
            "code_writer", {},
        )
        row2 = (
            SessionLog.objects.filter(job_id=job.id, content__startswith="[MODEL]")
            .order_by("seq")
            .last()
        )
        toks2 = dict(
            t.partition("=")[::2] for t in row2.content[len("[MODEL] "):].split()
        )
        assert toks2["ok"] == "1"
        assert toks2["err"] == "na"

    def test_loop_breaker_row_builder(self):
        """T2: the [LOOP-BREAKER] row payload names the class and the
        salvage contract, and the emission is actually wired into
        _invoke_code_writer (grep-anchor at the call site)."""
        import agents.graph as g

        assert hasattr(g, "_loop_breaker_row")
        payload = g._loop_breaker_row("WriterEditFixation", "stale edit x10")
        assert "WriterEditFixation" in payload
        assert "draft-protection" in payload
        src = inspect.getsource(g._invoke_code_writer)
        assert "[LOOP-BREAKER]" in src, (
            "the row must be emitted from the writer invocation path "
            "(the [LOOP-BREAKER] prefix lives at the emission site)"
        )
        assert "_loop_breaker_row" in src, (
            "the emitter must build the row via the tested builder"
        )
        assert "WRITER_LOOP_BREAKER_CLASSES" in src, (
            "the emitter must key on the exported class registry"
        )
        # the registry covers all five breaker classes (wave-71 W2 added
        # WriterTemplateReread — first-draft template-reread guard)
        assert set(fs.WRITER_LOOP_BREAKER_CLASSES) == {
            "WriterMarkerTrap",
            "WriterNoProgress",
            "WriterEditFixation",
            "WriterPreWriteChurn",
            "WriterTemplateReread",
        }


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
