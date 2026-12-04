"""W3 — enumeration-ping visibility defaults on the read surfaces
(scratch/mcp_dashboard/plan.md §5, the third W3 test file).

RED-first: written BEFORE McpToolCallAdmin.get_queryset / PingToggleFilter
and the usage API ``include_pings`` param exist.

Three levels, all seeded with ONE real row + the three sentinels:

- Admin UNIT level (RequestFactory — the test_mcp_models_admin.py:376-384
  construction pattern): default ``get_queryset`` excludes the sentinels;
  ``?pings=1`` escapes; the explicit ping-name intent rule
  (``?tool=__list__`` AND ``?tool__exact=__list__``) returns ping rows.
- Admin REAL changelist level (cons-F1 CRITICAL pin): ``?pings=1`` must
  render 200 — NOT the Django 5.2 IncorrectLookupParameters ``?e=1``
  bounce a bare leftover GET param produces when no filter consumes it —
  with the ping rows present; the default GET hides them; the ``tool``
  facet is ping-free by default and lists sentinels under ``?pings=1``
  (cons-F2 — AllValuesFieldListFilter derives choices from the overridden
  get_queryset).
- Usage API: default omits pings on BOTH scopes (self + staff);
  ``?include_pings=true`` includes them; ``?tool=__list__`` still returns
  the ping row with NO include_pings param (the intent rule — guards the
  untouched first-class pin at test_mcp_admin_api_usage_audit.py:135).

Sentinels are pinned as LITERALS (not imported from scraper.mcp_usage):
emptying PING_TOOL_NAMES must fail here, not silently pass.
"""
import secrets as _secrets

from django.contrib import admin as dj_admin
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from scraper.models import ApiKey, McpToken, McpToolCall, OperatorKey

USAGE_URL = "/api/mcp/admin/usage/"

# The three enumeration sentinels (plan §1) — literal on purpose.
_SENTINELS = ("__list__", "__skills_list__", "__resources_list__")
_PING_CALL_IDS = ("ping-list", "ping-skills", "ping-res")


# ── seeding idioms (copied from the W2 suites, not imported) ──────────────────


def _user(username, **kw):
    User = get_user_model()
    return User.objects.create_user(username, password="x", **kw)


def _make_operator_key(owner, scope="self"):
    raw = "opk_" + _secrets.token_urlsafe(32)
    key = OperatorKey.objects.create(
        owner=owner,
        scope=scope,
        prefix=raw[:8],
        key_hash=OperatorKey.hash_key(raw),
    )
    return key, raw


def _api_token(user, name="CI token"):
    """Direct-ORM token+paired-ApiKey fixture (the W2 _api_token idiom)."""
    raw_api = "pk_" + _secrets.token_urlsafe(32)
    key = ApiKey.objects.create(
        user=user,
        prefix=raw_api[:8],
        key_hash=ApiKey.hash_key(raw_api),
        label=f"mcp-pairing: {name}",
    )
    raw = "mcp_" + _secrets.token_urlsafe(32)
    token = McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret="gAAAA-ci-cipher-stand-in",
        created_by=user,
    )
    return token, raw


def _client_bearer(raw):
    return Client(headers={"Authorization": f"Bearer {raw}"})


def _seed_rows(token):
    """One real ok row + one real fail row + all three sentinels."""
    McpToolCall.objects.create(
        token=token, tool="ci_tool_a", ok=True, latency_ms=12, call_id="real-1"
    )
    McpToolCall.objects.create(
        token=token, tool="ci_tool_a", ok=False, error_class="tool_error",
        latency_ms=55, call_id="real-12",
    )
    for sentinel, cid in zip(_SENTINELS, _PING_CALL_IDS):
        McpToolCall.objects.create(
            token=token, tool=sentinel, ok=True, latency_ms=3, call_id=cid
        )


# ── admin unit level (RequestFactory) ─────────────────────────────────────────


class TestAdminQuerysetPingDefault(TestCase):
    def setUp(self):
        self.suffix = _secrets.token_hex(4)
        owner = _user(f"pv-admin-{self.suffix}")
        token, _raw = _api_token(owner, name=f"admin rows {self.suffix}")
        _seed_rows(token)
        self.admin_user = get_user_model().objects.get(username="testadmin")

    def _tools(self, params):
        from scraper.admin import McpToolCallAdmin

        rf = RequestFactory()
        req = rf.get("/", params)
        req.user = self.admin_user
        ma = McpToolCallAdmin(McpToolCall, dj_admin.site)
        return set(ma.get_queryset(req).values_list("tool", flat=True))

    def test_default_excludes_pings(self):
        self.assertEqual(self._tools({}), {"ci_tool_a"})

    def test_pings_1_escape_returns_pings(self):
        self.assertEqual(self._tools({"pings": "1"}), {"ci_tool_a"} | set(_SENTINELS))

    def test_intent_rule_explicit_ping_tool_name_returns_pings(self):
        # The facet emits ?tool=<value>; tool__exact is the boolean filter's
        # shape — the intent check reads BOTH keys for robustness (§4a).
        for key in ("tool", "tool__exact"):
            self.assertEqual(
                self._tools({key: "__list__"}),
                {"ci_tool_a"} | set(_SENTINELS),
                key,
            )


