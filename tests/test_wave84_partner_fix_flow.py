"""Wave 84: fix-flow on the partner surfaces (partner API + MCP catalog).

Source: USER design directive #4 (guardian ledger 12-03) + the
channel-agnosticism rule (stream B already pinned the CLASSIFIER as
``tests/test_wave79_layer1_triage.py::
test_is_fix_shaped_rerun_keys_on_request_shape`` — this file pins the
CHANNEL wiring, not the classifier).

Today the fix/rerun flow exists ONLY on the web UI (``views.job_restart``);
the 17-tool partner catalog has no fix-shaped tool and sync_api.yaml
documents ``rerun_of`` only as a lineage response field. W84 closes both:

- **Partner API** ``POST /api/v1/jobs/{job_id}/restart`` — an X-API-Key
  view that is a THIN CHANNEL ADAPTER over the REAL ``views.job_restart``
  core: it maps the JSON body onto the same request fields the web path
  consumes (prompt → notes, target_fields, schema_text, field_notes(_json),
  force_full) and delegates, so the host gate, the missing-url-list gate,
  the wave-78 Layer-0 triage stamp + Layer-1 gate, and the dispatch fire
  IDENTICALLY regardless of intake channel (directive #4 item 4).
- **MCP auto-derive** — the route + the spec ``restartJob`` operationId
  make ``derive_partner_tools()`` emit the row; the frozen snapshot grows
  17 → 18; migration 0059 gains an idempotent McpTool seed op (the W78
  one-migration drift pin governs triage_lane only — an McpTool seed op is
  additive and allowed). The app-surface ``restart_job`` EXTRA is retired:
  ``McpTool.name`` is unique=True, so a partner row of the derived name
  (``restart_job``) cannot coexist with the app extra of the same name.
- **D6 client-safe descriptions** — no internal paths, hosts, queue names,
  or topology in any partner-visible string; the "may re-project in
  seconds or rebuild — the triage lane decides; the response/job row
  carries the lane" vocabulary from directive #4 item 3.

AUTHORIZED EDITS (existing tests — per the brief): PARTNER_TOOL_NAMES-type
tuple/count/set appends ONLY — test_mcp_docs_page.PARTNER_TOOL_NAMES +
render count, test_mcp_seed.NORMATIVE_TOOLS/PARTNER_ROUTE_COUNT/"created=17"
/APP_EXTRA_NAMES, test_mcp_admin_catalog_decoupling len(snapshot). Nothing
else in existing tests changes.

RED-FIRST NOTE: written BEFORE the implementation — ``scraper.api.writers``
has no ``restart_job``, urls.py has no partner restart route, the spec has
no ``restartJob`` operationId, SNAPSHOT_PARTNER_TOOLS has 17 rows, 0059 has
no McpTool seed, and PARTNER_TOOL_NAMES is still 17. That is the point.
Imports are LAZY inside tests so RED means assertion failures, never a
collection error.

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave84_partner_fix_flow.py -q'

════════════════════════════════════════════════════════════════════════════
IMPLEMENTATION CHECKLIST (RED → GREEN — next phase makes ONLY these changes)
════════════════════════════════════════════════════════════════════════════

1. CREATE the view ``restart_job`` in webapp/scraper/api/writers.py —
   ``@api_view(["POST"])``, X-API-Key identical to cancel_job; ownership
   via ``_api_get_job`` (foreign key → 404 envelope, never 403); terminal
   gate: status not in {completed, failed, cancelled} → the WEB-path 409
   body ``{"error": "job is not in a restartable state"}``; JSON body →
   QueryDict mapping (only keys the partner SENT land on the request —
   inherited per-key fallbacks keep web semantics); then MUTATE the
   request (method POST, POST=QueryDict, user=api_user,
   X-Requested-With=XMLHttpRequest) and delegate to the REAL
   ``scraper.views.job_restart(request, job_id)``. 200 → re-read the
   created child from the response's job_id and return 202 =
   ``_job_status_payload(child)`` + parent_job + triage_lane + status_url,
   Location header to the child's status route. Non-200 (422 host gate /
   missing-url-list / 409) passes through with the web body.

2. MODIFY webapp/scraper/api/urls.py — add
   ``path("jobs/<int:job_id>/restart", writers.restart_job,
   name="api_job_restart")`` right after the cancel route (mirror
   cancel's slash-less convention).

3. MODIFY docs/specs/sync_api.yaml — add
   ``/api/v1/jobs/{job_id}/restart`` with post.operationId
   ``restartJob`` (tags [jobs], jobId param ref), inline requestBody
   schema with prompt / target_fields / schema_text / field_notes /
   field_notes_json / force_full, responses 202/400/401/403/404/409/422/
   500; description in the D6 client-safe vocabulary. Insert after the
   cancel path block.

4. MODIFY webapp/scraper/mcp_catalog.py — append the 18th
   SNAPSHOT_PARTNER_TOOLS row (name restart_job, operation_id restartJob,
   route jobs/<int:job_id>/restart, client-safe description,
   is_mutating=True, enabled_by_default=True) and REMOVE the app-surface
   ``restart_job`` entry from APP_EXTRA_TOOLS (unique(name) forces it);
   refresh the 17-row docstrings/comments.

5. MODIFY webapp/scraper/migrations/0059_scrapejob_triage_lane.py — append
   ``migrations.RunPython(seed_restart_partner_tools, noop)`` whose body
   re-runs 0056's idempotent seed over the grown snapshot (get_or_create
   by (route, operation_id); no data loss; never touches triage_lane
   model state so makemigrations --check stays clean).

6. AUTHORIZED EDITS in existing tests: webapp/tests/test_mcp_docs_page.py
   (PARTNER_TOOL_NAMES 17→18 + render count), webapp/tests/test_mcp_seed.py
   (NORMATIVE_TOOLS + PARTNER_ROUTE_COUNT + created=18 + APP_EXTRA_NAMES
   minus restart_job), webapp/tests/test_mcp_admin_catalog_decoupling.py
   (len(snapshot) 17→18).

MUST-NOT: no classifier edits (test_wave79 pins the shape-gate); no
description text carrying internal paths/hosts/queues anywhere
partner-visible; never git add scratch/.
════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone as dt_tz
from io import StringIO
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]

SPEC_PATH = os.path.join(ROOT, "docs", "specs", "sync_api.yaml")

RESTART_ROUTE = "jobs/<int:job_id>/restart"
RESTART_SPEC_PATH = "/api/v1/jobs/{job_id}/restart"

# D6 vocabulary markers that must NEVER appear in a partner-visible string
# describing the new surface (scoped to the NEW restart texts only —
# pre-existing spec prose is outside W84's authorized diff).
D6_FORBIDDEN = (
    "workspace/", "scrapers/", "webapp/", "views.py", "urls.py", "tasks.py",
    "celery", "redis", "browser_service", "browser-service", "railway",
    ".env", "/app/", "postgres", "scraper/views", "mcp_service",
    "django:8000",
)


# ───────────────────────── setup helpers ───────────────────────────────────


def _partner(db):
    from django.contrib.auth.models import User

    from scraper import models

    u = User.objects.create_user(username="_t_w84", password="x")
    raw = "pk_test_" + os.urandom(16).hex()
    models.ApiKey.objects.create(
        user=u, prefix=raw[:8], key_hash=models.ApiKey.hash_key(raw)
    )
    return u, raw


def _parent_job(user, **extra):
    from scraper import models

    kw = dict(
        url="https://w84-partner.example/products",
        user=user,
        status=models.ScrapeJob.STATUS_COMPLETED,
        input_mode="list_page",
        page_type="product",
        target_fields=["title", "price", "currency"],
        completed_at=datetime(2026, 12, 1, tzinfo=dt_tz.utc),
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _rf_post(raw, path, body):
    from django.test import RequestFactory

    rf = RequestFactory()
    return rf.post(
        path,
        data=json.dumps(body),
        content_type="application/json",
        HTTP_X_API_KEY=raw,
    )


def _view():
    from scraper.api.writers import restart_job

    return restart_job


def _seed_out():
    from django.core.management import call_command

    out = StringIO()
    call_command("seed_mcp_tools", stdout=out)
    return out.getvalue()


def _load_spec():
    import yaml

    from django.conf import settings

    with open(settings.PROJECT_ROOT / "docs" / "specs" / "sync_api.yaml",
              encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# ─────────────────── 1-4: the partner endpoint itself ──────────────────────


class TestPartnerRestartEndpoint:
    def test_partner_restart_creates_fix_shaped_child(self, db):
        u, raw = _partner(db)
        parent = _parent_job(u)
        with patch("scraper.tasks.dispatch_scrape_job") as disp:
            r = _view()(
                _rf_post(raw, f"/api/v1/jobs/{parent.id}/restart", {
                    "prompt": "Drop the currency field",
                    "target_fields": ["title", "price"],
                }),
                parent.id,
            )
        assert r.status_code == 202, r.content
        body = json.loads(r.content)
        from scraper import models

        child = models.ScrapeJob.objects.get(pk=body["job_id"])
        assert child.pk != parent.pk
        # parent/origin lineage — job_restart is the ONLY creator of it.
        assert child.parent_job_id == parent.id
        assert child.origin_job_id == parent.id
        # the fix-shaped intent rode through the SAME fields the web path
        # consumes (channel-agnostic): notes came from prompt, chips applied.
        assert child.target_fields == ["title", "price"]
        assert child.notes == "Drop the currency field"
        assert child.user_id == parent.user_id
        # dispatched exactly like the web restart (rescrape=True)
        assert disp.call_count == 1
        assert disp.call_args.args[0] == child.id
        assert disp.call_args.kwargs.get("rescrape") is True
        # the response + job row carry the lane (directive #4 item 3)
        assert body["parent_job"] == parent.id
        assert r["Location"].endswith(f"/api/v1/jobs/{child.id}")

    def test_partner_restart_409_on_non_terminal_parent(self, db):
        u, raw = _partner(db)
        from scraper import models

        parent = _parent_job(u, status=models.ScrapeJob.STATUS_RUNNING)
        before = models.ScrapeJob.objects.count()
        with patch("scraper.tasks.dispatch_scrape_job") as disp:
            r = _view()(
                _rf_post(raw, f"/api/v1/jobs/{parent.id}/restart",
                         {"prompt": "redo"}),
                parent.id,
            )
        assert r.status_code == 409
        # the SAME 409 shape the web path returns
        assert json.loads(r.content)["error"] == "job is not in a restartable state"
        assert models.ScrapeJob.objects.count() == before
        assert disp.call_count == 0

    def test_partner_restart_denies_foreign_key(self, db):
        u, raw = _partner(db)
        from django.contrib.auth.models import User

        other = User.objects.create_user(username="_t_w84o", password="x")
        parent = _parent_job(other)
        from scraper import models

        before = models.ScrapeJob.objects.count()
        r = _view()(
            _rf_post(raw, f"/api/v1/jobs/{parent.id}/restart", {"prompt": "x"}),
            parent.id,
        )
        assert r.status_code == 404  # no oracle — 404, never 403
        assert json.loads(r.content)["code"] == "not_found"
        assert models.ScrapeJob.objects.count() == before

    def test_partner_restart_hits_triage_layer(self, db, monkeypatch, tmp_path):
        """THE channel-agnostic pin: a fix-shaped rerun arriving over the
        partner API gets the SAME Layer-0 treatment as a web restart —
        triage_lane stamped on the child, the [TRIAGE] SessionLog audit row,
        and the triage_decision.json artifact. The classifier itself is
        already pinned channel-agnostic by test_wave79; this proves the
        CHANNEL wiring (the API endpoint's child rows are stamped by the
        same views.job_restart core)."""
        from django.test.utils import override_settings

        monkeypatch.setenv("RERUN_TRIAGE", "on")
        u, raw = _partner(db)
        parent = _parent_job(
            u,
            field_mapping={"resolved_fields": ["title", "price", "currency"]},
            fields_unavailable=[],
        )
        from scraper import tasks as tasks_mod

        slug = tasks_mod._generate_slug(parent.url)
        with override_settings(PROJECT_ROOT=str(tmp_path)), \
                patch("scraper.tasks.dispatch_scrape_job"):
            r = _view()(
                _rf_post(raw, f"/api/v1/jobs/{parent.id}/restart", {
                    "prompt": "Drop the currency field",
                    "target_fields": ["title", "price"],
                }),
                parent.id,
            )
        assert r.status_code == 202, r.content
        from scraper.models import ScrapeJob, SessionLog

        child = ScrapeJob.objects.get(parent_job=parent)
        # Layer-0 stamp — drop of an already-resolved chip → lane 1_project
        assert child.triage_lane == "1_project"
        audit = SessionLog.objects.filter(job=child, agent="triage")
        assert audit.filter(
            content__contains="[TRIAGE] layer=0 lane=1_project"
        ).exists()
        # the decision artifact landed in the workspace copy
        assert (tmp_path / "workspace" / slug / "triage_decision.json").exists()


# ──────────────── 5-9: MCP catalog + spec + migration + docs ───────────────


class TestPartnerCatalogDerivation:
    def test_derive_partner_tools_includes_restart(self, db):
        from scraper.mcp_catalog import derive_partner_tools

        result = derive_partner_tools()
        rows = [r for r in result["rows"] if r["operation_id"] == "restartJob"]
        assert len(rows) == 1
        row = rows[0]
        assert row["name"] == "restart_job"
        assert row["route"] == RESTART_ROUTE
        assert row["method"] == "POST"
        # no silent drift in either direction
        assert result["drift"]["spec_operations_without_route"] == []
        assert result["drift"]["routes_without_rows"] == []

    def test_snapshot_updated_and_drift_pin_passes(self, db):
        from scraper.mcp_catalog import (
            SNAPSHOT_PARTNER_TOOLS,
            derive_partner_tools,
        )

        restart_rows = [
            r for r in SNAPSHOT_PARTNER_TOOLS if r["name"] == "restart_job"
        ]
        assert len(restart_rows) == 1
        row = restart_rows[0]
        assert (row["operation_id"], row["route"]) == (
            "restartJob", RESTART_ROUTE
        )
        assert row["is_mutating"] is True
        assert row["enabled_by_default"] is True
        # the frozen snapshot still equals the live derivation (identity)
        derived = {
            (r["name"], r["operation_id"], r["route"])
            for r in derive_partner_tools()["rows"]
        }
        snapshot = {
            (r["name"], r["operation_id"], r["route"])
            for r in SNAPSHOT_PARTNER_TOOLS
        }
        assert derived == snapshot
        assert len(SNAPSHOT_PARTNER_TOOLS) == 18

        # AUTHORIZED EDIT pin — the docs-page tuple carries the name (17→18)
        from tests.test_mcp_docs_page import PARTNER_TOOL_NAMES

        assert "restart_job" in PARTNER_TOOL_NAMES
        assert len(PARTNER_TOOL_NAMES) == 18

        # the retired app-surface duplicate cannot collide with the partner
        # row (McpTool.name is unique) — seeding extras stays clean.
        _seed_out()
        from django.core.management import call_command

        from scraper.models import McpTool

        call_command("seed_mcp_tools", stdout=StringIO(), extras=True)
        assert (
            McpTool.objects.filter(name="restart_job", source="partner").count()
            == 1
        )
        app_names = set(
            McpTool.objects.filter(source="app").values_list("name", flat=True)
        )
        assert "restart_job" not in app_names

    def test_migration_0059_seeds_restart_tool(self, db):
        import importlib

        from django.apps import apps as global_apps

        from scraper.models import McpTool

        # The fresh test DB ran the migrations — the appended 0059 seed op
        # must have created the row (migrating a fresh DB seeds it).
        rows = McpTool.objects.filter(name="restart_job", source="partner")
        assert rows.count() == 1
        seeded = rows.get()
        assert seeded.operation_id == "restartJob"
        assert seeded.route == RESTART_ROUTE
        assert seeded.enabled_by_default is True

        # the seed op is exposed + idempotent: re-running adds nothing.
        mod = importlib.import_module(
            "scraper.migrations.0059_scrapejob_triage_lane"
        )
        seed = getattr(mod, "seed_restart_partner_tools", None)
        assert seed is not None
        seed(global_apps, None)
        assert rows.count() == 1

    def test_openapi_spec_has_restartjob_operationid(self, db):
        doc = _load_spec()
        path_item = doc["paths"][RESTART_SPEC_PATH]
        op = path_item["post"]
        assert op["operationId"] == "restartJob"
        assert "jobs" in (op.get("tags") or [])
        props = op["requestBody"]["content"]["application/json"]["schema"][
            "properties"
        ]
        for key in (
            "prompt", "target_fields", "schema_text", "field_notes",
            "field_notes_json", "force_full",
        ):
            assert key in props, key
        for status in ("202", "401", "404", "409", "422"):
            assert status in op["responses"], status

    def test_docs_description_is_client_safe(self, db):
        from scraper.mcp_catalog import SNAPSHOT_PARTNER_TOOLS

        doc = _load_spec()
        op = doc["paths"][RESTART_SPEC_PATH]["post"]
        texts = [
            next(
                r["description"]
                for r in SNAPSHOT_PARTNER_TOOLS
                if r["name"] == "restart_job"
            ),
            op.get("summary") or "",
            op.get("description") or "",
        ]
        for text in texts:
            lowered = text.lower()
            for marker in D6_FORBIDDEN:
                assert marker.lower() not in lowered, (marker, text)
        # directive #4 item 3 vocabulary — the lane decides, the response
        # and the job row carry it.
        joined = " ".join(texts).lower()
        assert "re-project" in joined or "reproject" in joined
        assert "lane" in joined


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
