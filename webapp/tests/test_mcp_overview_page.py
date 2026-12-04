"""W2 [mcp-dashboard] — the /mcp/overview/ staff dashboard page (plan §2, §5).

RED-first: written BEFORE the route/view/template exist (plan §6 W2) —
NoReverseMatch / 404s from the missing route are the expected red.

The page is the FIRST cross-tenant surface (plan §2): every user's token
prefixes, usernames, call volumes, and error classes. Gate =
@login_required + ``is_superuser`` ([wave-87] the old is_staff gate is
gone — staff no longer a distinct power tier), 404 (no-oracle) for
non-admins.

Usage numbers are real calls (enumeration pings excluded) by default;
``?pings=1`` opts in; ``?token=<id>`` drills into one token (invalid
garbage = no selection, normal full page). Prefixes only — never raw
token shapes, never secret column names (leak pins page-wide; the
8-char prefixes ARE the legit content).

Test mechanics (verified): conftest autouse-creates superuser
"testadmin" and DebugAutoLoginMiddleware auto-logins ANONYMOUS requests
as it — so the anonymous test overrides DEBUG_AUTO_LOGIN=False (then
logout), and the non-staff test force_logins (a session user passes
through the middleware and hits the view's own 404).
"""

import re
import secrets as _secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from scraper.models import (
    ApiKey,
    McpAdminAudit,
    McpToken,
    McpToolCall,
    OperatorKey,
)

# Drilldown-block bracket markers (the _docs_content idiom — the ping
# assertions must be scoped here: the page FOOTNOTE legitimately names
# the three sentinels, so a page-wide "__list__" absence pin would fail).
_DRILL_START = '<div id="token-drilldown">'
_DRILL_END = "<!-- /token-drilldown -->"

# Raw credential shapes that must NEVER appear in the body. The seeded
# tokens' 8-char prefixes ("mcp_XXXX") and the operator key's "opk_XXXX"
# are the LEGIT content and are separately pinned as PRESENT.
_RAW_SHAPES = (
    re.compile(r"mcp_[A-Za-z0-9_-]{16,}"),
    re.compile(r"pk_[A-Za-z0-9_-]{16,}"),
    re.compile(r"opk_[A-Za-z0-9_-]{16,}"),
    re.compile(r"gAAAA"),
    re.compile(r"[0-9a-fA-F]{64}"),
)
_FORBIDDEN_LITERALS = ("key_hash", "paired_key_secret")


def _svc_user(username):
    User = get_user_model()
    user, _ = User.objects.get_or_create(username=username)
    return user


def _paired_token(user, name="CI overview token", **kw):
    """Direct-ORM minted pair (ApiKey + McpToken) — the _api_token idiom
    copied from test_mcp_usage_aggregation.py (nothing here decrypts, so
    the cipher blob is a stand-in)."""
    raw_api = "pk_" + _secrets.token_urlsafe(32)
    key = ApiKey.objects.create(
        user=user,
        prefix=raw_api[:8],
        key_hash=ApiKey.hash_key(raw_api),
        label=f"mcp-pairing: {name}",
    )
    raw = "mcp_" + _secrets.token_urlsafe(32)
    return McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret="gAAAA-ci-cipher-stand-in",
        created_by=user,
        **kw,
    )


def _call(token, tool, ok=True, error_class=""):
    row = McpToolCall.objects.create(
        token=token,
        tool=tool,
        ok=ok,
        error_class=error_class,
        latency_ms=10,
        call_id=f"ov-{_secrets.token_hex(6)}",
    )
    return row


