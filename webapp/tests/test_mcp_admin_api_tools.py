"""W2 — MCP admin-plane endpoints 6-11: tools/ (list), tools/{id}/ (detail +
patch), deactivate/activate, tools/resync (scratch/mcp_admin_api/plan.md §3
rows 6-11, §6 row 3).

RED-first: written BEFORE the handlers/urlpatterns/mount exist (plan §7 W2).

The D3 authz-negative matrix is imported from the tokens suite and re-run
against every tools endpoint here (the guardrail IS the negatives).
"""

import json
import secrets as _secrets
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from scraper.models import McpAdminAudit, McpTool, OperatorKey

from .test_mcp_admin_api_tokens import (
    ADMIN,
    _api_token,
    _assert_authz_negatives,
    _assert_no_raws,
    _client_bearer,
)
from .test_mcp_operator_auth import _make_operator_key, _user

TOOLS_URL = f"{ADMIN}/tools/"

TEST_PAIRING_KEY = Fernet.generate_key().decode()

_STAFF_ROW_KEYS = {
    "id", "name", "operation_id", "route", "description", "is_mutating",
    "enabled_by_default", "is_active", "source", "created_at", "updated_at",
}
_SELF_ROW_KEYS = {"name", "description", "is_mutating", "enabled_by_default", "is_active"}

_TOOLS_ENDPOINTS = [
    ("get", TOOLS_URL, False, False),
    ("get", f"{ADMIN}/tools/1/", False, False),
    ("patch", f"{ADMIN}/tools/1/", True, False),
    ("post", f"{ADMIN}/tools/1/deactivate", True, False),
    ("post", f"{ADMIN}/tools/1/activate", True, False),
    ("post", f"{ADMIN}/tools/resync", True, True),
]


