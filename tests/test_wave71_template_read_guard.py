"""[wave-71 W2] First-draft template-read guard (D6, wave-68 breaker family).

Prod 1594/1587/1580: the FIRST-DRAFT writer (template already embedded —
``[WRITER-EMBED] mode=bounded template=file embed=47,500``) re-read the
template FILE 20+ times via untargeted ``read_file`` (each a ~40K-char
head+tail SNIPPED payload), never wrote a draft, and died at
INVOKE-TIMEOUT 2585s — WriterNoProgress 40/80 was calibrated for ~2.5s
turns and never fires in the 90-120s/turn regime. Wave-70's patch contract
deliberately does not touch first-draft windows; this is the excluded
lane's guard.

Contract:
- breaker keys: ``template_read_gate`` (armed ⟺ first-draft window,
  i.e. ``embed_kind == "file"``), ``template_read_calls``,
  ``template_read_nudged`` — reset by ``reset_writer_loop_breakers`` and
  armed by ``create_code_writer`` from ``embed_kind``;
- in ``read_file`` (AFTER ``_enforce_root``, BEFORE the open): a gated
  window's untargeted read of a ``templates/*.py`` file returns a POINTER
  (pointing at ``read_file(path, line=<span>)``; never claims the file is
  fully in-prompt) and counts; a TARGETED span read (``line=``/``offset=``)
  returns content untouched but also counts;
- nudge ``WRITER_TEMPLATE_READ_NUDGE`` (default 4): one-time
  "[SYSTEM] Progress note" appended by the counting path;
- breaker ``WRITER_TEMPLATE_READ_CAP`` (default 8): ``check_writer_loop_breakers``
  raises the new ``WriterTemplateReread`` — in WRITER_LOOP_BREAKER_CLASSES
  so the pre-model hook and the [LOOP-BREAKER] emitter wire with no
  further changes; inherits the wave-68 contract (not a window-death
  strike; draft-protection hands any on-disk draft to the tester);
- ``WRITER_TEMPLATE_READ_CAP=0`` disables the whole gate (intercept,
  counting, breaker) — byte-identical read_file;
- ungated windows (draft/fix cycles, embed_kind "draft") read templates
  exactly as today.

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave71_template_read_guard.py -q"
"""
from __future__ import annotations

import importlib
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

fs = importlib.import_module("agents.tools.filesystem_tools")  # noqa: E402
subagents = importlib.import_module("agents.subagents")  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_loop_breakers_after_test():
    """[w93.5 suite hygiene] _arm() leaves ``template_read_gate`` armed in the
    module-global breaker dict; with the root suite + webapp/tests now sharing
    one gate process, the leak reached webapp/tests/test_filesystem_tools.py
    ::TestReadFilePaging (its workspace read of a templates/ file got the
    wave-71 REDIRECT instead of SNIPPED paging). Reset after every test here
    so the armed state never escapes this file."""
    yield
    fs.reset_writer_loop_breakers()

NUDGE_ENV = "WRITER_TEMPLATE_READ_NUDGE"
CAP_ENV = "WRITER_TEMPLATE_READ_CAP"


@pytest.fixture()
def template_tree(tmp_path, monkeypatch):
    """A templates/ tree with a big-enough demo scraper (untargeted reads of
    small files return full content today — the intercept must fire on the
    PATH, not the size)."""
    tdir = tmp_path / "templates"
    tdir.mkdir()
    body = "\n".join(f"# filler line {i}  # noqa" for i in range(1, 600))
    (tdir / "shopify_scraper.py").write_text(
        "class ShopifyScraper:\n" + body + "\n", encoding="utf-8"
    )
    (tmp_path / "workspace" / "demo-com").mkdir(parents=True)
    (tmp_path / "workspace" / "demo-com" / "scraper_draft.py").write_text(
        "PRICE_SELECTOR = '.price'\n", encoding="utf-8"
    )
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    return tmp_path


def _read_tool(tmp_path):
    tools = fs.get_filesystem_tools(project_root=str(tmp_path))
    return next(t for t in tools if t.name == "read_file")