class OverviewCase(TestCase):
    """user ov-a (token with real+ping calls), ov-b (distinct tool — the
    drilldown no-bleed marker), ov-ping (PING-ONLY token), ov-rev (all
    tokens revoked), ov-zero (minted pair, zero calls) + the operator
    management plane."""

    def setUp(self):
        self.user_a = _svc_user("ov-a")
        self.user_b = _svc_user("ov-b")
        self.user_ping = _svc_user("ov-ping")
        self.user_rev = _svc_user("ov-rev")
        self.user_zero = _svc_user("ov-zero")

        self.token_a1 = _paired_token(self.user_a, name="alpha one")
        self.token_b1 = _paired_token(self.user_b, name="bravo one")
        self.token_ping = _paired_token(self.user_ping, name="ping only")
        self.token_rev = _paired_token(self.user_rev, name="revoked one")
        self.token_zero = _paired_token(self.user_zero, name="zero calls")
        McpToken.objects.filter(pk=self.token_rev.pk).update(
            revoked_at=timezone.now() - timedelta(minutes=5)
        )

        # token_a1: two real tools (one failing with the compound raw
        # class) + a ping row (hidden by default, shown with ?pings=1).
        _call(self.token_a1, "check_site", ok=True)
        _call(self.token_a1, "check_site", ok=False, error_class="tool_error:-32000")
        _call(self.token_a1, "get_job_status", ok=True)
        _call(self.token_a1, "__list__", ok=True)
        # token_b1: a tool token_a1 NEVER calls — if it appears in a1's
        # drilldown, the token scoping is broken.
        _call(self.token_b1, "get_job_sample", ok=True)
        # ping-only token: exactly one __list__ row, nothing real.
        _call(self.token_ping, "__list__", ok=True)

        # Operator management plane (plan §2d) — separate card.
        self.op_owner = _svc_user("ov-op-owner")
        self.op_key = OperatorKey.objects.create(
            owner=self.op_owner,
            name="ov staff key",
            prefix="opk_ov1",
            key_hash="c" * 64,
            scope=OperatorKey.SCOPE_STAFF,
        )
        for action, target in (
            (McpAdminAudit.ACTION_MINT_TOKEN, f"mcp_token:{self.token_a1.pk}"),
            (McpAdminAudit.ACTION_REVOKE_TOKEN, f"mcp_token:{self.token_b1.pk}"),
        ):
            McpAdminAudit.objects.create(
                actor=self.op_owner,
                operator_key=self.op_key,
                operator_prefix=self.op_key.prefix,
                action=action,
                target=target,
            )

    @staticmethod
    def _drill(body: str) -> str:
        """The drilldown block's own markup (the _docs_content idiom)."""
        start = body.index(_DRILL_START)
        end = body.index(_DRILL_END)
        return body[start:end]


