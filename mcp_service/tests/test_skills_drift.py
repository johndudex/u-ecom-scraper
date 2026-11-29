"""Suite 7 (W2) — manifest ↔ filesystem DRIFT gate, service-side (plan §6).

The D1 pattern applied to skills: the expected catalog is DERIVED at run
time from the django-side frozen manifest (mounted read-only at
``/mcp_skills_django.py`` — the cross-container channel, the exact
``/spec`` + ``/urls.py`` precedent), then compared against the ACTUAL
served skills. Two pins:

  * (name, description) PAIRS — names-only gating would leave description
    drift invisible, and descriptions are the client model's only trigger
    surface (consistency F2);
  * filesystem directories == ``SERVED_SKILLS`` — the loader serves every
    valid folder under ``skills/``; a stray folder ships silently unless
    the manifest knows it.

The django twin (``webapp/tests/test_mcp_skills_token_admin.py``) pins the
manifest against its own literals; THIS test is what makes the pair a real
two-way gate — neither side can drift without one of the two failing.

Remaining figures in content whose sources live outside this container are
named ONE-WAY literal pins in the guardian ledger (consistency F5 — the
rate-limit figures were removed from content entirely instead).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

MANIFEST_PATH = Path("/mcp_skills_django.py")


def _load_manifest() -> dict[str, str]:
    assert MANIFEST_PATH.is_file(), (
        "compose must mount webapp/scraper/mcp_skills.py at "
        "/mcp_skills_django.py (ro) — the drift gate's channel"
    )
    spec = importlib.util.spec_from_file_location("mcp_skills_django", MANIFEST_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = module.SKILLS_MANIFEST
    assert isinstance(manifest, dict) and manifest, type(manifest)
    return dict(manifest)


def test_manifest_pairs_equal_served_frontmatter_pairs() -> None:
    from mcp_service.skills_provider import _ALL_SKILLS

    manifest = _load_manifest()
    served = {
        s.name: s.description
        for s in _ALL_SKILLS
    }
    manifest_only = sorted(set(manifest) - set(served))
    served_only = sorted(set(served) - set(manifest))
    desc_drift = sorted(
        n for n in set(served) & set(manifest) if served[n] != manifest[n]
    )
    assert served == manifest, (
        f"skills drift: manifest-only={manifest_only} "
        f"served-only={served_only} description-drift={desc_drift}"
    )


def test_manifest_names_equal_skill_directories() -> None:
    from mcp_service.skills_provider import SERVED_SKILLS, SKILLS_ROOT

    manifest = _load_manifest()
    dirs = {p.name for p in SKILLS_ROOT.iterdir() if p.is_dir()}
    assert dirs == SERVED_SKILLS == set(manifest), (
        f"drift: dirs={sorted(dirs)} served={sorted(SERVED_SKILLS)} "
        f"manifest={sorted(manifest)}"
    )
