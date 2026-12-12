"""[wave-93.4 B4] Tester prompt guard — the transport carve-out.

The tester prompt had NO infra vocabulary (recon §2): a driver/relay death
whose stderr rides a traceback was recorded as CRASH + a
``remediation.target: "scraper"`` panic, which promoted a writer cycle on
code that was fine. Two additive hunks fix the vocabulary:

1. a crash-capture EXCEPTION naming the transport family — record the
   verbatim text but do NOT set target:"scraper", do NOT invent
   selector/mapping issues;
2. a remediation decision-rule arm — transport deaths keep
   ``remediation.reason`` starting with ``INFRASTRUCTURE:`` and may omit
   ``target`` (every consumer guards on the value, so omission is inert).

The pre-existing pins must SURVIVE verbatim: "A crash is a code bug …" and
the "CLI CONTRACT VIOLATION" sentence (additive edit only).

Run: docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 python -m pytest tests/test_wave934_tester_prompt_guard.py -q'
"""
from __future__ import annotations

import os
import sys
import textwrap
import unittest.mock as mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

_DRAFT = """
    import argparse
    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("--sample", action="store_true")
        parser.add_argument("--input", type=str)
        parser.add_argument("--limit", type=int)
        args = parser.parse_args()
        if args.input:
            load(args.input)
"""


def _prompt(tmp_path):
    slug = "t"
    ws = tmp_path / "workspace" / slug
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "scraper_draft.py").write_text(
        textwrap.dedent(_DRAFT).lstrip(), encoding="utf-8"
    )
    from agents import subagents as sub

    state = {
        "site_slug": slug,
        "url": "https://x.example/p",
        "input_mode": "url_list",
        "target_fields": ["title"],
        "page_type": "product",
    }
    with mock.patch.dict(os.environ, {"PROJECT_ROOT": str(tmp_path)}):
        msgs = sub.build_code_tester_message(state)
    return str(msgs[0].content)


class TestTransportCarveOutPresent:
    def test_carve_out_named_in_crash_capture(self, tmp_path):
        prompt = _prompt(tmp_path)
        assert "INFRASTRUCTURE" in prompt, (
            "the crash-capture exception must name the transport family as "
            "INFRASTRUCTURE, not a code bug"
        )
        assert 'do NOT set `remediation.target: "scraper"`' in prompt, (
            "the carve-out must forbid the target:scraper panic on a "
            "transport death"
        )

    def test_carve_out_names_the_relay_family(self, tmp_path):
        prompt = _prompt(tmp_path)
        assert "UcRelayUnavailable" in prompt, (
            "the carve-out must name the wave-93.2 D1 relay family so the "
            "tester recognizes the loud declines"
        )

    def test_remediation_rule_carries_infrastructure_reason(self, tmp_path):
        prompt = _prompt(tmp_path)
        assert "INFRASTRUCTURE:" in prompt, (
            "the remediation decision rule must tell the tester to keep "
            "reason starting with INFRASTRUCTURE: on a transport death"
        )


class TestPreExistingPinsSurvive:
    """The edit is ADDITIVE — these verbatim anchors must not move."""

    def test_crash_is_a_code_bug_sentence_stays(self, tmp_path):
        prompt = _prompt(tmp_path)
        assert "A crash is a code bug" in prompt, (
            "the original crash-capture rule must stay verbatim (it still "
            "applies to REAL code tracebacks)"
        )

    def test_cli_contract_sentence_stays(self, tmp_path):
        prompt = _prompt(tmp_path)
        assert "CLI CONTRACT VIOLATION" in prompt, (
            "the argparse exit-2 CLI-contract rule is untouched by B.4"
        )
