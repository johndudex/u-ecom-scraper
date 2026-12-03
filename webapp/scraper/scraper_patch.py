"""[wave-85] Pure lane-1 mechanical scraper patch: rename + prune rows to the
job's resolved schema, injected directly into the production
``scrapers/{slug}/scraper.py`` so standalone code emits the NEW schema.

PURE module — no Django imports at module level, no I/O. The executor
(``tasks._run_project_only_job``) owns all artifact reads/writes; this module
only transforms code strings.

Mirror semantics (never imported, mirrored):
- ``tasks._project_rows`` (tasks.py:5230) — rename via
  ``src.field_mapping.rename_map_from_mapping`` then prune to
  ``resolved ∪ BOOKKEEPING`` in resolved order (``prune_record_to_schema``'s
  ``order=`` rule, content_types.py:374).
- ``webapp/agents/graph.py:_cut_output_filter_blocks`` (:580) — line-based
  block removal with the ``except Exception:`` / ``pass`` terminator.
- ``graph._patch_scraper_output_filter`` (:632) — splice immediately before
  the output write, indented with the anchor line's leading whitespace.

The injected block is SELF-CONTAINED (no ``src.*`` imports — the
browser-service image cannot import them) and does NOT log (R2). Fold notes:
#1 stamp is ORDER-SENSITIVE on ``resolved_fields``; #4 non-dict rows are
DROPPED, never passed through; #9 the marker carries the md5 of the COMPLETE
patched file so already-applied requires BOTH the stamp and byte identity.
"""

from __future__ import annotations

import ast
import hashlib
import re

SCHEMA_PRUNE_MARKER = "# _SCHEMA_PRUNE_APPLIED:"

# First json.dump whose first positional arg is the name `output` and whose
# second starts with `f` (the open file handle). findall must be EXACTLY 1.
_ANCHOR_RE = re.compile(r"\n([ \t]*)json\.dump\(output\s*,\s*f\b")

_MARKER_LINE_RE = re.compile(
    re.escape(SCHEMA_PRUNE_MARKER) + r"([0-9a-f]{12}):([0-9a-f]{32})"
)

_MD5_PLACEHOLDER = "0" * 32


def _canonical_md5(code: str) -> str:
    """md5 of ``code`` with the marker line's md5 field normalized to the
    placeholder. The marker is self-referential (it embeds a hash of the file
    that contains it), so the honest verifiable invariant is: the embedded
    md5 is the hash of the COMPLETE patched file in its canonical form
    (md5 field zeroed). Any byte mutated anywhere else changes it."""
    normalized = _MARKER_LINE_RE.sub(
        lambda m: m.group(0)[: -len(_MD5_PLACEHOLDER)] + _MD5_PLACEHOLDER,
        code,
        count=1,
    )
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def schema_patch_stamp(resolved_fields: list, rename_map: dict) -> str:
    """12-hex contract stamp. ORDER-SENSITIVE on ``resolved_fields`` (fold #1):
    a reorder-only contract MUST produce a different stamp — the prune order
    is part of the contract. Rename items sorted for canonical form."""
    payload = repr((list(resolved_fields), sorted((rename_map or {}).items())))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def cut_schema_prune_blocks(code: str) -> str:
    """Remove every previously injected schema-prune block. Line-based, mirrors
    ``graph._cut_output_filter_blocks``: marker comment line →
    ``except Exception:`` / ``pass`` terminator (+ one swallowed trailing
    blank). A malformed block (no terminator) keeps its lines and stops
    cutting that block."""
    lines = code.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        if lines[i].lstrip().startswith(SCHEMA_PRUNE_MARKER):
            j = i + 1
            while j < n and not (
                lines[j].strip() == "except Exception:"
                and j + 1 < n
                and lines[j + 1].strip() == "pass"
            ):
                j += 1
            if j + 1 < n:
                i = j + 2
                if i < n and lines[i].strip() == "":
                    i += 1  # swallow the injected trailing blank line
                continue
            # malformed block — keep the line and stop cutting this one
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _rename_map(mapping: dict) -> dict:
    """{raw record key: resolved key} for keys that actually CHANGE — the
    exact ``rename_map_from_mapping`` derivation (field_mapping.py:217).
    Import kept INSIDE the function (house style; module stays import-light
    and pure). Failure → empty rename (identity), never a crash."""
    try:
        from src.field_mapping import rename_map_from_mapping

        return rename_map_from_mapping({"mapping": mapping})
    except Exception:
        return {}


def _bookkeeping_fields() -> tuple:
    try:
        from src.content_types import BOOKKEEPING_FIELDS

        return tuple(BOOKKEEPING_FIELDS)
    except Exception:
        return ("url", "src_url", "scraped_at", "status_code")


