"""MCP models (plan_django.md §5, tests 8-13) — D2 hash-at-rest, the state
machine, the enablement M2M, and the no-payload audit-schema pin.

Admin tests (14-18) are W2 and live with the admin implementation — this file
covers the MODEL half only.
"""
import hashlib
import secrets as _secrets
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone
from scraper.models import McpToken, McpTokenTool, McpTool, McpToolCall


def _raw_mcp_token() -> str:
    # The mint idiom: "mcp_" + token_urlsafe(32) — distinct from pk_ ApiKeys;
    # separate hash tables mean a cross-presentation never resolves.
    return "mcp_" + _secrets.token_urlsafe(32)


def _make_token(**kw) -> tuple[McpToken, str]:
    raw = kw.pop("raw", _raw_mcp_token())
    kw.setdefault("name", "CI token")
    # W2's mint stores a real Fernet token here; for model tests a fixed
    # opaque cipher stand-in is enough — nothing in the model decrypts it.
    kw.setdefault("paired_key_secret", "gAAAA-ci-cipher-stand-in")
    token = McpToken.objects.create(
        prefix=raw[:8], key_hash=McpToken.hash_key(raw), **kw
    )
    return token, raw


class TestMcpTokenHashAtRest(TestCase):
    """Test 8 — D2: hash at rest, prefix display-only, raw never stored."""

    def test_token_hash_at_rest(self):
        token, raw = _make_token()

        self.assertEqual(
            token.key_hash,
            hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(token.prefix, raw[:8])
        self.assertTrue(raw.startswith("mcp_"))

        # The raw appears in NO model field value, in no __str__, and in no
        # queryset serialization of the row.
        self.assertNotIn(raw, str(token))
        row = McpToken.objects.filter(pk=token.pk).values().first()
        self.assertNotIn(raw, repr(row))
        self.assertNotIn(raw, str(row))

        # And a full-hash lookup works while a prefix-only guess never does
        # (lookups are ALWAYS by hash — the prefix never authenticates).
        self.assertEqual(
            McpToken.objects.filter(key_hash=McpToken.hash_key(raw)).count(), 1
        )
        self.assertEqual(
            McpToken.objects.filter(key_hash=token.prefix).count(), 0
        )


class TestMcpTokenState(TestCase):
    """Test 9 — revocation + optional expiry state machine."""

    def test_token_is_active_state_machine(self):
        token, _raw = _make_token()

        # fresh → active
        self.assertTrue(token.is_active)

        # revoked → inactive
        token.revoked_at = timezone.now()
        self.assertFalse(token.is_active)

        # expired → inactive (revocation cleared to isolate the expiry check)
        token.revoked_at = None
        token.expires_at = timezone.now() - timedelta(seconds=1)
        self.assertFalse(token.is_active)

        # future expiry → active
        token.expires_at = timezone.now() + timedelta(days=30)
        self.assertTrue(token.is_active)

        # no expiry at all → active forever (controller ruling: expiry is
        # optional-forever, never forced).
        token.expires_at = None
        self.assertTrue(token.is_active)


class TestMcpTokenToolThrough(TestCase):
    """Test 10 — the explicit enablement M2M roundtrips and is unique."""

    def test_enablement_m2m_roundtrip_and_unique(self):
        token, _raw = _make_token()
        # Fresh route — the migration seeded the 17 partner routes, so a
        # CI-local tool row must not collide with them.
        tool = McpTool.objects.create(
            name="ci_probe_tool", route="ci/probe", description="CI probe"
        )

        McpTokenTool.objects.create(token=token, tool=tool)
        self.assertEqual(list(token.enabled_tools.all()), [tool])
        self.assertEqual(list(tool.tokens.all()), [token])

        # Audit column present: when this tool was turned on for this token.
        through = McpTokenTool.objects.get(token=token, tool=tool)
        self.assertIsNotNone(through.enabled_at)

        # Duplicate (token, tool) is rejected by the unique constraint.
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                McpTokenTool.objects.create(token=token, tool=tool)


class TestMcpToolNameValidator(TestCase):
    """Test 11 — MCP-spec-legal tool names only."""

    def test_tool_name_validator(self):
        for bad in ("bad name!", "a/b", "tool.name", ""):
            tool = McpTool(name=bad, route="ci/validator", description="d")
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError) as ctx:
                    tool.full_clean()
                self.assertIn("name", ctx.exception.message_dict)