class _ToolsCase(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()
        self.suffix = _secrets.token_hex(4)
        # wave-87: the "staff" operator is a SUPERUSER owner — the derived
        # scope follows the owner's role, not the stored column.
        self.staff_owner = _user(
            f"tools-staff-{self.suffix}", is_staff=True, is_superuser=True
        )
        _skey, self.raw_staff = _make_operator_key(self.staff_owner, scope="staff")
        self.self_owner = _user(f"tools-self-{self.suffix}")
        _okey, self.raw_self = _make_operator_key(self.self_owner, scope="self")

    def _tool(self, name, **kw):
        kw.setdefault("description", f"CI tools suite {name}")
        kw.setdefault("route", f"ci_tools/{name}")
        return McpTool.objects.create(name=name, **kw)


# ── D3 negatives for every tools endpoint ────────────────────────────────────


class TestToolsAuthzNegatives(_ToolsCase):
    def test_matrix_all_tools_endpoints(self):
        for method, path, staff_only, resync in _TOOLS_ENDPOINTS:
            with self.subTest(f"{method.upper()} {path}"):
                _assert_authz_negatives(
                    self, method, path, staff_only=staff_only, resync=resync
                )


# ── endpoints 6-7: field sets by scope + the hidden-field oracle ────────────


class TestToolsFieldSetsAndOracle(_ToolsCase):
    def setUp(self):
        super().setUp()
        self.tool = self._tool(
            f"ci_alpha_{self.suffix}",
            operation_id=f"ciAlpha{self.suffix}",
            route=f"ci/jobs/<int:probe>/{self.suffix}",
        )
        self.secret_op = self._tool(
            f"ci_gamma_{self.suffix}",
            operation_id=f"ciSecretOp{self.suffix}",
        )

    def test_staff_row_full_field_set(self):
        resp = _client_bearer(self.raw_staff).get(TOOLS_URL)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            set(body), {"tools", "page", "page_size", "total_items", "total_pages"}
        )
        row = next(t for t in body["tools"] if t["id"] == self.tool.pk)
        self.assertEqual(set(row), _STAFF_ROW_KEYS)
        detail = _client_bearer(self.raw_staff).get(f"{TOOLS_URL}{self.tool.pk}/")
        self.assertEqual(set(detail.json()), _STAFF_ROW_KEYS)

    def test_self_row_reduced_field_set(self):
        resp = _client_bearer(self.raw_self).get(TOOLS_URL)
        self.assertEqual(resp.status_code, 200)
        row = next(
            t
            for t in resp.json()["tools"]
            if t["name"] == f"ci_alpha_{self.suffix}"
        )
        self.assertEqual(set(row), _SELF_ROW_KEYS)
        for hidden in ("id", "route", "operation_id", "source", "created_at", "updated_at"):
            self.assertNotIn(hidden, row)
        detail = _client_bearer(self.raw_self).get(f"{TOOLS_URL}{self.tool.pk}/")
        self.assertEqual(set(detail.json()), _SELF_ROW_KEYS)

    def test_self_q_matches_name_only_no_route_oracle(self):
        from urllib.parse import urlencode

        def q_get(value, raw):
            return _client_bearer(raw).get(
                f"{TOOLS_URL}?{urlencode({'q': value})}"
            ).json()

        # A route-shaped probe can never match a NAME (names are MCP-legal
        # [A-Za-z0-9_-]) — self must return EMPTY even though the route matches.
        for probe in ("jobs/<int", f"probe/{self.suffix}", f"ciSecretOp{self.suffix}"):
            with self.subTest(probe=probe):
                body = q_get(probe, self.raw_self)
                self.assertEqual(
                    body["total_items"], 0,
                    f"self q must not recover route/operation_id via {probe!r}",
                )
        # Staff DOES match through route + operation_id with the same probes.
        staff_hits = q_get("jobs/<int", self.raw_staff)
        self.assertIn(self.tool.pk, {t["id"] for t in staff_hits["tools"]})
        staff_op = q_get(f"ciSecretOp{self.suffix}", self.raw_staff)
        self.assertEqual([t["id"] for t in staff_op["tools"]], [self.secret_op.pk])

    def test_self_source_filter_422(self):
        resp = _client_bearer(self.raw_self).get(f"{TOOLS_URL}?source=partner")
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(json.loads(resp.content)["code"], "validation_failed")
        staff = _client_bearer(self.raw_staff).get(f"{TOOLS_URL}?source=partner")
        self.assertEqual(staff.status_code, 200)

    def test_staff_filters(self):
        mutating = self._tool(f"ci_mut_{self.suffix}", is_mutating=True)
        self._tool(f"ci_def_{self.suffix}", enabled_by_default=True)

        def ids(query):
            resp = _client_bearer(self.raw_staff).get(f"{TOOLS_URL}{query}")
            self.assertEqual(resp.status_code, 200)
            return {t["id"] for t in resp.json()["tools"]}

        self.assertIn(mutating.pk, ids("?is_mutating=true"))
        self.assertNotIn(mutating.pk, ids("?is_mutating=false"))
        self.assertIn(
            self._tool(f"ci_off_{self.suffix}", is_active=False).pk,
            ids("?is_active=false"),
        )
        self.assertIn(
            McpTool.objects.get(name=f"ci_def_{self.suffix}").pk,
            ids("?enabled_by_default=true"),
        )
        # q over name still works for staff.
        self.assertIn(self.tool.pk, ids(f"?q=ci_alpha_{self.suffix}"))

    def test_detail_unknown_404(self):
        for raw in (self.raw_self, self.raw_staff):
            with self.subTest(scope=raw[:8]):
                resp = _client_bearer(raw).get(f"{TOOLS_URL}{10 ** 9}/")
                self.assertEqual(resp.status_code, 404)


# ── endpoint 8: PATCH tools/{id}/ ────────────────────────────────────────────


