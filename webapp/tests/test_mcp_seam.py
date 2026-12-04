"""MCP service seam endpoints (plan_django.md §5, tests 19-32; W3).

RED-first file: written BEFORE ``webapp/scraper/api/mcp_seam.py`` exists —
tests 19-31 fail on the missing url names until the seam mounts in
``scraper/urls.py`` (the app urlconf; the partner urlconf is a MUST-NOT),
and test 32 fails until ``purge_retention`` carries the McpToolCall sweep.

Wire shapes are pinned against ``scratch/mcp/plan_contract.md`` (NORMATIVE):
§1 (``X-MCP-Service-Secret``, fail-closed empty, 403-not-401, source guard),
§3 (always-200 introspect, byte-identical inactive, exact seven-key response
— [SUPERSESSION mcp-skills W2] six before the dated §3 amendment),
§5 (usage batch envelope, closed row field set, 500-row cap), §7 (status
table).

Fixtures mint REAL Fernet pairings (``mcp_pairing.encrypt_paired_key``)
under a generated test key — the introspect response's ``upstream_api_key``
is the decrypted raw paired ApiKey, which a cipher stand-in could never
prove. CI-prefixed tool names/routes avoid the 17 migration-seeded partner
rows (W2's ``test_mcp_models_admin`` convention).

The Django test client's REMOTE_ADDR is 127.0.0.1 (inside the default
allowed CIDRs); the source-guard cases override it via the client's
``**extra`` → ``request.META["REMOTE_ADDR"]``.
"""

import json
import logging
import secrets as _secrets
from datetime import timedelta
from urllib.parse import urlencode

from cryptography.fernet import Fernet
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from scraper.mcp_pairing import encrypt_paired_key
from scraper.models import (
    ApiKey,
    McpToken,
    McpTokenTool,
    McpTool,
    McpToolCall,
    ScrapeJob,
)

SEAM_SECRET = "ci-seam-secret-7f3a9c2e"
# Fresh per import; only tests see it (settings override below) — the seam's
# decryption path runs for real, under a key the dev env never uses.
TEST_PAIRING_KEY = Fernet.generate_key().decode()

INTROSPECT_URL = "/api/mcp/introspect/"  # contract §2: trailing slash ALWAYS
USAGE_URL = "/api/mcp/usage/"


def _svc_user(username="svc-seam"):
    User = get_user_model()
    user, _ = User.objects.get_or_create(username=username)
    return user  # active, non-super (never superuser)


def _make_tool(name, **kw):
    kw.setdefault("description", f"CI seam tool {name}")
    return McpTool.objects.create(name=name, route=f"ci_seam/{name}", **kw)


def _make_paired_token(name="CI seam token", owner=None, enabled=(), **kw):
    """Mint a token with a REAL paired ApiKey + real Fernet cipher.

    Returns (token, raw_mcp_token, raw_paired_api_key).
    """
    owner = owner if owner is not None else _svc_user()
    raw_api = "pk_" + _secrets.token_urlsafe(32)
    key = ApiKey.objects.create(
        user=owner, prefix=raw_api[:8], key_hash=ApiKey.hash_key(raw_api)
    )
    raw = "mcp_" + _secrets.token_urlsafe(32)
    token = McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret=encrypt_paired_key(raw_api),
        **kw,
    )
    for tool in enabled:
        McpTokenTool.objects.create(token=token, tool=tool)
    return token, raw, raw_api


@override_settings(
    MCP_SERVICE_SECRET=SEAM_SECRET,
    MCP_SEAM_ALLOWED_CIDRS="127.0.0.1/32,::1/128,10.0.0.0/8",
    MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY,
)
class SeamTestCase(TestCase):
    """Shared fixture: a correct seam secret, loopback allowed, real key."""

    def _introspect(self, raw, secret=SEAM_SECRET, remote="127.0.0.1"):
        # RFC-7662 form-encoded body (contract §3) — not multipart, not JSON.
        return self.client.post(
            INTROSPECT_URL,
            data=urlencode({"token": raw}),
            content_type="application/x-www-form-urlencoded",
            headers={"X-MCP-Service-Secret": secret},
            REMOTE_ADDR=remote,
        )

    def _usage(self, calls, secret=SEAM_SECRET, remote="127.0.0.1"):
        return self.client.post(
            USAGE_URL,
            data=json.dumps({"calls": calls}),
            content_type="application/json",
            headers={"X-MCP-Service-Secret": secret},
            REMOTE_ADDR=remote,
        )


