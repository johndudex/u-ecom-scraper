"""Server-side skills: filesystem loader (plan §3.1, W1 scope).

``SKILLS_ROOT`` is baked into the image (``COPY mcp_service/ /app/mcp_service/``)
— content changes are image rebuilds by construction. ``Skill.from_directory``
enforces the spec limits per skill (name == directory name, 1-64 chars
``[a-z0-9-]``, description length, <=512 files, <=16 MiB total); a malformed
skill raises AT IMPORT TIME naming the folder — the config.py refuse-to-boot
precedent, applied to content.

W2 extends this module with the per-token ``TokenSkillCatalogProvider`` on top
of the same loaded values; nothing here may change shape underneath it.

LOG DISCIPLINE: no logger calls in this module (the visibility.py rule) —
skill visibility is enforced to be observably identical for hidden vs
nonexistent, and a log line naming a hidden skill would break that from the
operator side.
"""

from __future__ import annotations

from pathlib import Path

from fastmcp import Skill

SKILLS_ROOT = Path(__file__).parent / "skills"


def load_skill_values() -> list[Skill]:
    """Filesystem-derived skill values — NO hand-maintained parallel dict.

    Sorted by name so every consumer (provider, tests) sees a stable order
    regardless of filesystem iteration order.
    """
    if not SKILLS_ROOT.is_dir():
        raise RuntimeError(
            f"mcp_service: skills root {SKILLS_ROOT} is missing — the image "
            "build is broken (skills are COPYd into the image; never mount "
            "over them)."
        )
    skills: list[Skill] = []
    for entry in sorted(SKILLS_ROOT.iterdir()):
        if not entry.is_dir():
            continue
        # Skill.from_directory validates name==dirname + spec limits and
        # raises naming the folder on violation.
        skills.append(Skill.from_directory(entry))
    if not skills:
        raise RuntimeError(
            f"mcp_service: no skills found under {SKILLS_ROOT} — refusing to "
            "serve an empty catalog by accident."
        )
    return skills


# Module import time = validation time (plan §3.1).
_ALL_SKILLS = load_skill_values()
SERVED_SKILLS = {s.name for s in _ALL_SKILLS}