class TestPatchTool(_ToolsCase):
    def setUp(self):
        super().setUp()
        self.tool = self._tool(
            f"ci_patchme_{self.suffix}", description="Before text."
        )
        self.other_tool = self._tool(f"ci_taken_{self.suffix}")

    def _patch(self, payload, raw=None):
        return _client_bearer(raw or self.raw_staff).patch(
            f"{TOOLS_URL}{self.tool.pk}/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_allowlist_happy_path_and_ignored_unknowns(self):
        resp = self._patch(
            {
                "name": f"ci_renamed_{self.suffix}",
                "description": "After text.",
                "is_mutating": True,
                "enabled_by_default": True,
                "rogue_key": "ignored",
            }
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body), _STAFF_ROW_KEYS)
        self.assertEqual(body["name"], f"ci_renamed_{self.suffix}")
        self.assertEqual(body["description"], "After text.")
        self.assertTrue(body["is_mutating"])
        self.assertNotIn("rogue_key", body)

        self.tool.refresh_from_db()
        self.assertTrue(self.tool.is_mutating)
        audit = McpAdminAudit.objects.get(action=McpAdminAudit.ACTION_PATCH_TOOL)
        self.assertEqual(audit.actor_id, self.staff_owner.pk)
        self.assertIn("ci_patchme_", audit.detail, "before value in detail")
        self.assertIn("ci_renamed_", audit.detail, "after value in detail")
        _assert_no_raws(self, audit.detail, "patch_tool audit detail")

    def test_name_uniqueness_and_mcp_legal_regex(self):
        taken = self._patch({"name": f"ci_taken_{self.suffix}"})
        self.assertEqual(taken.status_code, 422)
        self.assertEqual(json.loads(taken.content)["code"], "validation_failed")

        for bad in ("bad name!", "a/b", "tool.name", ""):
            with self.subTest(bad=bad):
                resp = self._patch({"name": bad})
                self.assertEqual(resp.status_code, 422)
        self.tool.refresh_from_db()
        self.assertEqual(self.tool.name, f"ci_patchme_{self.suffix}")

    def test_description_guard_refuses_hostish_strings(self):
        for hostile in (
            "See https://internal.example.com/x",
            "reach http://localhost:8000 for details",
            "DB host 10.0.4.12 (staging)",
            "talk to api.internal.svc:8443",
            "deployed at ci-app.up.railway.app",
        ):
            with self.subTest(hostile=hostile[:28]):
                resp = self._patch({"description": hostile})
                self.assertEqual(resp.status_code, 422)
                self.assertEqual(
                    json.loads(resp.content)["code"], "validation_failed"
                )
        ok = self._patch({"description": "Returns the job status and phase list."})
        self.assertEqual(ok.status_code, 200)

    def test_type_validation(self):
        for payload in (
            {"is_mutating": "yes"},
            {"enabled_by_default": 1},
            {"source": "bogus"},
            {"route": "r" * 201},
            {"operation_id": "o" * 65},
            {"name": None},
        ):
            with self.subTest(payload=payload):
                resp = self._patch(payload)
                self.assertEqual(resp.status_code, 422)
        self.tool.refresh_from_db()
        self.assertEqual(self.tool.name, f"ci_patchme_{self.suffix}")

    def test_self_scope_cannot_patch(self):
        resp = self._patch({"name": "hijack"}, raw=self.raw_self)
        self.assertEqual(resp.status_code, 403)
        self.tool.refresh_from_db()
        self.assertEqual(self.tool.name, f"ci_patchme_{self.suffix}")


# ── endpoints 9-10: deactivate / activate (the GLOBAL kill switch) ───────────


@override_settings(MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY)
class TestToolKillSwitch(_ToolsCase):
    def setUp(self):
        super().setUp()
        self.tool = self._tool(f"ci_kill_{self.suffix}")
        self.tokens = []
        for i in range(2):
            token, raw, _pk = _api_token(
                _user(f"kill-svc{i}-{self.suffix}"),
                name=f"kill token {i}",
                enabled=[self.tool],
            )
            self.tokens.append((token, raw))

    def _introspect_names(self, raw):
        from scraper.api import mcp_seam

        token = mcp_seam._introspect_token(raw)
        self.assertIsNotNone(token, "token stays active across the flip")
        return set(
            token.enabled_tools.filter(is_active=True).values_list(
                "name", flat=True
            )
        )

    def test_deactivate_excludes_tool_for_every_token_then_activate_restores(self):
        for _token, raw in self.tokens:
            self.assertIn(self.tool.name, self._introspect_names(raw))

        resp = _client_bearer(self.raw_staff).post(
            f"{TOOLS_URL}{self.tool.pk}/deactivate"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"id": self.tool.pk, "is_active": False})
        self.tool.refresh_from_db()
        self.assertFalse(self.tool.is_active)

        for _token, raw in self.tokens:
            self.assertNotIn(
                self.tool.name,
                self._introspect_names(raw),
                "GLOBAL kill — every token's introspection excludes the tool",
            )
        audit = McpAdminAudit.objects.get(action=McpAdminAudit.ACTION_DEACTIVATE_TOOL)
        self.assertEqual(audit.target, f"mcp_tool:{self.tool.name}")

        back = _client_bearer(self.raw_staff).post(
            f"{TOOLS_URL}{self.tool.pk}/activate"
        )
        self.assertEqual(back.status_code, 200)
        self.assertEqual(back.json(), {"id": self.tool.pk, "is_active": True})
        for _token, raw in self.tokens:
            self.assertIn(self.tool.name, self._introspect_names(raw))
        self.assertTrue(
            McpAdminAudit.objects.filter(
                action=McpAdminAudit.ACTION_ACTIVATE_TOOL
            ).exists()
        )

    def test_self_scope_cannot_flip_the_switch(self):
        for action in ("deactivate", "activate"):
            resp = _client_bearer(self.raw_self).post(
                f"{TOOLS_URL}{self.tool.pk}/{action}"
            )
            self.assertEqual(resp.status_code, 403, action)
        self.tool.refresh_from_db()
        self.assertTrue(self.tool.is_active)