class TestIntrospectShape(SeamTestCase):
    """Test 19 — the §3 merged response shape, EXACT key set."""

    def test_introspect_valid_returns_enabled_tools_only(self):
        tools = [
            _make_tool("ci_seam_a"),
            _make_tool("ci_seam_c"),
            _make_tool("ci_seam_b"),
        ]
        token, raw, raw_api = _make_paired_token(enabled=tools)
        # A second token's tools must never bleed into this response.
        other_tool = _make_tool("ci_seam_other")
        _make_paired_token(name="other", enabled=[other_tool])

        resp = self._introspect(raw)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/json")
        body = resp.json()
        # Key set EXACTLY the contract §3 keys — no `tools`, no `scope`,
        # no `revoked` (an oracle on an inactive body).
        # [SUPERSESSION mcp-skills W2, flagged in
        # scratch/mcp_skills/guardian_ledger.md] six -> SEVEN keys: the
        # dated §3 amendment adds `enabled_skills` (sorted ∩ manifest).
        self.assertEqual(
            set(body),
            {
                "active",
                "token_id",
                "client_id",
                "enabled_tools",
                "enabled_skills",
                "upstream_api_key",
                "expires_at",
            },
        )
        self.assertTrue(body["active"])
        self.assertEqual(body["token_id"], token.pk)
        self.assertEqual(body["client_id"], "CI seam token")
        # Enabled tools == this token's enabled rows ∩ is_active, SORTED —
        # and nothing seeded, nothing from the other token.
        self.assertEqual(body["enabled_tools"], ["ci_seam_a", "ci_seam_b", "ci_seam_c"])
        # upstream_api_key IS the decrypted paired raw, present IFF active.
        self.assertEqual(body["upstream_api_key"], raw_api)
        self.assertIsNone(body["expires_at"])  # no expiry → null

        # client_id falls back to the prefix when the label is blank.
        namedless, raw2, _ = _make_paired_token(
            name="", owner=_svc_user("svc-seam-2"), enabled=[tools[0]]
        )
        body2 = self._introspect(raw2).json()
        self.assertEqual(body2["client_id"], namedless.prefix)

        # expires_at is ISO-8601 Z-form when set.
        expires = timezone.now() + timedelta(days=30)
        expiring, raw3, _ = _make_paired_token(
            name="exp", owner=_svc_user("svc-seam-3"), expires_at=expires
        )
        body3 = self._introspect(raw3).json()
        self.assertTrue(body3["expires_at"].endswith("Z"))
        self.assertEqual(
            body3["expires_at"], expires.isoformat().replace("+00:00", "Z")
        )


class TestIntrospectInactiveIdentical(SeamTestCase):
    """Test 20 — byte-identical `{"active": false}` for every refusal cause
    (unknown / revoked / expired / inactive-owner paired key). No existence
    or state oracle (W1/W2; contract §4). [wave-87] the superuser-owner leg
    was RETARGETED to allowed — an admin-owned paired token introspects
    ACTIVE (tests/test_wave87_perm_gateway_seam.py); an admin-owned token
    whose owner is INACTIVE still collapses to this body (is_active leg
    retained)."""

    def test_introspect_active_false_byte_identical_for_unknown_revoked_expired(
        self,
    ):
        revoked, raw_revoked, _ = _make_paired_token(name="rev")
        McpToken.objects.filter(pk=revoked.pk).update(revoked_at=timezone.now())

        expired, raw_expired, _ = _make_paired_token(
            name="exp",
            owner=_svc_user("svc-exp"),
            expires_at=timezone.now() - timedelta(seconds=1),
        )

        responses = [
            self._introspect("mcp_" + _secrets.token_urlsafe(32)),  # unknown
            self._introspect(raw_revoked),
            self._introspect(raw_expired),
        ]
        bodies = {resp.content for resp in responses}
        self.assertEqual(len(bodies), 1, "all refusal bodies byte-identical")
        self.assertEqual(bodies.pop(), b'{"active": false}')
        for resp in responses:
            self.assertEqual(resp.status_code, 200)  # always-200 (RFC-7662)

        # Inactive-owner paired key collapses the same way (ops C2).
        inactive = _svc_user("svc-inactive")
        inactive.is_active = False
        inactive.save()
        _inact_owner, raw_inact, _ = _make_paired_token(name="inact", owner=inactive)
        resp = self._introspect(raw_inact)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'{"active": false}')

        # Revoked paired key likewise (the upstream 403 state machine).
        _pair_revoked, raw_pair, _ = _make_paired_token(name="pairrev")
        ApiKey.objects.filter(pk=_pair_revoked.api_key_id).update(
            revoked_at=timezone.now()
        )
        self.assertEqual(self._introspect(raw_pair).content, b'{"active": false}')


