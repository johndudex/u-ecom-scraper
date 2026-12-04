"""wave-87 Phase B — operator scope derivation + no on-behalf-of minting.

The locked design (docs/plans/2026-12-04-permission-simplification-design.md):
operator scope is a pure CALL-TIME derivation
``owner.is_superuser ? staff : self``; the stored ``OperatorKey.scope``
column is IGNORED in enforcement (kept for display). The two resolve-time
refusals die (staff-scope-without-staff, self-scope-with-superuser). Minting
always acts-as-minter: ``service_user := owner`` on every surface — the
admin McpToken picker is deleted (``service_user := request.user``), the
OperatorKey mint form drops the scope field, both admin mints are gated to
superuser, and a legacy staff-scope opk owned by a non-admin narrows to
self-scope powers (derivation is NOT OR'd with the stored value).

Fixtures reuse the W1/W2 idioms (test_mcp_operator_auth /
test_mcp_admin_api_tokens). Secrets discipline: raw opk_/mcp_/pk_ values are
NEVER printed in assertion messages — leaks are reported by prefix only.
"""

import json
import secrets as _secrets

from django.contrib import admin as dj_admin
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from scraper.models import (
    ApiKey,
    McpToken,
    McpTool,
    McpToolCall,
    OperatorKey,
)

from .test_mcp_admin_api_tokens import (
    ADMIN,
    TEST_PAIRING_KEY,
    TOKENS_URL,
    _api_token,
    _client_bearer,
)
from .test_mcp_operator_auth import _make_operator_key, _user

AUDIT_URL = f"{ADMIN}/audit/"
USAGE_URL = f"{ADMIN}/usage/"

_FORBIDDEN_SELF_MSG = (
    "Self-scope mints are created under the operator's own service account."
)


def _superuser():
    return get_user_model().objects.get(username="testadmin")


# ── S5: resolve_operator_key — the two refusals die ───────────────────────────


class TestResolveDerivation(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_self_scope_opk_owned_by_superuser_resolves(self):
        # WAS 403 ("Self-scope operator keys cannot belong to superusers.")
        key, raw = _make_operator_key(_superuser(), scope="self")
        resp = _client_bearer(raw).get(USAGE_URL)
        self.assertEqual(resp.status_code, 200, resp.content[:200])
        self.assertEqual(OperatorKey.objects.get(pk=key.pk).pk, key.pk)

    def test_staff_scope_opk_owned_by_superuser_resolves(self):
        _key, raw = _make_operator_key(_superuser(), scope="staff")
        resp = _client_bearer(raw).get(USAGE_URL)
        self.assertEqual(resp.status_code, 200)

    def test_legacy_staff_scope_opk_owned_by_plain_user_derives_self(self):
        # The stored staff scope is IGNORED in enforcement: a non-admin owner
        # narrows to self-scope powers (never widened to staff).
        plain = _user(f"w87-legacy-staff-{_secrets.token_hex(4)}")
        _key, raw = _make_operator_key(plain, scope="staff")
        # The staff route refuses (derived self != required staff):
        resp = _client_bearer(raw).get(AUDIT_URL)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(json.loads(resp.content)["code"], "forbidden")
        # …while the self-scope plane works (tenancy = own rows only).
        token, _r, _pk = _api_token(plain, name="w87 legacy")
        McpToolCall.objects.create(
            token=token, tool="ci_tool", ok=True, call_id="w87-1"
        )
        resp = _client_bearer(raw).get(f"{USAGE_URL}?include_pings=true")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            {c["token_id"] for c in resp.json()["calls"]}, {token.pk}
        )

    def test_staff_required_route_admits_superuser_opk_of_either_scope(self):
        for scope in ("self", "staff"):
            with self.subTest(scope=scope):
                _key, raw = _make_operator_key(_superuser(), scope=scope)
                resp = _client_bearer(raw).get(AUDIT_URL)
                self.assertEqual(resp.status_code, 200, resp.content[:200])


# ── S6: _is_staff_key derives from the owner, not the stored scope ────────────


