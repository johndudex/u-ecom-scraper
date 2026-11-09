"""[wave-70 D1] Deterministic repair-policy gate.

Prod job 1645 (2026-11-09): repair windows of 77 → 95 → 133 writer calls
(6.2M/9.5M/12.9M input tok), tester confidence 0.82 → 0.50, BudgetRefused
death — every window a full regeneration the harness itself sanctioned (the
non-scaffold tail orders "You MUST call write_file"). On fix cycles whose
tester remediation targets mapping/scraper, the cycle must be a PATCH cycle:
edit-only contract, write_file blocked. Everything else stays byte-identical
legacy — the gate is an INVERSION of the default for exactly one shape, not a
new guard on hot paths.

Policy is three-valued in effect: "patch" or "legacy", where legacy means
"exactly today" (the critique's regression guard: non-fix cycles arm NOTHING,
first-draft windows keep zero guard). WRITER_REPAIR_POLICY=off forces legacy
everywhere (rollback = env, no redeploy).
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
import agents.subagents as sub  # noqa: E402


class TestDeriveRepairPolicy:
    def _derive(self, fix, eow, remediation, monkeypatch=None):
        return g._derive_repair_policy(
            w24_fix=fix, eow_active=eow, remediation=remediation
        )

    def test_patch_on_eow_fix_cycle_target_scraper(self):
        assert self._derive(True, True, {"target": "scraper"}) == "patch"

    def test_patch_on_eow_fix_cycle_target_mapping(self):
        assert self._derive(True, True, {"target": "mapping"}) == "patch"

    def test_legacy_on_strategy_target(self):
        # Defensive only (strategy cycles pivot before the writer), but the
        # truth table must still hold.
        assert self._derive(True, True, {"target": "strategy"}) == "legacy"

    def test_legacy_without_eow_base(self):
        # Template changed / draft unparseable: regeneration IS the move.
        assert self._derive(True, False, {"target": "scraper"}) == "legacy"

    def test_legacy_on_non_fix_cycle_even_with_eow(self):
        # First-draft windows: zero guard, byte-identical today.
        assert self._derive(False, True, {"target": "scraper"}) == "legacy"

    def test_legacy_with_missing_or_malformed_remediation(self):
        assert self._derive(True, True, None) == "legacy"
        assert self._derive(True, True, {}) == "legacy"
        assert self._derive(True, True, {"target": ""}) == "legacy"
        assert self._derive(True, True, {"target": "  "}) == "legacy"
        assert self._derive(True, True, "scraper") == "legacy"  # not a dict
        assert self._derive(True, True, {"target": "nonsense"}) == "legacy"

    def test_kill_switch_forces_legacy(self, monkeypatch):
        monkeypatch.setenv("WRITER_REPAIR_POLICY", "off")
        assert self._derive(True, True, {"target": "scraper"}) == "legacy"
        monkeypatch.setenv("WRITER_REPAIR_POLICY", "OFF")  # case-insensitive
        assert self._derive(True, True, {"target": "scraper"}) == "legacy"
        monkeypatch.setenv("WRITER_REPAIR_POLICY", "")
        assert self._derive(True, True, {"target": "scraper"}) == "patch"

    def test_target_matching_is_case_insensitive_and_trimmed(self):
        assert self._derive(True, True, {"target": " Scraper "}) == "patch"


class TestWiringContracts:
    def _writer_body(self):
        path = os.path.join(ROOT, "webapp", "agents", "graph.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        return src[
            src.index("def _invoke_code_writer("):src.index("def _invoke_code_tester(")
        ]

    def test_policy_contextvar_declared_in_subagents(self):
        assert hasattr(sub, "_writer_repair_policy"), (
            "the guard needs the wave-70 policy signal"
        )
        assert sub._writer_repair_policy.get() == "legacy", (
            "default MUST be legacy — non-fix windows arm nothing"
        )

    def test_node_sets_and_resets_policy_contextvar(self):
        body = self._writer_body()
        assert "_writer_repair_policy.set(" in body
        assert "_writer_repair_policy.reset(" in body
        # Set and reset must be paired in BOTH exit paths (agent-build except
        # + invocation finally), same discipline as the W24 tokens.
        assert body.count("_writer_repair_policy.reset(") >= 2

    def test_state_field_declared(self):
        path = os.path.join(ROOT, "webapp", "agents", "state.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        assert "writer_repair_policy" in src, (
            "undeclared pass-through keys are the documented dead-behavior "
            "trap (wave-56b/59 C4) — declare it"
        )

    def test_policy_derived_before_message_build(self):
        """The tail builder reads the policy via the state-merge
        ({**state, "writer_repair_policy": ...}) — so the derivation MUST
        precede build_code_writer_message, not sit with the W24 stamps."""
        body = self._writer_body()
        derive_at = body.index("_derive_repair_policy(")
        build_at = body.index("build_code_writer_message(")
        assert derive_at < build_at

    def test_policy_rides_state_merge_into_builder(self):
        body = self._writer_body()
        assert '"writer_repair_policy"' in body, (
            "the node must pass the derived policy into the builder's "
            "state-merge (the builder cannot read the ContextVar — it runs "
            "before the stamps)"
        )
