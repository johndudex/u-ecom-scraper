"""W2 — MCP admin-plane endpoints 12-13: usage/ and audit/
(scratch/mcp_admin_api/plan.md §3 rows 12-13, §6 row 4).

RED-first: written BEFORE the handlers/urlpatterns/mount exist (plan §7 W2).

The D3 authz-negative matrix is imported from the tokens suite and re-run
against both endpoints here.
"""

import json
import secrets as _secrets

from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from scraper.models import McpAdminAudit, McpToolCall

from .test_mcp_admin_api_tokens import (
    ADMIN,
    TOKENS_URL,
    _api_token,
    _assert_authz_negatives,
    _assert_no_raws,
    _client_bearer,
)
from .test_mcp_operator_auth import _make_operator_key, _user

USAGE_URL = f"{ADMIN}/usage/"
AUDIT_URL = f"{ADMIN}/audit/"

TEST_PAIRING_KEY = Fernet.generate_key().decode()

_CALL_KEYS = {
    "created_at", "token_id", "token_prefix", "tool", "ok", "error_class",
    "latency_ms", "call_id",
}
_AUDIT_ROW_KEYS = {
    "created_at", "actor", "operator_prefix", "action", "target", "detail",
}


class _UsageAuditCase(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()
        self.suffix = _secrets.token_hex(4)
        # wave-87: the "staff" operator is a SUPERUSER owner — the derived
        # scope follows the owner's role, not the stored column.
        self.staff_owner = _user(
            f"ua-staff-{self.suffix}", is_staff=True, is_superuser=True
        )
        _skey, self.raw_staff = _make_operator_key(self.staff_owner, scope="staff")
        self.self_owner = _user(f"ua-self-{self.suffix}")
        _okey, self.raw_self = _make_operator_key(self.self_owner, scope="self")

        self.token_own, _raw, _pk = _api_token(
            self.self_owner, name=f"own usage {self.suffix}"
        )
        McpToolCall.objects.create(
            token=self.token_own, tool="ci_tool_a", ok=True,
            latency_ms=12, call_id="call-1",
        )
        McpToolCall.objects.create(
            token=self.token_own, tool="ci_tool_a", ok=False,
            error_class="tool_error", latency_ms=55, call_id="call-12",
        )
        McpToolCall.objects.create(
            token=self.token_own, tool="__list__", ok=True,
            latency_ms=3, call_id="call-2",
        )
        self.other = _user(f"ua-other-{self.suffix}")
        self.token_other, _raw2, _pk2 = _api_token(
            self.other, name=f"other usage {self.suffix}"
        )
        McpToolCall.objects.create(
            token=self.token_other, tool="ci_tool_b", ok=True,
            latency_ms=8, call_id="call-3",
        )


# ── D3 negatives ─────────────────────────────────────────────────────────────


class TestUsageAuditAuthzNegatives(_UsageAuditCase):
    def test_matrix(self):
        _assert_authz_negatives(self, "get", USAGE_URL)
        _assert_authz_negatives(self, "get", AUDIT_URL, staff_only=True)


# ── endpoint 12: GET usage/ ──────────────────────────────────────────────────


class TestUsageListing(_UsageAuditCase):
    def test_self_sees_own_tokens_only_staff_sees_all(self):
        self_resp = _client_bearer(self.raw_self).get(f"{USAGE_URL}?include_pings=true")
        self.assertEqual(self_resp.status_code, 200)
        body = self_resp.json()
        self.assertEqual(
            set(body), {"calls", "page", "page_size", "total_items", "total_pages"}
        )
        self.assertEqual(body["total_items"], 3)
        self.assertEqual({c["token_id"] for c in body["calls"]}, {self.token_own.pk})
        _assert_no_raws(self, self_resp.content.decode(), "self usage list")

        staff_body = _client_bearer(self.raw_staff).get(f"{USAGE_URL}?include_pings=true").json()
        self.assertEqual(staff_body["total_items"], 4)
        self.assertEqual(
            {c["token_id"] for c in staff_body["calls"]},
            {self.token_own.pk, self.token_other.pk},
        )

    def test_self_foreign_token_id_empty_page(self):
        resp = _client_bearer(self.raw_self).get(
            f"{USAGE_URL}?token_id={self.token_other.pk}"
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["calls"], [], "NEVER rows for a foreign token")
        self.assertEqual(body["total_items"], 0)
        self.assertEqual(body["page"], 1)
        # The staff scope DOES see the same token_id.
        staff = _client_bearer(self.raw_staff).get(
            f"{USAGE_URL}?token_id={self.token_other.pk}"
        ).json()
        self.assertEqual(staff["total_items"], 1)

    def test_filters_ok_tool_error_class_token_call_id_exact(self):
        def rows(query, raw=None):
            resp = _client_bearer(raw or self.raw_self).get(f"{USAGE_URL}{query}")
            self.assertEqual(resp.status_code, 200, query)
            return resp.json()

        self.assertEqual(rows("?ok=false")["total_items"], 1)
        self.assertEqual(rows("?ok=true&include_pings=true")["total_items"], 2)
        self.assertEqual(
            [c["call_id"] for c in rows("?ok=false")["calls"]], ["call-12"]
        )
        self.assertEqual(rows("?tool=ci_tool_a")["total_items"], 2)
        self.assertEqual(rows("?tool=__list__")["total_items"], 1, "__list__ first-class")
        self.assertEqual(rows("?error_class=tool_error")["total_items"], 1)
        self.assertEqual(
            rows(f"?token_id={self.token_own.pk}&include_pings=true")["total_items"], 3
        )
        # call_id is EXACT: "call-1" must not match "call-12".
        exact = rows("?call_id=call-1")
        self.assertEqual(exact["total_items"], 1)
        self.assertEqual([c["call_id"] for c in exact["calls"]], ["call-1"])

    def test_row_field_set_closed(self):
        body = _client_bearer(self.raw_self).get(USAGE_URL).json()
        for call in body["calls"]:
            self.assertEqual(set(call), _CALL_KEYS)
        own = next(c for c in body["calls"] if c["call_id"] == "call-1")
        self.assertEqual(own["token_prefix"], self.token_own.prefix)
        self.assertEqual(own["tool"], "ci_tool_a")
        self.assertTrue(own["ok"])
        self.assertEqual(own["latency_ms"], 12)

    def test_pagination_bounds(self):
        sized = _client_bearer(self.raw_self).get(f"{USAGE_URL}?page_size=2&include_pings=true").json()
        self.assertEqual(sized["total_items"], 3)
        self.assertEqual(sized["total_pages"], 2)
        self.assertEqual(len(sized["calls"]), 2)
        page2 = _client_bearer(self.raw_self).get(f"{USAGE_URL}?page_size=2&page=2&include_pings=true")
        self.assertEqual(page2.status_code, 200)
        self.assertEqual(len(page2.json()["calls"]), 1)

        over = _client_bearer(self.raw_self).get(f"{USAGE_URL}?page=99")
        self.assertEqual(over.status_code, 422)
        self.assertEqual(json.loads(over.content)["code"], "invalid_page")
        bad_size = _client_bearer(self.raw_self).get(f"{USAGE_URL}?page_size=101")
        self.assertEqual(bad_size.status_code, 422)
        self.assertEqual(
            json.loads(bad_size.content)["code"], "invalid_page_size"
        )

    def test_no_write_routes_405(self):
        client = _client_bearer(self.raw_staff)
        for method in ("post", "put", "delete", "patch"):
            resp = getattr(client, method)(
                USAGE_URL,
                data=json.dumps({"calls": []}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 405, method.upper())


# ── endpoint 13: GET audit/ ──────────────────────────────────────────────────


@override_settings(MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY)
class TestAuditListing(_UsageAuditCase):
    def _mint_and_revoke(self):
        client = _client_bearer(self.raw_self)
        minted = client.post(
            TOKENS_URL,
            data=json.dumps({"name": f"audited {self.suffix}"}),
            content_type="application/json",
        )
        self.assertEqual(minted.status_code, 201)
        token_id = minted.json()["id"]
        revoked = client.post(f"{TOKENS_URL}{token_id}/revoke")
        self.assertEqual(revoked.status_code, 200)
        return token_id

    def test_staff_sees_rows_self_403(self):
        self._mint_and_revoke()
        resp = _client_bearer(self.raw_staff).get(AUDIT_URL)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            set(body),
            {"audit_rows", "page", "page_size", "total_items", "total_pages"},
        )
        actions = {r["action"] for r in body["audit_rows"]}
        self.assertIn("mint_token", actions)
        self.assertIn("revoke_token", actions)

        refused = _client_bearer(self.raw_self).get(AUDIT_URL)
        self.assertEqual(refused.status_code, 403)

    def test_row_field_set_actor_and_filters(self):
        self._mint_and_revoke()
        body = _client_bearer(self.raw_staff).get(AUDIT_URL).json()
        self.assertGreaterEqual(body["total_items"], 2)
        for row in body["audit_rows"]:
            self.assertEqual(set(row), _AUDIT_ROW_KEYS)
            self.assertIsInstance(row["actor"], int)
        mint_rows = _client_bearer(self.raw_staff).get(
            f"{AUDIT_URL}?action=mint_token"
        ).json()
        self.assertTrue(mint_rows["audit_rows"])
        self.assertEqual(
            {r["action"] for r in mint_rows["audit_rows"]}, {"mint_token"}
        )
        by_actor = _client_bearer(self.raw_staff).get(
            f"{AUDIT_URL}?actor={self.self_owner.pk}"
        ).json()
        self.assertTrue(by_actor["audit_rows"])
        self.assertEqual(
            {r["actor"] for r in by_actor["audit_rows"]}, {self.self_owner.pk}
        )
        _assert_no_raws(self, json.dumps(body), "audit listing")

    def test_immutable_surface_no_writes(self):
        client = _client_bearer(self.raw_staff)
        for method in ("post", "put", "delete", "patch"):
            resp = getattr(client, method)(
                AUDIT_URL,
                data=json.dumps({"action": "mint_token"}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 405, method.upper())

    def test_reads_never_audited(self):
        before = McpAdminAudit.objects.count()
        for _ in range(2):
            resp = _client_bearer(self.raw_staff).get(AUDIT_URL)
            self.assertEqual(resp.status_code, 200)
            _client_bearer(self.raw_staff).get(USAGE_URL)
        self.assertEqual(
            McpAdminAudit.objects.count(), before, "reads leave no audit row"
        )