class TestMcpToolCallShape(TestCase):
    """Test 12 — the usage row is EXACTLY the audit shape: no payload fields.

    Guards against future "helpful" args/result columns that could leak
    internal detail (plan §1.4 PIN).
    """

    def test_tool_call_field_set_is_exactly_the_audit_shape(self):
        expected = {
            "id", "token", "tool", "ok", "error_class",
            "latency_ms", "call_id", "created_at",
        }
        actual = {f.name for f in McpToolCall._meta.fields}
        self.assertEqual(actual, expected)

        # Belt-and-braces: no payload-ish column name can creep in.
        for banned in (
            "args", "arguments", "result", "results", "payload", "request",
            "response", "params", "input", "output", "body", "data",
        ):
            self.assertNotIn(banned, actual)


class TestMcpToolCallProtect(TestCase):
    """Test 13 — usage history blocks token deletion (revoke is the path)."""

    def test_tool_call_token_protect(self):
        token, _raw = _make_token()
        McpToolCall.objects.create(token=token, tool="check_site", ok=True)

        with self.assertRaises(ProtectedError):
            token.delete()
        self.assertTrue(McpToken.objects.filter(pk=token.pk).exists())


# ── W2: admin surfaces + pairing mint (plan_django.md §5, tests 14-18) ───────
#
# Admin classes are imported LAZILY inside the tests on purpose: this file was
# written RED-first (the admin classes did not exist yet), and a module-level
# import would drag the green W1 model tests (8-13) down with the collection
# error instead of failing exactly 14-18.
import os  # noqa: E402
import re  # noqa: E402
from unittest import mock  # noqa: E402

from django.contrib import admin as dj_admin  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from django.urls import reverse  # noqa: E402
from scraper.models import ApiKey  # noqa: E402

# The two mint shapes: token_urlsafe(32) → exactly 43 urlsafe chars after the
# presentation prefix. Anchored by the prefixes so hashes/ciphers never match.
_MCP_RAW_RE = re.compile(r"\bmcp_[A-Za-z0-9_-]{43}\b")
_PK_RAW_RE = re.compile(r"\bpk_[A-Za-z0-9_-]{43}\b")


def _svc_user(username="svc-ci"):
    User = get_user_model()
    return User.objects.create_user(username, password="x")  # active, non-super


def _post_add(client, **overrides):
    """POST the McpToken add form (test 14's shape): name, optional expiry,
    enabled tools. wave-87: no service_user picker — the mint acts as the
    request user (the DebugAutoLogin superuser in these tests)."""
    tool = McpTool.objects.create(
        name="ci_mint_tool", route="ci/mint", description="CI mint tool"
    )
    data = {
        "name": "CI mint",
        "enabled_tools": [tool.pk],
        "expires_at": "",
    }
    data.update(overrides)
    return client.post(reverse("admin:scraper_mcptoken_add"), data)