def _arm(monkeypatch, gate=True):
    fs.reset_writer_loop_breakers(template_read_gate=gate)


class TestBreakerStateKeys:
    def test_state_carries_the_three_keys(self, monkeypatch):
        fs.reset_writer_loop_breakers(template_read_gate=True)
        st = fs.writer_loop_breaker_state()
        assert st["template_read_gate"] is True
        assert st["template_read_calls"] == 0
        assert st["template_read_nudged"] is False

    def test_reset_default_disarms(self, monkeypatch):
        fs.reset_writer_loop_breakers(template_read_gate=True)
        fs.reset_writer_loop_breakers()
        assert fs.writer_loop_breaker_state()["template_read_gate"] is False

    def test_breaker_class_registered(self):
        assert "WriterTemplateReread" in fs.WRITER_LOOP_BREAKER_CLASSES, (
            "the pre-model hook + [LOOP-BREAKER] emitter key on this tuple — "
            "no further wiring may be needed"
        )
        assert issubclass(fs.WriterTemplateReread, RuntimeError)

    def test_not_a_window_death_classifier(self):
        """Wave-68 contract: a controlled breaker exit is not a window-hang
        strike (no clamping of the next window) — same pin shape as
        test_wave68's ``test_termination_classes_are_not_window_deaths``."""
        from agents.graph import _writer_recursion_death, _writer_window_death

        exc = fs.WriterTemplateReread("template reread cap")
        assert not _writer_window_death(str(exc), type(exc).__name__)
        assert not _writer_recursion_death(str(exc), type(exc).__name__)


class TestUntargetedIntercept:
    def test_untargeted_template_read_returns_pointer(
        self, template_tree, monkeypatch
    ):
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        out = tool.invoke({"path": "templates/shopify_scraper.py"})
        assert "line=" in out, "the pointer must aim at a targeted span read"
        assert "ShopifyScraper" not in out, (
            "no template body may come back — the embed is already in-prompt "
            "and the pointer exists to stop 40K-char head+tail payloads"
        )

    def test_counts_each_untargeted_read(self, template_tree, monkeypatch):
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        for _ in range(3):
            tool.invoke({"path": "templates/shopify_scraper.py"})
        assert fs.writer_loop_breaker_state()["template_read_calls"] == 3

    def test_nudge_after_threshold(self, template_tree, monkeypatch):
        monkeypatch.setenv(NUDGE_ENV, "2")
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        first = tool.invoke({"path": "templates/shopify_scraper.py"})
        second = tool.invoke({"path": "templates/shopify_scraper.py"})
        assert "Progress note" not in first
        assert "Progress note" in second, "the one-time nudge must latch"
        assert fs.writer_loop_breaker_state()["template_read_nudged"] is True

    def test_cap_breaker_raises(self, template_tree, monkeypatch):
        monkeypatch.setenv(CAP_ENV, "3")
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        for _ in range(3):
            tool.invoke({"path": "templates/shopify_scraper.py"})
        with pytest.raises(fs.WriterTemplateReread):
            fs.check_writer_loop_breakers()


class TestSpanReadsStillCount:
    def test_targeted_span_read_returns_content_and_counts(
        self, template_tree, monkeypatch
    ):
        """The `_do_not_read_note` idiom (draft_context: DIRECTS span reads)
        must keep working — content comes back, but the read is counted so
        sustained span churn still trips the cap."""
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        out = tool.invoke({"path": "templates/shopify_scraper.py", "line": 2,
                           "num_lines": 3})
        assert "filler line 2" in out, "span reads must return real content"
        assert fs.writer_loop_breaker_state()["template_read_calls"] == 1

    def test_span_reads_reach_the_cap(self, template_tree, monkeypatch):
        monkeypatch.setenv(CAP_ENV, "3")
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        for ln in (2, 3, 4):
            tool.invoke({"path": "templates/shopify_scraper.py", "line": ln})
        with pytest.raises(fs.WriterTemplateReread):
            fs.check_writer_loop_breakers()