# ── endpoint 11: POST tools/resync ───────────────────────────────────────────


class TestResync(_ToolsCase):
    def setUp(self):
        super().setUp()
        superuser = get_user_model().objects.get(username="testadmin")
        _key, self.raw_super = _make_operator_key(superuser, scope="staff")
        self.resync_url = f"{TOOLS_URL}resync"

    def test_non_superuser_staff_403_and_self_403(self):
        # wave-87: the class fixture owner is now a superuser; the
        # superuser=True resync gate is pinned here with a LOCAL
        # non-superuser staff owner (derived self → 403).
        plain_staff = _user(f"tools-plainstaff-{self.suffix}", is_staff=True)
        _pk_key, plain_raw = _make_operator_key(plain_staff, scope="staff")
        resp = _client_bearer(plain_raw).post(self.resync_url)
        self.assertEqual(resp.status_code, 403)
        resp = _client_bearer(self.raw_self).post(self.resync_url)
        self.assertEqual(resp.status_code, 403)

    def test_superuser_resync_runs_seed_and_reports_drift(self):
        from scraper import admin as scraper_admin

        seeded_name = f"ci_drift_{self.suffix}"
        with mock.patch(
            "django.core.management.call_command"
        ) as call_mock, mock.patch.object(
            scraper_admin,
            "_fetch_served_tool_names",
            return_value=({seeded_name}, ""),
        ) as fetch_mock:
            def _seed(cmd, stdout=None):
                stdout.write("created=0 updated=0 unchanged=17")

            call_mock.side_effect = _seed
            resp = _client_bearer(self.raw_super).post(self.resync_url)

        self.assertEqual(resp.status_code, 200)
        call_mock.assert_called_once()
        self.assertEqual(call_mock.call_args.args[0], "seed_mcp_tools")
        fetch_mock.assert_called_once()

        body = resp.json()
        self.assertEqual(set(body), {"seed_report", "service"})
        self.assertEqual(body["seed_report"], "created=0 updated=0 unchanged=17")
        self.assertEqual(
            set(body["service"]),
            {"checked", "note", "served_only", "db_only"},
        )
        self.assertTrue(body["service"]["checked"])
        db_active = set(
            McpTool.objects.filter(is_active=True, source="partner")
            .values_list("name", flat=True)
        )
        self.assertEqual(body["service"]["served_only"], sorted({seeded_name} - db_active))
        self.assertEqual(body["service"]["db_only"], sorted(db_active - {seeded_name}))
        self.assertTrue(
            McpAdminAudit.objects.filter(
                action=McpAdminAudit.ACTION_RESYNC_CATALOG
            ).exists()
        )

    def test_unreachable_service_never_5xx(self):
        from scraper import admin as scraper_admin

        note = "unreachable (URLError); DB-only sync"
        with mock.patch(
            "django.core.management.call_command"
        ) as call_mock, mock.patch.object(
            scraper_admin,
            "_fetch_served_tool_names",
            return_value=(None, note),
        ):
            resp = _client_bearer(self.raw_super).post(self.resync_url)

        self.assertEqual(resp.status_code, 200, "unreachable service never 5xx")
        body = resp.json()
        self.assertFalse(body["service"]["checked"])
        self.assertEqual(body["service"]["note"], note)
        self.assertEqual(body["service"]["served_only"], [])
        self.assertEqual(body["service"]["db_only"], [])
        call_mock.assert_called_once()

    def test_resync_budget_refused_429(self):
        from scraper.api import mcp_admin, ratelimit

        from .test_mcp_operator_auth import _FakeRedis

        key = OperatorKey.objects.get(
            owner=get_user_model().objects.get(username="testadmin"),
            scope="staff",
        )
        fake = _FakeRedis()
        fake.store[f"rl:mcpadmin-resync:{key.key_hash[:16]}:lock"] = "1"
        with mock.patch.object(mcp_admin, "_conn", return_value=fake), \
                mock.patch.object(ratelimit, "_conn", return_value=fake):
            resp = _client_bearer(self.raw_super).post(self.resync_url)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp["Retry-After"], "30")
        self.assertEqual(json.loads(resp.content)["code"], "rate_limited")
