"""[wave-68] get_llm max_tokens contract — survives the admin reshape.

2026-11-05 full-suite gate (Row 45 precondition, pre-EB-sync) caught this
module breaking collection: the AgentModelConfigAdmin surface it was built
around was REMOVED by the model-config 3-entity reshape (ecf537f — Models /
Credentials / Agent config moved to /intake). The admin-surface classes
(registration contract, effective-now column, save_model stamping, Test
action) tested that removed page and are gone with it — their semantics live
on in tests/test_wave68_model_config.py (TestResolution) and the intake
panels.

What remains here is the LIVE contract the e2e Step-2 catch pinned: get_llm
must accept max_tokens (the Test action passes it — reasoning-drown floor
1024 — and the mock-based unit test missed that the REAL signature rejects
it with a TypeError at the proxy).
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "webapp")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()


class TestGetLLMMaxTokens:
    """[wave-68 e2e Step 2 catch] get_llm must accept max_tokens — the Test
    action passes it (reasoning-drown floor) and the mock-based unit test
    missed that the REAL signature rejects it (TypeError at the proxy)."""

    def test_get_llm_forwards_max_tokens(self):
        from agents.llm import get_llm

        client = get_llm(model="glm-5.3-flash", max_tokens=1024)
        assert client.max_tokens == 1024

    def test_get_llm_default_has_no_max_tokens(self):
        from agents.llm import get_llm

        client = get_llm(model="glm-5.3-flash")
        assert client.max_tokens is None