def _render_block(
    stamp: str, file_md5: str, rename: dict, resolved_fields: list, indent: str
) -> str:
    """The injected block text (plan §1 layout, fold #4 drop semantics).
    Self-contained — NO src.* imports, NO logging (R2). Every line prefixed
    with ``indent``; blank lines stay empty (mirrors the filter splice)."""
    allowed = sorted(set(resolved_fields) | set(_bookkeeping_fields()))
    lines = [
        f"{SCHEMA_PRUNE_MARKER}{stamp}:{file_md5}"
        " — rename + prune rows to the job's schema",
        f"_SCHEMA_RENAME = {rename!r}",
        "_SCHEMA_ALLOWED = {" + ", ".join(repr(k) for k in allowed) + "}",
        f"_SCHEMA_ORDER = {list(resolved_fields)!r}",
        "def _schema_prune_row(row):",
        "    if not isinstance(row, dict):",
        "        return None",
        "    _rec = dict(row)",
        "    for _raw, _tgt in _SCHEMA_RENAME.items():",
        "        if _raw in _rec:",
        "            _rec[_tgt] = _rec.pop(_raw)",
        "    _out = {k: v for k, v in _rec.items() if k in _SCHEMA_ALLOWED}",
        "    _head = [k for k in _SCHEMA_ORDER if k in _out]",
        "    _seen = set(_head)",
        "    return {**{k: _out[k] for k in _head},",
        "            **{k: v for k, v in _out.items() if k not in _seen}}",
        "try:",
        "    _PRUNE_KEY = OUTPUT_KEY if 'OUTPUT_KEY' in dir() else next(",
        "        (k for k, v in output.items() if isinstance(v, list)",
        "         and v and isinstance(v[0], dict)), None)",
        "    if _PRUNE_KEY:",
        "        output[_PRUNE_KEY] = [r for r in (",
        "            _schema_prune_row(x) for x in output[_PRUNE_KEY])",
        "            if r is not None]",
        "except Exception:",
        "    pass",
        "",
    ]
    return "\n".join((indent + line) if line else line for line in lines)


def apply_schema_patch(
    code: str, mapping: dict, resolved_fields: list
) -> tuple[str | None, str]:
    """Pure. Returns ``(patched_code, "")`` on success, ``(None, reason)`` on
    refusal. Refusal reasons: ``no-resolved-schema``, ``duplicate-marker``,
    ``no-anchor``, ``ambiguous-anchor``, ``md5-embed-failed``,
    ``parse-failed``. Distinguished success: ``"already-applied:<stamp>"``
    (fold #9 — requires BOTH the stamp and the current-file md5 match)."""
    if not resolved_fields:
        return None, "no-resolved-schema"

    rename = _rename_map(mapping)
    stamp = schema_patch_stamp(resolved_fields, rename)

    marker_count = code.count(SCHEMA_PRUNE_MARKER)
    if marker_count > 1:
        return None, "duplicate-marker"
    if marker_count == 1:
        current_md5 = _canonical_md5(code)
        match = _MARKER_LINE_RE.search(code)
        if match and match.group(1) == stamp and match.group(2) == current_md5:
            return code, f"already-applied:{stamp}"
        # stale block (different stamp, or bytes mutated under the stamp):
        # cut it first, then proceed to insert a fresh one.
        code = cut_schema_prune_blocks(code)

    matches = list(_ANCHOR_RE.finditer(code))
    if not matches:
        return None, "no-anchor"
    if len(matches) > 1:
        return None, "ambiguous-anchor"
    indent = matches[0].group(1)
    insert_at = matches[0].start() + 1  # just after the newline, i.e. the
    # start of the anchor line — the block lands AFTER any pre-existing
    # _OUTPUT_FILTER_APPLIED block (filter-then-prune order) and immediately
    # BEFORE the anchor.

    def _splice(block_text: str) -> str:
        # block_text already ends with "\n" (render adds the trailing blank);
        # one more "\n" is the swallowed-trailing-blank the cutter removes.
        return code[:insert_at] + block_text + "\n" + code[insert_at:]

    # Two-pass md5 embed (fold #9): the marker carries the canonical md5 of
    # the COMPLETE patched file (see _canonical_md5). Build with the
    # placeholder, measure, rebuild, then verify self-consistency: the final
    # file canonicalized must hash back to the embedded value.
    probe = _splice(
        _render_block(stamp, _MD5_PLACEHOLDER, rename, resolved_fields, indent)
    )
    file_md5 = hashlib.md5(probe.encode("utf-8")).hexdigest()
    patched = _splice(_render_block(stamp, file_md5, rename, resolved_fields, indent))
    if _canonical_md5(patched) != file_md5:
        return None, "md5-embed-failed"

    try:
        ast.parse(patched)
    except SyntaxError:
        return None, "parse-failed"

    return patched, ""
