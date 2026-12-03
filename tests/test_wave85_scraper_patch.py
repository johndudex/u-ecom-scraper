"""Wave-85 stream A: pure scraper_patch module (webapp/scraper/scraper_patch.py).

Lane-1 mechanical patch: rename + prune rows to the job's resolved schema,
injected directly into the production scraper.py before its ``json.dump``
anchor. RED-first unit tests — written BEFORE the implementation existed.

Pure suite: no Django DB, no network. The module under test is imported as
``scraper.scraper_patch`` (the codebase twin-name convention for
webapp/scraper; run from /app/webapp exactly like the full gate).

Mirror semantics pinned here against the production helpers themselves:
- ``src.field_mapping.rename_map_from_mapping`` (rename dict),
- ``src.content_types.prune_record_to_schema`` + BOOKKEEPING_FIELDS
  (allowed-set + order rule) — i.e. tasks._project_rows (tasks.py:5230).
"""

from __future__ import annotations

import ast
import hashlib
import os
import re

import pytest
from scraper.scraper_patch import (
    SCHEMA_PRUNE_MARKER,
    apply_schema_patch,
    cut_schema_prune_blocks,
    schema_patch_stamp,
)

TEVA_SCRAPER = "/app/scrapers/teva-com/scraper.py"

MAPPING = {
    "book_title": {"target": "title"},
    "price_incl_tax": {"target": "price"},
    "rating": {"target": "rating"},
}
RESOLVED = ["title", "price", "rating"]

ANCHOR_LINE = "json.dump(output, f, indent=2)"

# Synthetic books-toscrape-style scraper: ONE anchor, a pre-existing
# _OUTPUT_FILTER_APPLIED block, module-level exec so the injected block runs
# under exec() with no real I/O (the anchor writes to a StringIO).
SYNTHETIC_SCRAPER = '''\
import io
import json

OUTPUT_KEY = "books"
output = {"books": [
    {"book_title": "T1", "price_incl_tax": "1.00", "url": "http://x/1"},
    {"book_title": "T2", "price_incl_tax": "2.00"},
    "not-a-dict",
    {"book_title": "T3", "rating": "three"},
]}

# _OUTPUT_FILTER_APPLIED:deadbeefc0de — drop non-item pages (content-type aware)
_FILTER_FIELDS = ['book_title']
def _wv(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return True
    return bool(v)
try:
    _OUTPUT_KEY = OUTPUT_KEY if 'OUTPUT_KEY' in dir() else next(
        (k for k, v in output.items() if isinstance(v, list)
         and v and isinstance(v[0], dict)), None)
    if _OUTPUT_KEY:
        output[_OUTPUT_KEY] = [p for p in output[_OUTPUT_KEY]
                               if isinstance(p, dict) and _wv(p.get('book_title'))]
except Exception:
    pass

f = io.StringIO()
''' + ANCHOR_LINE + "\n"


def _expected_project_rows(rows, mapping, resolved_fields):
    """tasks._project_rows semantics, pinned via the real src helpers."""
    from src.content_types import BOOKKEEPING_FIELDS, prune_record_to_schema
    from src.field_mapping import rename_map_from_mapping

    rename = rename_map_from_mapping({"mapping": mapping})
    allowed = set(resolved_fields) | set(BOOKKEEPING_FIELDS)
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rec = dict(row)
        for raw, target in rename.items():
            if raw in rec:
                rec[target] = rec.pop(raw)
        out.append(prune_record_to_schema(rec, allowed, None, order=resolved_fields))
    return out


def _exec_patched(patched_code):
    """exec the patched module; returns the mutated ``output`` dict."""
    ns: dict = {}
    exec(patched_code, ns)  # noqa: S102 — test harness, code we just built
    return ns["output"]


def _row_tuples(rows):
    return [(tuple(row.keys()), tuple(row.values())) if isinstance(row, dict) else row
            for row in rows]


# ── 1. clean apply: rename + prune + order, identical to _project_rows ──────