class TestAdminMint(TestCase):
    """Test 14 — the add-form POST mints the PAIR atomically and shows BOTH
    raw values exactly ONCE each, on a no-store response (D2 one-time
    display; contract §4 consistency F1 / security m4)."""

    def test_admin_create_token_shows_both_raws_exactly_once(self):
        from scraper.admin import McpTokenAdmin  # noqa: F401 — W2 surface pin

        r = _post_add(self.client)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(McpToken.objects.count(), 1)
        token = McpToken.objects.select_related("api_key", "api_key__user").get()

        body = r.content.decode("utf-8")
        raw_tokens = _MCP_RAW_RE.findall(body)
        raw_keys = _PK_RAW_RE.findall(body)
        self.assertEqual(len(raw_tokens), 1, "raw MCP token shown exactly once")
        self.assertEqual(len(raw_keys), 1, "raw paired ApiKey shown exactly once")
        raw_token, raw_api = raw_tokens[0], raw_keys[0]

        # The displayed raws ARE the minted credentials (hash round-trip)…
        self.assertEqual(McpToken.hash_key(raw_token), token.key_hash)
        self.assertEqual(ApiKey.hash_key(raw_api), token.api_key.key_hash)
        self.assertEqual(token.prefix, raw_token[:8])
        self.assertEqual(token.created_by.username, "testadmin")
        # wave-87: the mint acts as the MINTER (request.user) — no picker.
        self.assertEqual(token.api_key.user.username, "testadmin")

        # …the one-time response carries Cache-Control: no-store (m4)…
        self.assertIn("no-store", r.headers.get("Cache-Control", "").lower())

        # …and every other surface shows prefixes only (D2: never again).
        for url in (
            reverse("admin:scraper_mcptoken_change", args=[token.pk]),
            reverse("admin:scraper_mcptoken_history", args=[token.pk]),
            reverse("admin:scraper_mcptoken_changelist"),
        ):
            page = self.client.get(url).content.decode("utf-8")
            self.assertNotIn(raw_token, page, url)
            self.assertNotIn(raw_api, page, url)

        # Pairing is Fernet-encrypted under the DEDICATED key — the raw ApiKey
        # is never at rest in the clear and never re-derivable from the row.
        from scraper import mcp_pairing

        self.assertNotEqual(token.paired_key_secret, raw_api)
        self.assertEqual(
            mcp_pairing.decrypt_paired_secret(token.paired_key_secret), raw_api
        )

    def test_paired_key_secret_never_serialized(self):
        """Companion — the cipher column appears in NO admin form, readonly
        list, or rendered page (security B2 #5; JobCallback.secret
        precedent)."""
        from scraper.admin import McpTokenAdmin

        token, _raw = _make_token()
        ma = McpTokenAdmin(McpToken, dj_admin.site)
        rf = RequestFactory()
        req = rf.get("/")
        req.user = get_user_model().objects.get(username="testadmin")

        def flattened(fieldsets):
            out: list = []
            for _label, options in fieldsets:
                out.extend(options.get("fields", ()))
            return out

        self.assertNotIn("paired_key_secret", ma.readonly_fields)
        self.assertNotIn("paired_key_secret", flattened(ma.get_fieldsets(req, None)))
        self.assertNotIn(
            "paired_key_secret", flattened(ma.get_fieldsets(req, token))
        )
        self.assertNotIn("paired_key_secret", ma.get_form(req, None).base_fields)
        self.assertNotIn(
            "paired_key_secret", ma.get_form(req, token).base_fields
        )

        for url in (
            reverse("admin:scraper_mcptoken_add"),
            reverse("admin:scraper_mcptoken_change", args=[token.pk]),
        ):
            page = self.client.get(url).content.decode("utf-8")
            self.assertNotIn("paired_key_secret", page, url)
            self.assertNotIn(token.paired_key_secret, page, url)

    def test_admin_mint_acts_as_requester_under_two_tier(self):
        """wave-87: the superuser-owner refusal is GONE — the mint acts as
        the request user, and an admin may hold API keys directly (their
        key is admin-read by design; Phase A made superuser-owned keys
        authenticate)."""
        from scraper.admin import McpTokenAdmin  # noqa: F401

        r = _post_add(self.client)

        self.assertEqual(r.status_code, 200)
        self.assertEqual(McpToken.objects.count(), 1)
        token = McpToken.objects.get()
        self.assertEqual(token.api_key.user_id, token.created_by_id)
        self.assertEqual(token.api_key.user.username, "testadmin")

    def test_admin_mint_refuses_when_pairing_key_unset(self):
        """Fail-closed mint: MCP_PAIRING_ENCRYPTION_KEY unset → the mint
        refuses entirely (no ApiKey, no token), mirroring scraper/crypto.py —
        never a plaintext or fallback-key pairing."""
        from scraper.admin import McpTokenAdmin  # noqa: F401

        env = {k: v for k, v in os.environ.items() if k != "MCP_PAIRING_ENCRYPTION_KEY"}
        with mock.patch.dict(os.environ, env, clear=True), self.settings(
            MCP_PAIRING_ENCRYPTION_KEY=""
        ):
            r = _post_add(self.client)

        self.assertEqual(r.status_code, 200)  # form re-rendered with the error
        self.assertIn("MCP_PAIRING_ENCRYPTION_KEY", r.content.decode("utf-8"))
        self.assertEqual(McpToken.objects.count(), 0)
        self.assertEqual(ApiKey.objects.count(), 0)