class TestScope:
    def test_untargeted_draft_read_unaffected(self, template_tree, monkeypatch):
        """Only templates/*.py is intercepted — the draft itself is fair
        game (wave-59 writer-memory reads it)."""
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        out = tool.invoke(
            {"path": "workspace/demo-com/scraper_draft.py"}
        )
        assert "PRICE_SELECTOR" in out
        assert fs.writer_loop_breaker_state()["template_read_calls"] == 0

    def test_non_py_template_file_unaffected(self, template_tree, monkeypatch):
        (template_tree / "templates" / "notes.md").write_text(
            "hello\n", encoding="utf-8"
        )
        _arm(monkeypatch)
        tool = _read_tool(template_tree)
        out = tool.invoke({"path": "templates/notes.md"})
        assert "hello" in out
        assert fs.writer_loop_breaker_state()["template_read_calls"] == 0

    def test_ungated_window_reads_template_as_today(
        self, template_tree, monkeypatch
    ):
        """Fix-cycle windows (embed_kind "draft") are untouched — the file
        is NOT in their prompt, so whole-file reads stay legal."""
        _arm(monkeypatch, gate=False)
        tool = _read_tool(template_tree)
        out = tool.invoke({"path": "templates/shopify_scraper.py"})
        assert "ShopifyScraper" in out
        assert fs.writer_loop_breaker_state()["template_read_calls"] == 0


class TestKillSwitch:
    def test_cap_zero_disables_everything(self, template_tree, monkeypatch):
        monkeypatch.setenv(CAP_ENV, "0")
        fs.reset_writer_loop_breakers(template_read_gate=True)
        tool = _read_tool(template_tree)
        out = tool.invoke({"path": "templates/shopify_scraper.py"})
        assert "ShopifyScraper" in out, "byte-identical read_file"
        assert fs.writer_loop_breaker_state()["template_read_calls"] == 0
        fs.check_writer_loop_breakers()  # must not raise


class TestArming:
    def test_create_code_writer_arms_for_file_kind(self, monkeypatch):
        monkeypatch.setattr(subagents, "_build_agent", lambda *a, **k: object())
        subagents.create_code_writer(site_slug="w71", embed_kind="file")
        assert fs.writer_loop_breaker_state()["template_read_gate"] is True

    def test_create_code_writer_disarms_for_draft_kind(self, monkeypatch):
        monkeypatch.setattr(subagents, "_build_agent", lambda *a, **k: object())
        subagents.create_code_writer(site_slug="w71", embed_kind="draft")
        assert fs.writer_loop_breaker_state()["template_read_gate"] is False
        subagents.create_code_writer(site_slug="w71")
        assert fs.writer_loop_breaker_state()["template_read_gate"] is False


class TestSourcePins:
    def test_intercept_sits_after_enforce_root_before_open(self):
        src = open(
            os.path.join(ROOT, "webapp/agents/tools/filesystem_tools.py")
        ).read()
        enforce = src.find("safe = _enforce_root(path, root)")
        intercept = src.find("[wave-71 W2] First-draft template-read guard")
        # the open that FOLLOWs the intercept (read_file's own read) — an
        # earlier tool in the file also opens files.
        open_call = src.find("with open(safe, encoding=\"utf-8\") as f:", intercept)
        assert enforce != -1 and intercept != -1 and open_call != -1
        assert enforce < intercept < open_call, (
            "the intercept must gate BEFORE the open (a whole-file payload "
            "must never be built)"
        )

    def test_breaker_check_reads_the_cap(self):
        src = open(
            os.path.join(ROOT, "webapp/agents/tools/filesystem_tools.py")
        ).read()
        at = src.find("raise WriterTemplateReread(")
        seg = src[max(0, at - 400):at + 600]
        assert "template_read_gate" in seg and "_template_read_cap()" in seg

    def test_arming_at_the_factory(self):
        src = open(os.path.join(ROOT, "webapp/agents/subagents.py")).read()
        assert re.search(
            r'reset_writer_loop_breakers\(\s*'
            r'template_read_gate=\(embed_kind or "draft"\) == "file"\s*'
            r"\)",
            src,
        ), (
            "create_code_writer arms from embed_kind — file ⟺ first-draft "
            "(graph.py embed_kind=\"draft\" if _eow_active else \"file\")"
        )