# ── admin REAL changelist level (cons-F1 + cons-F2) ───────────────────────────


class TestAdminChangelistPingVisibility(TestCase):
    def setUp(self):
        self.suffix = _secrets.token_hex(4)
        owner = _user(f"pv-cl-{self.suffix}")
        token, _raw = _api_token(owner, name=f"changelist rows {self.suffix}")
        _seed_rows(token)
        self.client.force_login(
            get_user_model().objects.get(username="testadmin")
        )
        self.url = reverse("admin:scraper_mcptoolcall_changelist")

    def test_pings_1_renders_200_with_pings_no_e1_bounce(self):
        # cons-F1 CRITICAL: a leftover ?pings=1 param that no filter
        # consumes becomes qs.filter(pings="1") -> FieldError ->
        # IncorrectLookupParameters -> a 302 redirect to "?e=1" (error
        # banner, pings still hidden). A plain 200 with NO Location header
        # is the direct negation of that bounce.
        resp = self.client.get(self.url, {"pings": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.has_header("Location"))
        tools = set(
            resp.context["cl"].queryset.values_list("tool", flat=True)
        )
        self.assertEqual(tools, {"ci_tool_a"} | set(_SENTINELS))
        self.assertContains(resp, "ping-list")  # the __list__ row's call_id

    def test_default_changelist_hides_pings(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        tools = set(
            resp.context["cl"].queryset.values_list("tool", flat=True)
        )
        self.assertEqual(tools, {"ci_tool_a"})
        self.assertNotContains(resp, "ping-list")

    def test_tool_facet_ping_free_by_default_sentinels_under_pings_1(self):
        # cons-F2: AllValuesFieldListFilter derives its choices from the
        # overridden get_queryset — no sentinel facet link by default,
        # sentinel links present once pings are visible.
        default_body = self.client.get(self.url).content.decode()
        for sentinel in _SENTINELS:
            self.assertNotIn(f"tool={sentinel}", default_body, sentinel)
        ping_body = self.client.get(self.url, {"pings": "1"}).content.decode()
        for sentinel in _SENTINELS:
            self.assertIn(f"tool={sentinel}", ping_body, sentinel)


# ── usage API: include_pings default ──────────────────────────────────────────


class TestUsageApiPingDefaults(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()
        self.suffix = _secrets.token_hex(4)
        # wave-87: the "staff" operator is a SUPERUSER owner — the derived
        # scope follows the owner's role, not the stored column.
        staff_owner = _user(f"pv-staff-{self.suffix}", is_staff=True, is_superuser=True)
        _skey, self.raw_staff = _make_operator_key(staff_owner, scope="staff")
        self_owner = _user(f"pv-self-{self.suffix}")
        _okey, self.raw_self = _make_operator_key(self_owner, scope="self")
        self.token_own, _raw = _api_token(
            self_owner, name=f"own pv {self.suffix}"
        )
        _seed_rows(self.token_own)
        other = _user(f"pv-other-{self.suffix}")
        token_other, _raw2 = _api_token(other, name=f"other pv {self.suffix}")
        McpToolCall.objects.create(
            token=token_other, tool="ci_tool_b", ok=True,
            latency_ms=8, call_id="real-3",
        )

    def _rows(self, query, raw=None):
        resp = _client_bearer(raw or self.raw_self).get(f"{USAGE_URL}{query}")
        self.assertEqual(resp.status_code, 200, query)
        return resp.json()

    def test_default_omits_pings_self_scope(self):
        body = self._rows("")
        self.assertEqual(body["total_items"], 2)
        self.assertEqual({c["tool"] for c in body["calls"]}, {"ci_tool_a"})

    def test_default_omits_pings_staff_scope(self):
        body = self._rows("", raw=self.raw_staff)
        self.assertEqual(body["total_items"], 3)
        self.assertEqual(
            {c["tool"] for c in body["calls"]}, {"ci_tool_a", "ci_tool_b"}
        )

    def test_include_pings_true_shows_pings(self):
        body = self._rows("?include_pings=true")
        self.assertEqual(body["total_items"], 5)
        self.assertEqual(
            {c["tool"] for c in body["calls"]},
            {"ci_tool_a"} | set(_SENTINELS),
        )

    def test_include_pings_1_lenient_true(self):
        body = self._rows("?include_pings=1")
        self.assertEqual(body["total_items"], 5)

    def test_explicit_ping_tool_filter_is_intent_no_include_pings(self):
        # The intent rule: filtering BY a ping name is asking for pings —
        # the untouched existing pin at :135 ("__list__ first-class") keeps
        # passing with NO include_pings param on the request.
        body = self._rows("?tool=__list__")
        self.assertEqual(body["total_items"], 1, "__list__ stays first-class")
        self.assertEqual([c["call_id"] for c in body["calls"]], ["ping-list"])
