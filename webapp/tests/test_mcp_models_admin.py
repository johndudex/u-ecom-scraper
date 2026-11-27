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