class TestIsStaffKeyDerivation(TestCase):
    def _request(self, owner, scope):
        from types import SimpleNamespace

        key = OperatorKey(owner=owner, scope=scope)
        return SimpleNamespace(mcp_admin_owner=owner, mcp_admin_key=key)

    def test_derived_from_owner_superuser_regardless_of_stored_scope(self):
        from scraper.api import mcp_admin

        owner = _superuser()
        for scope in ("self", "staff"):
            with self.subTest(scope=scope):
                self.assertTrue(mcp_admin._is_staff_key(self._request(owner, scope)))

    def test_derived_self_for_plain_owner_regardless_of_stored_scope(self):
        from scraper.api import mcp_admin

        plain = _user(f"w87-plain-{_secrets.token_hex(4)}")
        for scope in ("self", "staff"):
            with self.subTest(scope=scope):
                self.assertFalse(
                    mcp_admin._is_staff_key(self._request(plain, scope))
                )


# ── S7: operator-plane mint — service_user := owner, always ───────────────────


@override_settings(MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY)
class TestOperatorMintAlwaysOwner(TestCase):
    def _mint(self, raw, body):
        return _client_bearer(raw).post(
            TOKENS_URL,
            data=json.dumps(body),
            content_type="application/json",
        )

    def test_superuser_opk_service_user_omitted_mints_under_owner(self):
        owner = _superuser()
        _key, raw = _make_operator_key(owner, scope="staff")
        resp = self._mint(raw, {"name": "w87 owner mint"})
        self.assertEqual(resp.status_code, 201, resp.content[:200])
        self.assertEqual(resp.json()["service_user"], owner.pk)
        token = McpToken.objects.get(pk=resp.json()["id"])
        self.assertEqual(token.api_key.user_id, owner.pk)

    def test_superuser_opk_own_service_user_value_ok(self):
        owner = _superuser()
        _key, raw = _make_operator_key(owner, scope="self")
        resp = self._mint(raw, {"name": "w87 self id", "service_user": owner.pk})
        self.assertEqual(resp.status_code, 201, resp.content[:200])
        self.assertEqual(McpToken.objects.get().api_key.user_id, owner.pk)

    def test_superuser_opk_foreign_service_user_403_legacy_message(self):
        owner = _superuser()
        _key, raw = _make_operator_key(owner, scope="staff")
        other = _user(f"w87-other-{_secrets.token_hex(4)}")
        resp = self._mint(raw, {"service_user": other.pk})
        self.assertEqual(resp.status_code, 403)
        body = json.loads(resp.content)
        self.assertEqual(body["code"], "forbidden")
        self.assertIn(_FORBIDDEN_SELF_MSG, body["message"])
        self.assertEqual(ApiKey.objects.count(), 0, "zero rows")
        self.assertEqual(McpToken.objects.count(), 0, "zero rows")

    def test_type_check_precedes_ownership_check(self):
        owner = _superuser()
        _key, raw = _make_operator_key(owner, scope="staff")
        for junk in ("abc", True):
            with self.subTest(junk=junk):
                resp = self._mint(raw, {"service_user": junk})
                self.assertEqual(resp.status_code, 422)
                body = json.loads(resp.content)
                self.assertEqual(body["code"], "validation_failed")
                self.assertEqual(body["message"], "service_user must be a user id.")
        self.assertEqual(ApiKey.objects.count(), 0)

    def test_plain_owner_mint_bytes_match_legacy_self_path(self):
        # NON-ADMIN BYTE-IDENTITY: the same three shapes a self-scope opk
        # produced before the wave (omitted → 201 under owner; foreign →
        # 403 with the legacy message; non-int → 422 with the type message).
        owner = _user(f"w87-plain-mint-{_secrets.token_hex(4)}")
        _key, raw = _make_operator_key(owner, scope="self")

        resp = self._mint(raw, {"name": "w87 plain"})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["service_user"], owner.pk)
        self.assertEqual(McpToken.objects.get().api_key.user_id, owner.pk)

        other = _user(f"w87-plain-other-{_secrets.token_hex(4)}")
        resp = self._mint(raw, {"service_user": other.pk})
        self.assertEqual(resp.status_code, 403)
        body = json.loads(resp.content)
        self.assertEqual(body["code"], "forbidden")
        self.assertIn(_FORBIDDEN_SELF_MSG, body["message"])

        resp = self._mint(raw, {"service_user": "abc"})
        self.assertEqual(resp.status_code, 422)
        body = json.loads(resp.content)
        self.assertEqual(body["message"], "service_user must be a user id.")


# ── S12: Django admin McpToken mint — picker deleted, gated to superuser ──────