def test_apply_patch_renames_prunes_parses_and_exec():
    patched, reason = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, RESOLVED)
    assert reason == ""
    assert patched is not None
    ast.parse(patched)  # must not raise

    from src.field_mapping import rename_map_from_mapping
    stamp = schema_patch_stamp(RESOLVED, rename_map_from_mapping({"mapping": MAPPING}))
    marker_line = re.search(
        rf"^{re.escape(SCHEMA_PRUNE_MARKER)}{stamp}:[0-9a-f]{{32}}",
        patched, re.MULTILINE,
    )
    assert marker_line, "marker must carry <stamp>:<md5-of-final-file>"
    # The marker is self-referential: the embedded md5 is the hash of the
    # COMPLETE patched file in canonical form (marker md5 field zeroed).
    embedded_md5 = marker_line.group(0).split(":")[-1]
    canonical = re.sub(
        rf"{re.escape(SCHEMA_PRUNE_MARKER)}[0-9a-f]{{12}}:[0-9a-f]{{32}}",
        lambda m: m.group(0)[:-32] + "0" * 32,
        patched,
    )
    assert hashlib.md5(canonical.encode("utf-8")).hexdigest() == embedded_md5

    got = _exec_patched(patched)["books"]
    original_rows = re.search(
        r"output = \{\"books\": \[(.*?)\]\}", SYNTHETIC_SCRAPER, re.DOTALL
    )
    expected = _expected_project_rows(
        [
            {"book_title": "T1", "price_incl_tax": "1.00", "url": "http://x/1"},
            {"book_title": "T2", "price_incl_tax": "2.00"},
            "not-a-dict",
            {"book_title": "T3", "rating": "three"},
        ],
        MAPPING,
        RESOLVED,
    )
    assert original_rows  # sanity: the stub was parsed out of the source
    assert _row_tuples(got) == _row_tuples(expected)
    # non-dict rows DROPPED, resolved-order head, then remaining record order
    assert [list(r.keys()) for r in got] == [
        ["title", "price", "url"],
        ["title", "price"],
        ["title", "rating"],
    ]


# ── 2. ambiguous anchor (teva-com shape) ────────────────────────────────────

def test_refuse_ambiguous_anchor_synthetic():
    ambiguous = SYNTHETIC_SCRAPER.replace(
        ANCHOR_LINE, ANCHOR_LINE + "\n" + ANCHOR_LINE
    )
    patched, reason = apply_schema_patch(ambiguous, MAPPING, RESOLVED)
    assert patched is None
    assert reason == "ambiguous-anchor"


def test_refuse_ambiguous_anchor_teva_real_bytes():
    if not os.path.exists(TEVA_SCRAPER):  # pragma: no cover — fixture guard
        pytest.skip("teva-com production scraper not staged locally")
    with open(TEVA_SCRAPER, encoding="utf-8") as f:
        code = f.read()
    assert len(re.findall(r"\n([ \t]*)json\.dump\(output\s*,\s*f\b", code)) > 1
    patched, reason = apply_schema_patch(code, MAPPING, RESOLVED)
    assert patched is None
    assert reason == "ambiguous-anchor"


# ── 3. missing / non-output anchor ──────────────────────────────────────────

def test_refuse_missing_anchor():
    no_dump = SYNTHETIC_SCRAPER.replace(ANCHOR_LINE, "pass")
    patched, reason = apply_schema_patch(no_dump, MAPPING, RESOLVED)
    assert patched is None
    assert reason == "no-anchor"


def test_refuse_non_output_anchor():
    non_output = SYNTHETIC_SCRAPER.replace(
        "json.dump(output, f", "json.dump(result, f"
    )
    patched, reason = apply_schema_patch(non_output, MAPPING, RESOLVED)
    assert patched is None
    assert reason == "no-anchor"


# ── 4. idempotency ──────────────────────────────────────────────────────────

def test_idempotent_same_stamp_returns_already_applied():
    patched, reason = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, RESOLVED)
    assert reason == ""
    again, reason2 = apply_schema_patch(patched, MAPPING, RESOLVED)
    assert again == patched
    assert reason2.startswith("already-applied:")


