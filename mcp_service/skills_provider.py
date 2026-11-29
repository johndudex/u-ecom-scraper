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
from fastmcp.skills.provider import SkillCatalogProvider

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


def enabled_skills_for(token) -> set[str]:
    """The visibility.py twin (``enabled_tools_for``) for skills — INCLUDING
    its type guard, verbatim (security F5): a wrong-typed claim fails closed
    to the empty set, never to a char-list interpretation.

    Stale claim names (skill removed at deploy) degrade to invisible at the
    intersection below — the same property stale ``enabled_tools`` names
    have; never an error.
    """
    claims = getattr(token, "claims", None) or {}
    enabled = claims.get("enabled_skills") or []
    if not isinstance(enabled, (list, tuple, set)):
        return set()
    return set(enabled) & SERVED_SKILLS


class TokenSkillCatalogProvider(SkillCatalogProvider):
    """Per-token whole-skill filtering at the provider (plan §3.1, W0 b1).

    The documented mechanism for per-caller skill visibility (explorer §5.1):
    "a direct read by URI goes through the provider for that caller, just as
    discovery does" — one gate covers ``skills/list``, ``skills/get``, and
    ``resources/read`` of ``skill://`` URIs.

    Verified against the installed fastmcp 4.2.6 (W2 spike,
    scratch/mcp_skills/spike_w2.py): ``_catalog()`` wraps ``load_skills`` in
    ``_once_per_request``, which caches in the REQUEST context keyed by
    provider id — NOT on the provider instance — so every request re-loads
    (stateless HTTP re-auths per request) and the cross-token cache-leak
    variant (security F8.1) is structurally absent; with no request context
    (startup/eager) ``get_access_token()`` returns None and we fail closed
    to []. The cache key does include ``id(provider)``; a future framework
    change that lifts that cache OUT of the request state would show up as
    suite 2's interleaved A/B probes failing — that is their red condition.
    """

    async def load_skills(self):  # list[Skill] — _normalize accepts it
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
        allowed = enabled_skills_for(token)  # None -> set() (fail-closed)
        if not allowed:
            return []
        return [s for s in _ALL_SKILLS if s.name in allowed]