class TestIntrospectNoPrefixOracle(SeamTestCase):
    """Test 21 — lookup is hash-only: another token's prefix + a wrong
    remainder never resolves (the prefix is display-only)."""

    def test_introspect_no_prefix_oracle(self):
        token, _raw, _ = _make_paired_token(name="victim")
        guess = token.prefix + _secrets.token_urlsafe(32)
        self.assertEqual(self._introspect(guess).content, b'{"active": false}')
        self.assertEqual(self._introspect(token.prefix).content, b'{"active": false}')


class TestSeamAuthFailClosed(SeamTestCase):
    """Test 22 — the seam never speaks 401: missing/wrong secret → the one
    generic 403; empty setting never equals; disallowed source → the SAME
    bytes even with a correct secret (internal-only guard, security B2 #4)."""

    def test_introspect_seam_auth_fail_closed(self):
        forbidden = b'{"error": "forbidden"}'

        missing = self._introspect("x", secret="")
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.content, forbidden)

        wrong = self._introspect("x", secret="definitely-not-the-secret")
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(wrong.content, forbidden)
        self.assertEqual(missing.content, wrong.content)

        # FAIL-CLOSED on an unset setting: an empty secret never compares
        # equal — with an empty header AND a junk header alike.
        with self.settings(MCP_SERVICE_SECRET=""):
            for header_value in ("", "anything"):
                resp = self._introspect("x", secret=header_value)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.content, forbidden)

        # Correct secret from a DISALLOWED source → the same generic 403
        # (no correct-guess oracle on the source guard).
        outside = self._introspect("x", secret=SEAM_SECRET, remote="203.0.113.7")
        self.assertEqual(outside.status_code, 403)
        self.assertEqual(outside.content, forbidden)
        self.assertEqual(outside.content, missing.content)