def test_bytes_mutated_under_stamp_repatches_with_one_marker():
    patched, _ = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, RESOLVED)
    mutated = patched.replace('OUTPUT_KEY = "books"', 'OUTPUT_KEY = "bookz"')
    assert mutated != patched and SCHEMA_PRUNE_MARKER in mutated
    out, reason = apply_schema_patch(mutated, MAPPING, RESOLVED)
    assert out is not None
    assert not reason.startswith("already-applied")
    assert out.count(SCHEMA_PRUNE_MARKER) == 1
    ast.parse(out)
    # the stale block was cut, then a fresh block inserted: un-mutating the
    # byte and zeroing the (file-dependent) embedded md5 restores `patched`.
    def _zero_marker_md5(s):
        return re.sub(
            rf"{re.escape(SCHEMA_PRUNE_MARKER)}[0-9a-f]{{12}}:[0-9a-f]{{32}}",
            lambda m: m.group(0)[:-32] + "0" * 32,
            s,
        )

    assert _zero_marker_md5(
        out.replace('OUTPUT_KEY = "bookz"', 'OUTPUT_KEY = "books"')
    ) == _zero_marker_md5(patched)


# ── 5. stamp is ORDER-SENSITIVE on resolved_fields (fold #1) ────────────────

def test_stamp_order_sensitive_and_exact_formula():
    rename = {"book_title": "title"}
    s_ab = schema_patch_stamp(["a", "b"], rename)
    s_ba = schema_patch_stamp(["b", "a"], rename)
    assert s_ab != s_ba
    assert s_ab == hashlib.sha1(
        repr((list(["a", "b"]), sorted(rename.items()))).encode("utf-8")
    ).hexdigest()[:12]
    assert len(s_ab) == 12


# ── 6. filter-then-prune order ──────────────────────────────────────────────

def test_prune_block_after_filter_block_before_anchor():
    patched, reason = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, RESOLVED)
    assert reason == ""
    filter_pos = patched.find("# _OUTPUT_FILTER_APPLIED")
    prune_pos = patched.find(SCHEMA_PRUNE_MARKER)
    anchor_pos = patched.find(ANCHOR_LINE)
    assert 0 <= filter_pos < prune_pos < anchor_pos


# ── 7. duplicate pre-existing marker ────────────────────────────────────────

def test_refuse_duplicate_marker():
    patched, _ = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, RESOLVED)
    doubled = patched.replace(
        SCHEMA_PRUNE_MARKER,
        SCHEMA_PRUNE_MARKER + "x\n" + SCHEMA_PRUNE_MARKER,
        1,
    )
    out, reason = apply_schema_patch(doubled, MAPPING, RESOLVED)
    assert out is None
    assert reason == "duplicate-marker"


# ── 8. no resolved schema ───────────────────────────────────────────────────

def test_refuse_no_resolved_schema():
    patched, reason = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, [])
    assert patched is None
    assert reason == "no-resolved-schema"


# ── 9. cut helper mirrors graph._cut_output_filter_blocks ───────────────────

def test_cut_removes_block_and_swallows_trailing_blank():
    patched, _ = apply_schema_patch(SYNTHETIC_SCRAPER, MAPPING, RESOLVED)
    cut = cut_schema_prune_blocks(patched)
    assert SCHEMA_PRUNE_MARKER not in cut
    assert cut == SYNTHETIC_SCRAPER  # byte-identical round-trip


def test_cut_malformed_block_keeps_lines():
    malformed = (
        SYNTHETIC_SCRAPER
        + "# _SCHEMA_PRUNE_APPLIED:abc123:def456\n"
        + "_SCHEMA_RENAME = {'a': 'b'}\n"
    )
    cut = cut_schema_prune_blocks(malformed)
    assert "_SCHEMA_RENAME = {'a': 'b'}" in cut
    assert cut.count(SCHEMA_PRUNE_MARKER) == 1  # malformed block kept intact