class TestOverviewAccess(OverviewCase):
    """[wave-87] auth: @login_required + is_superuser, 404 no-oracle."""

    @override_settings(DEBUG_AUTO_LOGIN=False)
    def test_anonymous_redirected_to_login(self):
        # Without the override, DebugAutoLoginMiddleware auto-logins the
        # anonymous client as the conftest superuser and the 302 never
        # happens (verified mechanic — see module docstring).
        self.client.logout()
        resp = self.client.get(reverse("mcp_overview"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login/", resp["Location"])

    def test_non_admin_gets_404(self):
        # force_login establishes a session so the auto-login middleware
        # passes through; the VIEW's is_superuser check is what 404s.
        user = get_user_model().objects.create_user("ov-plain", is_staff=False)
        self.client.force_login(user)
        resp = self.client.get(reverse("mcp_overview"))
        self.assertEqual(resp.status_code, 404)

    def test_superuser_gets_200(self):
        # Plain client = auto-login as the conftest superuser.
        resp = self.client.get(reverse("mcp_overview"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "scraper/mcp_overview.html")

    def test_staff_non_superuser_gets_404(self):
        # [wave-87 FLIP, deliberate] staff no longer a distinct power tier:
        # the gate is is_superuser, so a staff non-superuser is now 404
        # (pre-wave this pin asserted the OPPOSITE — that pin's net
        # dissolution was critiqued and approved in plan v2).
        user = get_user_model().objects.create_user(
            "ov-staffnosuper", is_staff=True, is_superuser=False
        )
        self.client.force_login(user)
        resp = self.client.get(reverse("mcp_overview"))
        self.assertEqual(resp.status_code, 404)


class TestOverviewContent(OverviewCase):
    """Sections (a), (b), (d) render from the seeded state."""

    def test_users_table_lists_every_service_user(self):
        resp = self.client.get(reverse("mcp_overview"))
        # Zero-call, ping-only, and all-revoked users stay listed (plan §2a).
        for username in ("ov-a", "ov-b", "ov-ping", "ov-rev", "ov-zero"):
            self.assertContains(resp, username, status_code=200)

    def test_tokens_table_renders_prefix_name_user_status_error(self):
        resp = self.client.get(reverse("mcp_overview"))
        self.assertContains(resp, self.token_a1.prefix)
        self.assertContains(resp, "alpha one")
        self.assertContains(resp, "revoked one")
        self.assertContains(resp, self.token_rev.prefix)
        # Status buckets + the RAW last error class (plan §2b).
        self.assertContains(resp, "revoked")
        self.assertContains(resp, "expired")
        self.assertContains(resp, "tool_error:-32000")
        # The real-calls caption + footnote sentinel set (plan §1
        # presentation rule: label every filtered metric).
        self.assertContains(resp, "real calls (enumeration pings excluded)")
        self.assertContains(resp, "__skills_list__")
        self.assertContains(resp, "__resources_list__")
        self.assertContains(resp, "skill:")
        self.assertContains(resp, "7 days")

    def test_operator_card_is_labeled_management_plane(self):
        resp = self.client.get(reverse("mcp_overview"))
        self.assertContains(resp, "opk_ov1")
        self.assertContains(resp, "ov-op-owner")
        self.assertContains(resp, "management plane")
        self.assertContains(resp, "2 admin actions")

    def test_sidebar_link_for_staff(self):
        resp = self.client.get(reverse("mcp_overview"))
        self.assertContains(resp, 'data-nav="mcp-overview"')
        self.assertContains(resp, "MCP Overview")


class TestPingToggle(OverviewCase):
    """Default ping-free; ?pings=1 opts in; toggle preserves ?token=."""

    def test_ping_only_token_reads_zero_and_no_sentinel_row_by_default(self):
        resp = self.client.get(
            reverse("mcp_overview"), {"token": self.token_ping.pk}
        )
        self.assertEqual(resp.status_code, 200)
        drill = self._drill(resp.content.decode("utf-8"))
        # Real total is 0 (the ping row is excluded) and the drilldown
        # lists NO sentinel tool row.
        self.assertIn("Real calls (enumeration pings excluded): 0", drill)
        self.assertNotIn("__list__", drill)
        # The ping-only token itself is still listed in the tokens table.
        self.assertContains(resp, self.token_ping.prefix)

    def test_pings_param_shows_the_ping_row(self):
        resp = self.client.get(
            reverse("mcp_overview"),
            {"token": self.token_ping.pk, "pings": "1"},
        )
        self.assertEqual(resp.status_code, 200)
        drill = self._drill(resp.content.decode("utf-8"))
        self.assertIn("__list__", drill)
        self.assertIn(": 1", drill)

    def test_toggle_link_preserves_token_param_both_directions(self):
        # hidden -> show: href carries BOTH token and pings=1 (& is
        # HTML-escaped as &amp; in the rendered attribute).
        resp = self.client.get(
            reverse("mcp_overview"), {"token": self.token_a1.pk}
        )
        self.assertContains(
            resp, f"token={self.token_a1.pk}&amp;pings=1"
        )
        # shown -> hide: href carries token and the empty pings= reset.
        resp = self.client.get(
            reverse("mcp_overview"),
            {"token": self.token_a1.pk, "pings": "1"},
        )
        self.assertContains(resp, f"token={self.token_a1.pk}&amp;pings=")

    def test_invalid_token_param_renders_normal_full_page(self):
        resp = self.client.get(reverse("mcp_overview"), {"token": "abc"})
        self.assertEqual(resp.status_code, 200)
        # Full page renders (tokens table present), no drilldown block,
        # no crash — garbage is treated as no selection.
        self.assertContains(resp, "alpha one")
        self.assertNotContains(resp, _DRILL_START)


class TestDrilldown(OverviewCase):
    """Plan §2c: ?token=<id> scopes the per-tool breakdown to THAT token."""

    def test_drilldown_scoped_to_selected_token(self):
        resp = self.client.get(
            reverse("mcp_overview"), {"token": self.token_a1.pk}
        )
        self.assertEqual(resp.status_code, 200)
        drill = self._drill(resp.content.decode("utf-8"))
        self.assertIn("check_site", drill)
        self.assertIn("get_job_status", drill)
        # The RAW compound class + its collapsed family both render.
        self.assertIn("tool_error:-32000", drill)
        self.assertIn("tool_error", drill)
        # Another token's tool never bleeds in.
        self.assertNotIn("get_job_sample", drill)


class TestNoLeakage(OverviewCase):
    """Plan §2 leak discipline — page-wide raw-shape scan."""

    def test_no_raw_shapes_and_prefixes_do_render(self):
        resp = self.client.get(reverse("mcp_overview"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        for pattern in _RAW_SHAPES:
            self.assertIsNone(pattern.search(body), pattern.pattern)
        for literal in _FORBIDDEN_LITERALS:
            self.assertNotIn(literal, body)
        # The 8-char display prefixes ARE the intended content.
        self.assertIn(self.token_a1.prefix, body)
        self.assertIn(self.token_rev.prefix, body)
        self.assertIn("opk_ov1", body)


class TestDocsStaffLink(OverviewCase):
    """REV 2 sec-F5/cons-F6: the /mcp/docs/ §6 link is template-gated —
    non-staff never sees a URL that would 404 for them."""

    def test_staff_docs_body_links_the_overview_page(self):
        resp = self.client.get(reverse("mcp_docs"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse("mcp_overview"))
        self.assertContains(resp, "MCP overview page")

    def test_non_staff_docs_body_has_no_overview_link_or_sidebar_entry(self):
        user = get_user_model().objects.create_user("ov-docs-plain", is_staff=False)
        self.client.force_login(user)
        resp = self.client.get(reverse("mcp_docs"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        self.assertNotIn("/mcp/overview/", body)
        self.assertNotIn("MCP overview page", body)
        # The sidebar entry is is_staff-gated too.
        self.assertNotIn('data-nav="mcp-overview"', body)