@override_settings(
    MCP_SERVICE_SECRET=SEAM_SECRET,
    MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY,
)
class TestSourceGuardIpv6Mesh(TestCase):
    """[deploy 2026-11-28, prod+staging outage] Railway's private mesh is
    IPv6-ONLY (WireGuard; docs: "We don't support IPv4 private networking") —
    service-to-service traffic arrives from ULA addresses (fc00::/7), never
    RFC1918 v4. The DEFAULT CIDR list (NO MCP_SEAM_ALLOWED_CIDRS override
    here, unlike SeamTestCase) must therefore admit ULA + link-local sources;
    public IPv6 stays refused. Discriminator: junk token from an ADMITTED
    source → 200 {"active": false}; from a refused source → 403 forbidden."""

    def _probe(self, remote):
        return self.client.post(
            INTROSPECT_URL,
            data=urlencode({"token": "x"}),
            content_type="application/x-www-form-urlencoded",
            headers={"X-MCP-Service-Secret": SEAM_SECRET},
            REMOTE_ADDR=remote,
        )

    def test_default_allows_railway_ula_mesh_source(self):
        # fd… lives inside fc00::/7 (ULA) — the space the WireGuard mesh
        # assigns. Before the fix every Railway mesh call 403'd here, which
        # read as a secret mismatch and degraded /health on both envs.
        resp = self._probe("fd5a:1c4:203:2f1::1234")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'{"active": false}')

    def test_default_allows_link_local(self):
        resp = self._probe("fe80::1")
        self.assertEqual(resp.status_code, 200)

    def test_default_still_refuses_public_ipv6(self):
        resp = self._probe("2600:1f18:abcd::42")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.content, b'{"error": "forbidden"}')

    def test_default_allows_cgnat_and_v4_link_local(self):
        # Railway's mesh edge NATs v6 mesh traffic to v4 delivery (this
        # project's django binds gunicorn 0.0.0.0 and still answers
        # .internal curls) — the NAT'd peer presents as CGNAT/link-local.
        for remote in ("100.64.7.7", "169.254.3.4"):
            resp = self._probe(remote)
            self.assertEqual(resp.status_code, 200, remote)
            self.assertEqual(resp.content, b'{"active": false}')

    def test_v4_mapped_private_source_matches_v4_ranges(self):
        # A platform presenting the peer as a v4-mapped v6 address
        # (::ffff:10.1.2.3) must still match the RFC1918 entries — stock
        # ipaddress does NOT cross-match mapped addresses into v4 networks.
        resp = self._probe("::ffff:10.1.2.3")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'{"active": false}')

    def test_v4_mapped_public_source_still_refused(self):
        # The unwrap must not smuggle PUBLIC v4 through as "v6".
        resp = self._probe("::ffff:203.0.113.7")
        self.assertEqual(resp.status_code, 403)

    def test_rfc1918_v4_still_allowed_untouched(self):
        resp = self._probe("172.18.0.9")
        self.assertEqual(resp.status_code, 200)

    def test_override_still_narrows_out_ula(self):
        # An operator-supplied narrow list keeps refusing ULA — the default
        # widening never overrides an explicit setting.
        with self.settings(MCP_SEAM_ALLOWED_CIDRS="127.0.0.1/32,::1/128"):
            resp = self._probe("fd5a:1c4::10")
            self.assertEqual(resp.status_code, 403)

    def test_settings_default_pins_ipv6_ula_ranges(self):
        # Pin the shipped default so the Railway mesh class can't regress:
        # every unroutable range, both families, nothing public.
        raw = str(django_settings.MCP_SEAM_ALLOWED_CIDRS)
        for net in (
            "fc00::/7",
            "fe80::/10",
            "100.64.0.0/10",
            "169.254.0.0/16",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "10.0.0.0/8",
        ):
            self.assertIn(net, raw)


class TestIntrospectKillSwitch(SeamTestCase):
    """Test 23 — a kill-switched catalog row vanishes from enabled_tools
    (the `McpTool.is_active` global switch — preserved win, consistency F8)."""

    def test_introspect_excludes_inactive_catalog_tools(self):
        live = _make_tool("ci_seam_live")
        dead = _make_tool("ci_seam_dead", is_active=False)
        _token, raw, _ = _make_paired_token(enabled=[live, dead])

        body = self._introspect(raw).json()

        self.assertTrue(body["active"])
        self.assertEqual(body["enabled_tools"], ["ci_seam_live"])


class TestIntrospectLeakScan(SeamTestCase):
    """Test 24 — the response leaks nothing about other tenants, other
    tokens, hashes, routes, or internals (D6/W2 pin at the seam)."""

    def test_introspect_leak_scan(self):
        mine, raw_mine, my_api = _make_paired_token(
            enabled=[_make_tool("ci_seam_mine")]
        )
        other_tool = _make_tool("ci_seam_theirs")
        other, _raw_other, other_api = _make_paired_token(
            name="other tenant", enabled=[other_tool]
        )
        # A superuser-owned token exists too — its prefix must not leak.
        _super_tok, _raw_super, _ = _make_paired_token(
            name="super",
            owner=get_user_model().objects.filter(is_superuser=True).first(),
        )

        body = self._introspect(raw_mine).content.decode("utf-8")

        for banned in (
            other.prefix,  # other token prefix
            other_tool.name,  # other token's enabled tool
            other_api,  # OTHER tenant's upstream key
            other.key_hash,
            mine.key_hash,  # hash values
            "api/v1",  # route namespace
            "ci_seam/",  # route patterns
            "jobs/<int",  # partner route shapes
            "localhost",
            "browser_service",
            "postgres",
            "mcp_service",
            "scraper_mcptoken",  # internal table names
        ):
            self.assertNotIn(banned, body, f"leak: {banned!r}")
        # upstream_api_key appears ONLY as the requesting token's pairing.
        self.assertIn(my_api, body)