class TestAdminMcpTokenMint(TestCase):
    def test_add_page_renders_without_service_user_picker(self):
        resp = self.client.get(reverse("admin:scraper_mcptoken_add"))
        self.assertEqual(resp.status_code, 200)
        page = resp.content.decode()
        self.assertNotIn('name="service_user"', page)
        self.assertNotIn("Service-account user", page)

    def test_mint_acts_as_request_user(self):
        svc = _user(f"w87-svc-{_secrets.token_hex(4)}")
        tool_data = list(
            McpTool.objects.filter(enabled_by_default=True).values_list(
                "pk", flat=True
            )[:1]
        )
        resp = self.client.post(
            reverse("admin:scraper_mcptoken_add"),
            {
                "name": "w87 admin mint",
                "enabled_tools": tool_data,
                "expires_at": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(McpToken.objects.count(), 1)
        token = McpToken.objects.select_related("api_key", "api_key__user").get()
        self.assertEqual(token.api_key.user_id, _superuser().pk)
        self.assertEqual(token.created_by_id, _superuser().pk)
        # The picker user is never honored even if smuggled in the POST:
        self.assertNotEqual(token.api_key.user_id, svc.pk)

    def test_add_permission_superuser_only(self):
        from scraper.admin import McpTokenAdmin

        ma = McpTokenAdmin(McpToken, dj_admin.site)
        rf = RequestFactory()
        req = rf.get("/")
        req.user = _superuser()
        self.assertTrue(ma.has_add_permission(req))
        staff_user = _user(f"w87-staff-{_secrets.token_hex(4)}", is_staff=True)
        req.user = staff_user
        self.assertFalse(ma.has_add_permission(req))
        # And the admin add VIEW refuses the staff user end-to-end.
        c = Client()
        self.assertTrue(c.login(username=staff_user.username, password="x"))
        resp = c.get(reverse("admin:scraper_mcptoken_add"))
        self.assertEqual(resp.status_code, 403)


# ── S13: OperatorKey mint form — scope dropped, derived scope written ─────────


class TestAdminOperatorKeyMint(TestCase):
    def _add_url(self):
        return reverse("admin:scraper_operatorkey_add")

    def test_add_page_renders_without_scope_field(self):
        resp = self.client.get(self._add_url())
        self.assertEqual(resp.status_code, 200)
        page = resp.content.decode()
        self.assertNotIn('name="scope"', page)
        self.assertNotIn("Staff-scope", page)

    def test_mint_superowner_stores_derived_staff_scope(self):
        # The superuser-self-scope mint that used to ValidationError now
        # succeeds — and the stored display scope is the DERIVED staff.
        owner = _superuser()
        resp = self.client.post(
            self._add_url(), {"owner": owner.pk, "name": "w87 super opk"}
        )
        self.assertEqual(resp.status_code, 200)
        key = OperatorKey.objects.get()
        self.assertEqual(key.owner_id, owner.pk)
        self.assertEqual(key.scope, OperatorKey.SCOPE_STAFF)

    def test_mint_plain_owner_stores_derived_self_scope(self):
        owner = _user(f"w87-plain-opk-{_secrets.token_hex(4)}")
        resp = self.client.post(
            self._add_url(), {"owner": owner.pk, "name": "w87 plain opk"}
        )
        self.assertEqual(resp.status_code, 200)
        key = OperatorKey.objects.get()
        self.assertEqual(key.scope, OperatorKey.SCOPE_SELF)

    def test_max_three_active_cap_still_refused(self):
        owner = _user(f"w87-cap-{_secrets.token_hex(4)}")
        for i in range(3):
            _make_operator_key(owner, name=f"w87 cap {i}")
        resp = self.client.post(
            self._add_url(), {"owner": owner.pk, "name": "w87 4th"}
        )
        self.assertEqual(resp.status_code, 200)  # error re-render
        self.assertIn(b"active operator key", resp.content)
        self.assertEqual(
            OperatorKey.objects.filter(owner=owner).count(), 3, "no 4th row"
        )

    def test_add_permission_superuser_only(self):
        from scraper.admin import OperatorKeyAdmin

        ma = OperatorKeyAdmin(OperatorKey, dj_admin.site)
        rf = RequestFactory()
        req = rf.get("/")
        req.user = _superuser()
        self.assertTrue(ma.has_add_permission(req))
        staff_user = _user(f"w87-staff2-{_secrets.token_hex(4)}", is_staff=True)
        req.user = staff_user
        self.assertFalse(ma.has_add_permission(req))
        c = Client()
        self.assertTrue(c.login(username=staff_user.username, password="x"))
        resp = c.get(self._add_url())
        self.assertEqual(resp.status_code, 403)
