"""Wave 77 (G2): job_restart must read the posted ``field_notes_json``.

The rerun form POSTS the dashboard's edited per-field notes
(``field_notes_json``, intake.html:2366 — appended whenever the chip-notes
object is non-empty), but ``job_restart`` ignores the key and copies the OLD
row's dict (views.py:826 ``field_notes=job.field_notes or {}``) — the user's
note edits silently vanish on every re-run.

Fix pinned here (plan §4 + amendment A12 — MERGE, not wholesale replace):

- posted ``field_notes_json`` WINS over the old row's dict (the plan body's
  replace shape), BUT when ``schema_text`` is also posted, its extracted
  per-field descriptions (``src.schema_validation.extract_field_notes``) form
  the BASE and the posted notes merge OVER them — the exact merge
  ``intake_create_job`` applies (views.py:3732-3740): schema descriptions
  first, ``_clean_field_notes(field_notes_json)`` updated on top.
- no ``field_notes_json`` key → the old row's dict, byte-compat (the legacy
  job_detail button posts nothing; pinned by test_wave27b's
  ``test_restart_copies_field_notes`` and re-pinned here for the AJAX path).
- explicit blank post → ``{}`` (``_clean_field_notes("")`` semantics — the
  user cleared their note edits). With a schema ALSO posted, the blank form
  post leaves the schema's own descriptions intact — intake's ``if
  _form_notes:`` guard (views.py:3738-3740), mirrored verbatim.

RED-FIRST NOTE: this file is written BEFORE the implementation. The
posted/merged/blank cases fail today because job_restart never reads the
key; the no-key byte-compat cases pass today AND must keep passing (they are
the guard rails around the fix).

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave77_restart_field_notes.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes)
════════════════════════════════════════════════════════════════════════════

1. MODIFY webapp/scraper/views.py ``job_restart`` ONLY — replace line ~826

       field_notes=job.field_notes or {},

   with

       field_notes=_restart_field_notes(request, job),

2. ADD one helper next to ``_clean_field_notes`` (views.py ~3391)::

       # [wave-77] The rerun form posts field_notes_json (intake.html:2366);
       # posted chip notes WIN over the old row's dict. When schema_text is
       # also posted, its extracted descriptions are the BASE and the posted
       # notes merge over them — the same merge intake_create_job applies
       # (views.py:3732-3740). No key → the old row's dict, byte-compat.
       def _restart_field_notes(request, job) -> dict:
           if "field_notes_json" not in request.POST:
               return job.field_notes or {}
           from src.schema_validation import extract_field_notes

           notes: dict = {}
           schema_text = (request.POST.get("schema_text") or "").strip()
           if schema_text:
               notes = extract_field_notes(schema_text)
           form_notes = _clean_field_notes(request.POST.get("field_notes_json"))
           if form_notes:
               notes.update(form_notes)
           return notes

MUST-NOT: no model/migration changes; ``job_update`` and ``intake_create_job``
paths untouched; the notes-REPLACE semantics at views.py:830-832 stay as
today (G5 — kept per plan §11); the AJAX/redirect contracts untouched.
════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from django.test import Client  # noqa: E402
from django.urls import reverse  # noqa: E402

from scraper import models  # noqa: E402

SCHEMA_WITH_DESCRIPTIONS = json.dumps({
    "fields": [
        {"name": "price", "description": "base price description"},
        {"name": "title", "description": "product title description"},
    ]
})


@pytest.fixture
def alice(db):
    return User.objects.create_user("w77alice", password="x")


def _client(who):
    c = Client()
    c.force_login(who)
    return c


def _completed_job(alice, **extra):
    kw = dict(
        url="https://w77.example/p/1",
        user=alice,
        status=models.ScrapeJob.STATUS_COMPLETED,
        # list_page keeps the restart url-list gate clear (wave-40 T5).
        input_mode="list_page",
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _restart(client, job, data):
    """AJAX restart (the intake rerun box's contract) → the new job id."""
    with patch("scraper.tasks.dispatch_scrape_job"):
        res = client.post(
            reverse("job_restart", args=[job.id]),
            data,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
    assert res.status_code == 200, res.content
    return res.json()["job_id"]


class TestRestartFieldNotes:
    def test_restart_reads_posted_field_notes_json(self, alice):
        """The core fix: posted chip notes WIN over the old row's dict — the
        old row's OTHER entries do not ride along (the form posts the full
        edited notes object)."""
        old = _completed_job(
            alice,
            url="https://w77a.example/p/1",
            field_notes={"price": "old note", "title": "title note"},
        )

        new_id = _restart(
            _client(alice), old, {"field_notes_json": json.dumps({"price": "keep £"})}
        )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == {"price": "keep £"}, (
            "posted field_notes_json must replace the old row's notes"
        )

    def test_restart_posted_notes_merge_over_schema_text_descriptions(
        self, alice
    ):
        """A12 (B-F10): when schema_text is also posted, its extracted
        descriptions are the base and the posted notes merge OVER them —
        the intake_create_job merge (views.py:3732-3740), not a wholesale
        replace that would drop the schema's own descriptions."""
        old = _completed_job(
            alice,
            url="https://w77b.example/p/1",
            field_notes={"price": "stale old note"},
        )

        new_id = _restart(
            _client(alice),
            old,
            {
                "field_notes_json": json.dumps({"price": "keep £"}),
                "schema_text": SCHEMA_WITH_DESCRIPTIONS,
            },
        )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == {
            "price": "keep £",  # posted note wins per-key
            "title": "product title description",  # schema description kept
        }, "posted notes merge OVER schema-extracted descriptions"

    def test_restart_without_post_keeps_prior_field_notes(self, alice):
        """Byte-compat: no field_notes_json key → the old row's dict, exactly
        (the legacy job_detail button and the intake form with an empty
        notes object both post nothing)."""
        prior = {"price": "in cents", "title": "verbatim title note"}
        old = _completed_job(
            alice, url="https://w77c.example/p/1", field_notes=dict(prior)
        )

        new_id = _restart(_client(alice), old, {})
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == prior

    def test_restart_schema_text_alone_keeps_prior_field_notes(self, alice):
        """Byte-compat corollary: schema_text posted WITHOUT a
        field_notes_json key does NOT rewrite field_notes — "no key → old
        row's dict" is unconditional (today's behavior for this combo is the
        old row's dict, and the brief pins byte-compat)."""
        prior = {"price": "in cents"}
        old = _completed_job(
            alice, url="https://w77d.example/p/1", field_notes=dict(prior)
        )

        new_id = _restart(
            _client(alice), old, {"schema_text": SCHEMA_WITH_DESCRIPTIONS}
        )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == prior, (
            "the schema-merge arm activates only when field_notes_json is "
            "posted (no-key path stays byte-compat)"
        )

    def test_restart_blank_post_clears_notes_edits(self, alice):
        """Explicit blank post → {} (_clean_field_notes("") semantics): the
        user cleared their chip-note edits, and nothing else contributes."""
        old = _completed_job(
            alice,
            url="https://w77e.example/p/1",
            field_notes={"price": "old note"},
        )

        new_id = _restart(_client(alice), old, {"field_notes_json": ""})
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == {}

    def test_restart_blank_post_with_schema_keeps_schema_descriptions(
        self, alice
    ):
        """Intake mirror for the blank+schema combo: intake's ``if
        _form_notes:`` guard (views.py:3738-3740) leaves the schema's own
        descriptions intact when the form notes are empty — the schema's
        descriptions are contract data, not editable chip notes."""
        old = _completed_job(
            alice,
            url="https://w77f.example/p/1",
            field_notes={"price": "old note"},
        )

        new_id = _restart(
            _client(alice),
            old,
            {"field_notes_json": "", "schema_text": SCHEMA_WITH_DESCRIPTIONS},
        )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == {
            "price": "base price description",
            "title": "product title description",
        }, "blank form notes keep the schema-extracted base (intake mirror)"


class TestRestartStripsBannedAbort:
    """[wave-93 round-2 R-N6] the ``banned_abort`` partial-harvest flag is
    RUN-SCOPED evidence about the PREVIOUS run — the carry-over must strip
    it, or a fresh rerun displays the previous run's partial-harvest flag
    before it has done anything."""

    def test_carry_strips_banned_abort_keeps_the_rest(self, alice):
        """field_notes with banned_abort + other keys → the carried dict
        lacks banned_abort and keeps the others."""
        prior = {
            "price": "in cents",
            "title": "verbatim title note",
            "banned_abort": {
                "consecutive_bans": 5,
                "last_url": "https://w77g.example/p/9",
                "last_status": 403,
                "rows_banked": 3,
            },
        }
        old = _completed_job(
            alice, url="https://w77g.example/p/1", field_notes=dict(prior)
        )

        new_id = _restart(_client(alice), old, {})
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == {
            "price": "in cents",
            "title": "verbatim title note",
        }, "the run-scoped banned_abort flag must not ride a rerun"
        assert "banned_abort" not in new.field_notes

    def test_posted_notes_carry_no_banned_abort(self, alice):
        """The posted-notes path never reads the old row's dict — a rerun
        with fresh chip notes starts with no banned_abort key at all."""
        old = _completed_job(
            alice,
            url="https://w77h.example/p/1",
            field_notes={
                "price": "old",
                "banned_abort": {"consecutive_bans": 5, "rows_banked": 3},
            },
        )

        new_id = _restart(
            _client(alice), old, {"field_notes_json": json.dumps({"price": "new"})}
        )
        new = models.ScrapeJob.objects.get(pk=new_id)

        assert new.field_notes == {"price": "new"}
        assert "banned_abort" not in new.field_notes


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