class TestIntrospectThrottledStamp(SeamTestCase):
    """Test 25 — throttled last_used_at (300s): two immediate introspects
    produce exactly one stamp (query-count pin, mirroring api/auth.py)."""

    def test_introspect_last_used_throttled(self):
        token, raw, _ = _make_paired_token()

        self.assertIsNone(token.last_used_at)
        self._introspect(raw)
        token.refresh_from_db()
        first_stamp = token.last_used_at
        self.assertIsNotNone(first_stamp)

        with CaptureQueriesContext(connection) as ctx:
            self._introspect(raw)
        self.assertEqual(
            [
                q["sql"]
                for q in ctx.captured_queries
                if "UPDATE" in q["sql"].upper()
                and "scraper_mcptoken" in q["sql"].lower()
            ],
            [],
            "second immediate introspect must not re-stamp",
        )
        token.refresh_from_db()
        self.assertEqual(token.last_used_at, first_stamp)


class TestUsageWriteback(SeamTestCase):
    """Test 26 — batch rows land including a failing call and a tools/list
    (`tool="__list__"`); closed field set only (mandate W4; D4 equality)."""

    def test_usage_writeback_rows_including_failure_and_list(self):
        token, _raw, _ = _make_paired_token()
        rows = [
            {
                "token_id": token.pk,
                "tool": "check_site",
                "ok": True,
                "error_class": "",
                "latency_ms": 120,
                "call_id": "req-1",
            },
            {
                "token_id": token.pk,
                "tool": "get_job_status",
                "ok": True,
                "error_class": "",
                "latency_ms": 88,
                "call_id": "req-2",
            },
            {
                "token_id": token.pk,
                "tool": "create_job",
                "ok": True,
                "error_class": "",
                "latency_ms": 9000,
                "call_id": "req-3",
            },
            {
                "token_id": token.pk,
                "tool": "get_job_output",
                "ok": False,
                "error_class": "upstream_error",
                "latency_ms": 2143,
                "call_id": "req-4",
            },
            {
                "token_id": token.pk,
                "tool": "__list__",
                "ok": True,
                "error_class": "",
                "latency_ms": 4,
                "call_id": "req-5",
            },
        ]

        resp = self._usage(rows)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"accepted": 5, "dropped": 0})
        self.assertEqual(McpToolCall.objects.count(), 5)

        fail = McpToolCall.objects.get(call_id="req-4")
        self.assertFalse(fail.ok)
        self.assertEqual(fail.error_class, "upstream_error")

        list_row = McpToolCall.objects.get(call_id="req-5")
        self.assertEqual(list_row.tool, "__list__")  # stored verbatim
        self.assertTrue(list_row.ok)
        # Server-side created_at only — every row carries one.
        self.assertIsNotNone(list_row.created_at)


class TestUsageDropAndCap(SeamTestCase):
    """Tests 27-28 — unknown token / malformed rows are dropped and counted
    (never a 500); a 501-row batch is 413 with ZERO rows written."""

    def test_usage_drops_unknown_token(self):
        token, _raw, _ = _make_paired_token()
        rows = [
            {"token_id": token.pk, "tool": "check_site", "ok": True},
            {"token_id": 987654321, "tool": "check_site", "ok": True},
            {"token_id": token.pk, "ok": True},  # no tool
            {"token_id": token.pk, "tool": "x", "ok": "true"},  # ok str
            "not-even-a-dict",
        ]

        resp = self._usage(rows)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"accepted": 1, "dropped": 4})
        self.assertEqual(McpToolCall.objects.count(), 1)
        self.assertEqual(McpToolCall.objects.get().tool, "check_site")

    def test_usage_batch_cap_413(self):
        token, _raw, _ = _make_paired_token()
        rows = [{"token_id": token.pk, "tool": "get_job_status", "ok": True}] * 501

        resp = self._usage(rows)

        self.assertEqual(resp.status_code, 413)
        self.assertEqual(McpToolCall.objects.count(), 0)