class TestAdminMintMetadata(TestCase):
    """Test 15 — created_by is stamped from the request; the enablement M2M
    is the checkbox shuttle (filter_horizontal)."""

    def test_admin_created_by_stamped_and_filter_horizontal_present(self):
        from scraper.admin import McpTokenAdmin

        self.assertIn("enabled_tools", McpTokenAdmin.filter_horizontal)

        r = _post_add(self.client)
        self.assertEqual(r.status_code, 200)
        token = McpToken.objects.get()
        self.assertEqual(token.created_by.username, "testadmin")
        self.assertEqual(
            list(token.enabled_tools.values_list("name", flat=True)),
            ["ci_mint_tool"],
        )


class TestAdminRevokeAction(TestCase):
    """Test 16 — revoke_selected stamps revoked_at (and cascades to the
    paired ApiKey — revoke is the lifecycle, delete is off)."""

    def test_admin_revoke_action(self):
        from scraper.admin import McpTokenAdmin  # noqa: F401

        svc = _svc_user("svc-revoke")
        raw_api = "pk_" + _secrets.token_urlsafe(32)
        key = ApiKey.objects.create(
            user=svc, prefix=raw_api[:8], key_hash=ApiKey.hash_key(raw_api)
        )
        token, _raw = _make_token(api_key=key)

        r = self.client.post(
            reverse("admin:scraper_mcptoken_changelist"),
            {"action": "revoke_selected", "_selected_action": [token.pk]},
            follow=True,
        )
        self.assertEqual(r.status_code, 200)
        token.refresh_from_db()
        key.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)
        self.assertIsNotNone(key.revoked_at)


class TestAdminReadonlySurfaces(TestCase):
    """Test 17 — the usage audit is append-only; tokens are revoked, never
    deleted."""

    def test_admin_readonly_surfaces(self):
        from scraper.admin import McpTokenAdmin, McpToolCallAdmin

        rf = RequestFactory()
        req = rf.get("/")
        # A SUPERUSER request: the pin is that the surfaces are read-only BY
        # CONSTRUCTION, not that this particular user lacks permissions.
        req.user = get_user_model().objects.get(username="testadmin")

        calls_admin = McpToolCallAdmin(McpToolCall, dj_admin.site)
        self.assertFalse(calls_admin.has_add_permission(req))
        self.assertFalse(calls_admin.has_change_permission(req, None))
        self.assertFalse(calls_admin.has_delete_permission(req, None))

        token_admin = McpTokenAdmin(McpToken, dj_admin.site)
        self.assertFalse(token_admin.has_delete_permission(req, None))


class TestAdminToolKillSwitch(TestCase):
    """Test 18 — deactivate_selected flips is_active off (the GLOBAL kill
    switch; introspection excludes the tool for EVERY token)."""

    def test_admin_tool_kill_switch_action(self):
        from scraper.admin import McpToolAdmin  # noqa: F401

        tool = McpTool.objects.create(
            name="ci_kill_tool", route="ci/kill", description="CI kill tool"
        )

        r = self.client.post(
            reverse("admin:scraper_mcptool_changelist"),
            {"action": "deactivate_selected", "_selected_action": [tool.pk]},
            follow=True,
        )
        self.assertEqual(r.status_code, 200)
        tool.refresh_from_db()
        self.assertFalse(tool.is_active)


class TestResyncCatalogUrl(TestCase):
    """Guardian gate fix (W2 review): the served-catalog fetch runs INSIDE
    the django container, so its URL must derive from
    settings.MCP_SERVICE_URL (compose service DNS). A hardcoded localhost
    would never resolve to the sibling container — the drift report would
    say 'unreachable' forever even with the service up."""

    def test_catalog_url_derives_from_settings(self):
        from django.conf import settings
        from scraper import admin as scraper_admin

        self.assertEqual(
            scraper_admin.MCP_SERVICE_CATALOG_URL,
            f"{settings.MCP_SERVICE_URL.rstrip('/')}/internal/catalog",
        )
        # The default must be the compose service name, not localhost.
        self.assertNotIn("//localhost", settings.MCP_SERVICE_URL)