class TestUsageSeamAuth(SeamTestCase):
    """Test 29 — the usage seam speaks the same 403, and writes nothing."""

    def test_usage_seam_auth_required(self):
        token, _raw, _ = _make_paired_token()
        row = [{"token_id": token.pk, "tool": "check_site", "ok": True}]

        for secret in ("", "wrong-secret"):
            resp = self._usage(row, secret=secret)
            self.assertEqual(resp.status_code, 403, secret or "<missing>")
            self.assertEqual(resp.content, b'{"error": "forbidden"}')

        self.assertEqual(McpToolCall.objects.count(), 0)


class TestRevocationZeroGrace(SeamTestCase):
    """Test 30 — revoke → immediate re-introspect is inactive. Server-side
    there is no cache window at all (security M5's Django half)."""

    def test_revocation_zero_grace(self):
        token, raw, _ = _make_paired_token(enabled=[_make_tool("ci_seam_zg")])
        self.assertTrue(self._introspect(raw).json()["active"])

        McpToken.objects.filter(pk=token.pk).update(revoked_at=timezone.now())

        resp = self._introspect(raw)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'{"active": false}')


class _CaptureAll(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


class TestSeamLogDiscipline(SeamTestCase):
    """Test 31 — a full valid introspect round-trip logs neither the raw MCP
    token (request body) nor the upstream key (response body). Security B1's
    demanded log-discipline pin: both secrets flow through this view."""

    def test_seam_log_discipline(self):
        _token, raw, raw_api = _make_paired_token(enabled=[_make_tool("ci_seam_log")])
        capture = _CaptureAll()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            # A probe record proves the net catches everything the app emits
            # during the round trip — the view itself logs NOTHING (the
            # discipline under test), so without the probe "no leaks" could
            # pass on a dead handler. Explicit level: root defaults to
            # WARNING and would otherwise drop the probe before any handler.
            probe = logging.getLogger("ci.seam.probe")
            probe.setLevel(logging.INFO)
            probe.info("net check")
            resp = self._introspect(raw)
        finally:
            root.removeHandler(capture)

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["active"])
        self.assertGreaterEqual(len(capture.records), 1)  # the net was out

        for record in capture.records:
            haystack = (
                record.getMessage()
                + " "
                + str(record.args)
                + " "
                + str(getattr(record, "__dict__", {}))
            )
            self.assertNotIn(raw, haystack, "raw MCP token leaked to logs")
            self.assertNotIn(raw_api, haystack, "upstream key leaked to logs")


@override_settings(RETENTION_DAYS_MCP_TOOL_CALLS=90)
class TestRetentionPurgePiggyback(SeamTestCase):
    """Test 32 — purge_retention sweeps McpToolCall on the
    RETENTION_DAYS_MCP_TOOL_CALLS window and NOTHING else (controller
    ruling; §4.6). Job-independent: a pure created_at window."""

    @staticmethod
    def _aged_call(token, days_old):
        call = McpToolCall.objects.create(token=token, tool="check_site", ok=True)
        McpToolCall.objects.filter(pk=call.pk).update(
            created_at=timezone.now() - timedelta(days=days_old)
        )
        return call

    def test_retention_purge_piggyback(self):
        from scraper import retention

        token, _raw, _ = _make_paired_token()
        fresh = McpToolCall.objects.create(token=token, tool="get_job_status", ok=True)
        old = self._aged_call(token, days_old=91)
        inside = self._aged_call(token, days_old=89)
        # The sweep must not touch anything else in the DB.
        job = ScrapeJob.objects.create(
            url="https://ci.example/x", status=ScrapeJob.STATUS_COMPLETED
        )

        dry = retention.purge_retention(dry_run=True)
        self.assertEqual(dry["mcp_tool_calls_expired"], 1)
        self.assertEqual(McpToolCall.objects.count(), 3)  # preview only

        report = retention.purge_retention()

        self.assertEqual(report["mcp_tool_calls_purged"], 1)
        self.assertFalse(
            McpToolCall.objects.filter(pk=old.pk).exists(), "aged row swept"
        )
        self.assertTrue(McpToolCall.objects.filter(pk=inside.pk).exists())
        self.assertTrue(McpToolCall.objects.filter(pk=fresh.pk).exists())
        self.assertTrue(ScrapeJob.objects.filter(pk=job.pk).exists())
        self.assertEqual(McpToolCall.objects.count(), 2)
