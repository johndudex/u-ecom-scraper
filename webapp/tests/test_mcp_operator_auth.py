"""W1 — the MCP operator-key auth plane (scratch/mcp_admin_api/plan.md §2, §6 row 1).

RED-first: written BEFORE ``webapp/scraper/api/mcp_admin.py`` and the
``OperatorKey`` / ``McpAdminAudit`` models exist (plan §7 W1). Per the
``test_mcp_models_admin.py`` convention, everything not-yet-built is imported
LAZILY inside the tests so the red run fails test-by-test instead of dying at
collection.

The resolver/guard is exercised via RequestFactory + DIRECT view invocation of
test-local handlers wrapped in ``operator_view`` — nothing here is mounted in
any urlconf (mounting is W2; D4 forbids touching urlconfs in W1).

Secrets discipline: raw ``opk_``/``mcp_``/``pk_`` values are NEVER printed in
assertion messages — leaks are reported by prefix (first 8 chars) only.
"""

import json
import logging
import re
import secrets as _secrets
import time
from datetime import timedelta
from unittest import mock

from django.contrib import admin as dj_admin
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from scraper.models import ApiKey, McpToken

# The raw shapes (test_mcp_models_admin.py convention): token_urlsafe(32) →
# exactly 43 urlsafe chars after the presentation prefix. {43,} so a longer
# accidental run still trips the net.
_OPS_RAW_RE = re.compile(r"\bopk_[A-Za-z0-9_-]{43,}")
_MCP_RAW_RE = re.compile(r"\bmcp_[A-Za-z0-9_-]{43,}")
_PK_RAW_RE = re.compile(r"\bpk_[A-Za-z0-9_-]{43,}")

_PROBE_PATH = "/api/mcp/admin/_ci_probe/"


# ── fixtures / helpers ────────────────────────────────────────────────────────


def _user(username, **kw):
    User = get_user_model()
    return User.objects.create_user(username, password="x", **kw)


def _opk_raw() -> str:
    return "opk_" + _secrets.token_urlsafe(32)


def _make_operator_key(owner, scope="self", **kw):
    from scraper.models import OperatorKey

    raw = kw.pop("raw", _opk_raw())
    key = OperatorKey.objects.create(
        owner=owner,
        scope=scope,
        prefix=raw[:8],
        key_hash=OperatorKey.hash_key(raw),
        **kw,
    )
    return key, raw


def _make_paired_token(owner, name="opauth fixture"):
    """A LIVE McpToken + paired ApiKey (raws mcp_/pk_) — cipher stand-in: the
    resolver path hashes presented raws and never decrypts."""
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
        paired_key_secret="gAAAA-ci-cipher-stand-in",
    )
    return token, raw, raw_api


_VIEW_CACHE: dict = {}


def _probe_view(scope_required=None, superuser=False):
    """A tiny test-local handler wrapped in the W1 guard — registered NOWHERE
    (direct invocation only; urlconf mounting is W2)."""
    from scraper.api import mcp_admin

    cache_key = ("probe", scope_required, superuser)
    if cache_key not in _VIEW_CACHE:

        @mcp_admin.operator_view(
            ["GET"], scope_required=scope_required, superuser=superuser
        )
        def _handler(request):
            # wave-87: the probe reports the DERIVED scope (pure call-time
            # owner-role derivation) — the stored column is advisory only.
            return JsonResponse(
                {
                    "ok": True,
                    "scope": mcp_admin._derived_scope(request.mcp_admin_owner),
                }
            )

        _VIEW_CACHE[cache_key] = _handler
    return _VIEW_CACHE[cache_key]


def _boom_view():
    from scraper.api import mcp_admin

    if "boom" not in _VIEW_CACHE:

        @mcp_admin.operator_view(["GET"])
        def _handler(request):
            raise RuntimeError("ci boom")

        _VIEW_CACHE["boom"] = _handler
    return _VIEW_CACHE["boom"]


def _call(view, method="get", auth=None, **extra):
    rf = RequestFactory()
    headers = {}
    if auth is not None:
        headers["Authorization"] = auth
    req = getattr(rf, method)(_PROBE_PATH, headers=headers, **extra)
    return view(req)


class _CaptureAll(logging.Handler):
    """Root-net handler — the seam's log-discipline mechanism
    (test_mcp_seam.py:573-618), NOT assertNoLogs: format EVERY record and scan
    the formatted output for raw shapes."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


class _FakeRedis:
    """In-memory stand-in for the shared redis client. Implements exactly the
    command surface the house limiters use (pipeline incr/expire/set-nx +
    delete). TTLs are RECORDED (for assertions) but not enforced — tests are
    instantaneous."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.ops: list[tuple] = []

    def pipeline(self):
        return _FakePipeline(self)

    def delete(self, *keys):
        self.ops.append(("delete", keys))
        removed = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                removed += 1
        return removed


class _FakePipeline:
    def __init__(self, conn):
        self._conn = conn
        self._queue: list[tuple] = []

    def incr(self, key):
        self._queue.append(("incr", key))
        return self

    def expire(self, key, seconds):
        self._queue.append(("expire", key, seconds))
        return self

    def set(self, key, value, nx=False, ex=None):
        self._queue.append(("set", key, value, nx, ex))
        return self

    def execute(self):
        results = []
        for op in self._queue:
            self._conn.ops.append(op)
            if op[0] == "incr":
                value = int(self._conn.store.get(op[1], "0")) + 1
                self._conn.store[op[1]] = str(value)
                results.append(value)
            elif op[0] == "expire":
                results.append(True)
            elif op[0] == "set":
                _, key, value, nx, _ex = op
                if nx and key in self._conn.store:
                    results.append(False)
                else:
                    self._conn.store[key] = value
                    results.append(True)
        return results


def _assert_no_raw_shapes(testcase, haystack: str, context: str):
    """Scan formatted log output for every raw shape; report by PREFIX ONLY
    (secrets discipline — never echo the leaked material)."""
    for pattern, label in (
        (_OPS_RAW_RE, "opk"),
        (_MCP_RAW_RE, "mcp"),
        (_PK_RAW_RE, "pk"),
    ):
        hits = pattern.findall(haystack)
        if hits:
            testcase.fail(
                f"{label}-shaped raw leaked to logs ({context}): "
                f"first hit prefix {hits[0][:8]}…, {len(hits)} hit(s)"
            )


# ── §2.1 credential refusals — 401s ─────────────────────────────────────────


class TestResolverCredentialRefusals(TestCase):
    """Missing / non-Bearer / empty Bearer → the ONE 401; sessions and
    X-API-Key are never consulted (no session fallback on this plane)."""

    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_missing_authorization_header_401(self):
        resp = _call(_probe_view())
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(json.loads(resp.content)["code"], "unauthorized")

    def test_non_bearer_scheme_401(self):
        for scheme in ("Token abc123", "Basic dXNlcjpwYXNz", "ApiKey opk_test"):
            with self.subTest(scheme=scheme.split()[0]):
                resp = _call(_probe_view(), auth=scheme)
                self.assertEqual(resp.status_code, 401, scheme.split()[0])

    def test_bearer_no_token_and_empty_401(self):
        for auth in ("Bearer", "Bearer ", "   Bearer   "):
            with self.subTest(auth=auth.strip() or "<blank>"):
                resp = _call(_probe_view(), auth=auth)
                self.assertEqual(resp.status_code, 401)

    def test_unknown_hash_401_byte_equal_missing(self):
        garbage = _opk_raw()  # plausible shape, never registered
        missing = _call(_probe_view())
        unknown = _call(_probe_view(), auth=f"Bearer {garbage}")
        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(unknown.content, missing.content, "no oracle")

    def test_session_cookie_without_bearer_401(self):
        resp = _call(
            _probe_view(),
            HTTP_COOKIE="sessionid=ci-deadbeef; csrftoken=ci-token",
        )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.content, _call(_probe_view()).content)


class TestCrossPresentationByteEquality(TestCase):
    """D3/consistency-F8 — the FOUR-WAY pin: a valid ``pk_`` ApiKey raw, the
    paired ``pk_`` of a LIVE MCP token minted in this fixture, a live ``mcp_``
    bearer, and garbage are ALL hash misses in the operator table → the SAME
    401 bytes (byte-identical to no-credential too)."""

    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_four_bearers_identical_401_bytes(self):
        owner = _user("svc-4way")
        # A standalone (valid) partner ApiKey raw
        solo_api_raw = "pk_" + _secrets.token_urlsafe(32)
        ApiKey.objects.create(
            user=owner,
            prefix=solo_api_raw[:8],
            key_hash=ApiKey.hash_key(solo_api_raw),
        )
        # A LIVE MCP token + its paired ApiKey
        _token, mcp_raw, paired_pk_raw = _make_paired_token(owner)
        garbage = _opk_raw()

        view = _probe_view()
        responses = {
            "solo_pk": _call(view, auth=f"Bearer {solo_api_raw}"),
            "paired_pk": _call(view, auth=f"Bearer {paired_pk_raw}"),
            "live_mcp": _call(view, auth=f"Bearer {mcp_raw}"),
            "garbage": _call(view, auth=f"Bearer {garbage}"),
            "missing": _call(view),
        }
        bodies = set()
        for name, resp in responses.items():
            self.assertEqual(resp.status_code, 401, name)
            bodies.add(resp.content)
        self.assertEqual(
            len(bodies), 1, "all four shapes must be the SAME 401 bytes"
        )

    def test_valid_partner_api_key_in_x_api_key_header_401(self):
        owner = _user("svc-xheader")
        raw_api = "pk_" + _secrets.token_urlsafe(32)
        ApiKey.objects.create(
            user=owner, prefix=raw_api[:8], key_hash=ApiKey.hash_key(raw_api)
        )
        resp = _call(_probe_view(), HTTP_X_API_KEY=raw_api)
        self.assertEqual(resp.status_code, 401, "X-API-Key is never read here")
        self.assertEqual(resp.content, _call(_probe_view()).content)


class TestResolverStateRefusals(TestCase):
    """The 403 half of the state machine: known-but-dead credentials."""

    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_revoked_operator_key_403(self):
        owner = _user("svc-rev")
        _key, raw = _make_operator_key(owner, revoked_at=timezone.now())
        resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(json.loads(resp.content)["code"], "forbidden")

    def test_owner_inactive_403(self):
        owner = _user("svc-inactive", is_active=False)
        _key, raw = _make_operator_key(owner)
        resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 403)

    def test_legacy_staff_scope_owned_by_plain_user_derives_self(self):
        # wave-87: the stored staff scope is IGNORED in enforcement — a
        # non-admin owner narrows to self-scope (never widens to staff).
        owner = _user("svc-lost-staff")  # is_staff defaults False
        _key, raw = _make_operator_key(owner, scope="staff")
        resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["scope"], "self")
        # …and the staff plane refuses the derived-self key:
        resp = _call(_probe_view(scope_required="staff"), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 403)

    def test_self_scope_superuser_owner_resolves_as_staff(self):
        # wave-87 two-tier: an admin's opk carries the management plane —
        # the former §1.1 self-scope-with-superuser refusal is GONE.
        superuser = get_user_model().objects.get(username="testadmin")
        _key, raw = _make_operator_key(superuser, scope="self")
        resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["scope"], "staff")

    def test_valid_self_scope_key_200(self):
        owner = _user("svc-happy")
        _key, raw = _make_operator_key(owner, scope="self")
        resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["scope"], "self")

    def test_valid_staff_scope_key_200(self):
        # wave-87: a stored staff-scope key owned by a NON-admin staff user
        # derives SELF (scope follows the owner's role, not the column).
        owner = _user("svc-staff", is_staff=True)
        _key, raw = _make_operator_key(owner, scope="staff")
        resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["scope"], "self")


# ── §2.2 guard pipeline — method / scope / superuser gates ───────────────────


class TestGuardGates(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_wrong_method_405(self):
        owner = _user("svc-method")
        _key, raw = _make_operator_key(owner)
        resp = _call(_probe_view(), method="post", auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 405)

    def test_scope_required_staff_refuses_self_key(self):
        owner = _user("svc-selfgate")
        _key, raw = _make_operator_key(owner, scope="self")
        resp = _call(_probe_view(scope_required="staff"), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(json.loads(resp.content)["code"], "forbidden")

    def test_scope_required_staff_allows_superuser_owner_any_stored_scope(self):
        # wave-87: the gate compares the DERIVED scope — a superuser-owned
        # key admits the staff routes under EITHER stored scope value.
        superuser = get_user_model().objects.get(username="testadmin")
        for scope in ("self", "staff"):
            with self.subTest(scope=scope):
                _key, raw = _make_operator_key(superuser, scope=scope)
                resp = _call(
                    _probe_view(scope_required="staff"), auth=f"Bearer {raw}"
                )
                self.assertEqual(resp.status_code, 200)

    def test_superuser_gate_refuses_non_superuser_staff(self):
        owner = _user("svc-notsuper", is_staff=True)
        _key, raw = _make_operator_key(owner, scope="staff")
        resp = _call(_probe_view(superuser=True), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 403)

    def test_superuser_gate_allows_superuser_staff_key(self):
        superuser = get_user_model().objects.get(username="testadmin")
        _key, raw = _make_operator_key(superuser, scope="staff")
        resp = _call(_probe_view(superuser=True), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 200)


# ── §2.1 last_used_at throttle ────────────────────────────────────────────────


class TestLastUsedThrottle(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_two_calls_one_stamp(self):
        from scraper.models import OperatorKey

        owner = _user("svc-throttle")
        key, raw = _make_operator_key(owner)
        view = _probe_view()

        first = _call(view, auth=f"Bearer {raw}")
        self.assertEqual(first.status_code, 200)
        key.refresh_from_db()
        self.assertIsNotNone(key.last_used_at, "first call stamps")

        # Null the stamp server-side, then call again immediately: the
        # 300s per-process guard must suppress a second stamp — the field
        # stays None, proving exactly ONE stamp across two calls.
        OperatorKey.objects.filter(pk=key.pk).update(last_used_at=None)
        second = _call(view, auth=f"Bearer {raw}")
        self.assertEqual(second.status_code, 200)
        key.refresh_from_db()
        self.assertIsNone(key.last_used_at, "second call within 300s: no stamp")

        # Age the guard entry past the window → stamps again.
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps[key.pk] = time.monotonic() - 301
        third = _call(view, auth=f"Bearer {raw}")
        self.assertEqual(third.status_code, 200)
        key.refresh_from_db()
        self.assertIsNotNone(key.last_used_at, "stamps again after 300s")

    def test_db_stamp_within_window_also_suppresses(self):
        """Cross-process belt-and-braces: no dict entry, but the DB stamp is
        fresh → still no re-stamp (house auth.py:37-40 idiom)."""
        from scraper.api import mcp_admin
        from scraper.models import OperatorKey

        owner = _user("svc-throttle2")
        key, raw = _make_operator_key(owner)
        OperatorKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
        mcp_admin._last_used_stamps.clear()  # simulate a cold process

        stamp_calls = []
        real_filter = OperatorKey.objects.filter

        def _spy_filter(*a, **kw):
            qs = real_filter(*a, **kw)
            real_update = qs.update

            def _spy_update(**ukw):
                stamp_calls.append(ukw)
                return real_update(**ukw)

            qs.update = _spy_update
            return qs

        with mock.patch.object(OperatorKey.objects, "filter", _spy_filter):
            resp = _call(_probe_view(), auth=f"Bearer {raw}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(stamp_calls, [], "fresh DB stamp suppresses re-stamp")


# ── §2.2 rate limits — global bucket + mint/resync budgets ───────────────────


class TestGlobalRateLimit(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_over_budget_429_with_retry_after(self):
        from scraper.api import ratelimit

        owner = _user("svc-globalrl")
        key, raw = _make_operator_key(owner)
        fake = _FakeRedis()
        # Pre-fill THIS second's burst window (and the next, in case the
        # second flips between setup and the request) at the burst ceiling —
        # the request's own incr tips it over → 429 + Retry-After.
        now = int(time.time())
        bucket = f"mcpadmin:{key.key_hash[:16]}"
        for sec in (now, now + 1):
            fake.store[f"rl:{bucket}:b:{sec}"] = "30"

        with mock.patch.object(ratelimit, "_conn", return_value=fake):
            resp = _call(_probe_view(), auth=f"Bearer {raw}")

        self.assertEqual(resp.status_code, 429)
        self.assertTrue(resp["Retry-After"], "429 carries Retry-After")
        body = json.loads(resp.content)
        self.assertEqual(body["code"], "rate_limited")
        # The admin bucket is namespaced — never the partner's rl:<hash> or
        # the discover budget's rl:discover:*.
        self.assertTrue(
            all(k.startswith(f"rl:{bucket}") for k in fake.store),
            sorted(fake.store)[:3],
        )


class TestMintResyncBudgets(TestCase):
    """check_mint_rate = 6 rpm + 1 concurrent (lock TTL 10s);
    check_resync_rate = 2 rpm + 1 concurrent (lock TTL 30s) — both with
    release-on-over-budget semantics (ratelimit.py:49-75 pattern)."""

    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_mint_budget_six_rpm_release_and_ttl(self):
        from scraper.api import mcp_admin

        fake = _FakeRedis()
        key_id = "ci-mint-key"
        lock_key = f"rl:mcpadmin-mint:{key_id}:lock"
        with mock.patch.object(mcp_admin, "_conn", return_value=fake):
            for i in range(6):
                self.assertIsNone(mcp_admin.check_mint_rate(key_id), i)
                mcp_admin.release_mint_slot(key_id)

            # 7th in the same minute → over budget; the slot the call just
            # took must be RELEASED (a queued retry is not blocked by a
            # lock held by nobody).
            retry = mcp_admin.check_mint_rate(key_id)
            self.assertIsNotNone(retry)
            self.assertNotIn(lock_key, fake.store, "over-budget releases the slot")

        set_ops = [op for op in fake.ops if op[0] == "set" and op[1] == lock_key]
        self.assertTrue(set_ops, "the lock is acquired via SET NX")
        self.assertEqual(set_ops[0][4], 10, "mint lock TTL is 10s")
        minute_key = f"rl:mcpadmin-mint:{key_id}:m:{int(time.time() // 60)}"
        self.assertEqual(fake.store.get(minute_key), "7")

    def test_mint_concurrent_second_call_waits_ttl(self):
        from scraper.api import mcp_admin

        fake = _FakeRedis()
        key_id = "ci-mint-conc"
        with mock.patch.object(mcp_admin, "_conn", return_value=fake):
            self.assertIsNone(mcp_admin.check_mint_rate(key_id))  # takes lock
            self.assertEqual(
                mcp_admin.check_mint_rate(key_id), 10, "lock busy → TTL wait"
            )
            mcp_admin.release_mint_slot(key_id)
            # Slot freed + count 3 ≤ 6 → budget passes again.
            self.assertIsNone(mcp_admin.check_mint_rate(key_id))

    def test_resync_budget_two_rpm_release_and_ttl(self):
        from scraper.api import mcp_admin

        fake = _FakeRedis()
        key_id = "ci-resync-key"
        lock_key = f"rl:mcpadmin-resync:{key_id}:lock"
        with mock.patch.object(mcp_admin, "_conn", return_value=fake):
            for i in range(2):
                self.assertIsNone(mcp_admin.check_resync_rate(key_id), i)
                mcp_admin.release_resync_slot(key_id)

            retry = mcp_admin.check_resync_rate(key_id)
            self.assertIsNotNone(retry)
            self.assertNotIn(lock_key, fake.store, "over-budget releases the slot")

            # Concurrent: fresh key id, first call takes the 30s lock.
            self.assertIsNone(mcp_admin.check_resync_rate("ci-resync-c2"))
            self.assertEqual(
                mcp_admin.check_resync_rate("ci-resync-c2"),
                30,
                "lock busy → TTL wait",
            )

        set_ops = [op for op in fake.ops if op[0] == "set" and op[1] == lock_key]
        self.assertTrue(set_ops)
        self.assertEqual(set_ops[0][4], 30, "resync lock TTL is 30s")

    def test_budget_keys_never_collide_with_partner_buckets(self):
        from scraper.api import mcp_admin

        fake = _FakeRedis()
        with mock.patch.object(mcp_admin, "_conn", return_value=fake):
            mcp_admin.check_mint_rate("ci-ns")
            mcp_admin.release_mint_slot("ci-ns")
            mcp_admin.check_resync_rate("ci-ns")
            mcp_admin.release_resync_slot("ci-ns")
        self.assertTrue(fake.store)
        for key in fake.store:
            self.assertTrue(
                key.startswith("rl:mcpadmin-mint:")
                or key.startswith("rl:mcpadmin-resync:"),
                key,
            )
            self.assertNotIn(":discover:", key)


# ── §2.2 logging discipline — capture-and-scan (security F9) ─────────────────


class TestLogDiscipline(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_auth_and_admin_mint_cycles_log_no_raws(self):
        """The pin: a capture-all root handler over (a) a full auth request
        cycle where opk_/mcp_/pk_ raws all flow through the resolver, and
        (b) an admin operator-key mint cycle — ZERO raw shapes in ANY
        formatted record. A probe record proves the net is live."""
        from django.urls import reverse

        owner = _user("svc-logpin")
        _key, raw_opk = _make_operator_key(owner)
        _token, raw_mcp, raw_pk = _make_paired_token(owner)

        capture = _CaptureAll()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            probe = logging.getLogger("ci.opauth.probe")
            probe.setLevel(logging.INFO)
            probe.info("net check")

            resp_ok = _call(_probe_view(), auth=f"Bearer {raw_opk}")
            resp_mcp = _call(_probe_view(), auth=f"Bearer {raw_mcp}")
            resp_pk = _call(_probe_view(), auth=f"Bearer {raw_pk}")
            resp_500 = _call(_boom_view(), auth=f"Bearer {raw_opk}")

            # The admin mint cycle: POST the OperatorKey add form.
            mint_resp = self.client.post(
                reverse("admin:scraper_operatorkey_add"),
                {"owner": owner.pk, "scope": "self", "name": "logpin mint"},
            )
        finally:
            root.removeHandler(capture)

        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_mcp.status_code, 401)
        self.assertEqual(resp_pk.status_code, 401)
        self.assertEqual(resp_500.status_code, 500)
        self.assertEqual(mint_resp.status_code, 200)
        minted = _OPS_RAW_RE.findall(mint_resp.content.decode("utf-8"))
        self.assertEqual(len(minted), 1, "mint shows the raw exactly once")

        # The net was out: the probe record was captured.
        self.assertTrue(
            any(r.name == "ci.opauth.probe" for r in capture.records),
            "capture net was not live",
        )

        formatted = "\n".join(
            record.getMessage()
            + " "
            + str(record.args)
            + " "
            + str(getattr(record, "__dict__", {}))
            for record in capture.records
        )
        _assert_no_raw_shapes(self, formatted, "auth + admin mint cycles")

    def test_500_logs_exactly_one_error_line_never_headers(self):
        owner = _user("svc-500")
        _key, raw = _make_operator_key(owner)

        capture = _CaptureAll()
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            probe = logging.getLogger("ci.opauth.probe")
            probe.setLevel(logging.INFO)
            probe.info("net check")
            resp = _call(_boom_view(), auth=f"Bearer {raw}")
        finally:
            root.removeHandler(capture)

        self.assertEqual(resp.status_code, 500)
        body = json.loads(resp.content)
        self.assertEqual(body["code"], "internal_error")
        trace_id = body["details"]["trace_id"]
        self.assertTrue(trace_id)

        error_records = [
            r for r in capture.records if r.levelno >= logging.ERROR
        ]
        self.assertEqual(
            len(error_records), 1, "exactly ONE error line per 500"
        )
        record = error_records[0]
        message = record.getMessage()
        self.assertIn(trace_id, message, "logged trace_id == response trace_id")
        self.assertIn("GET", message)
        self.assertIn(_PROBE_PATH, message)

        # NEVER the raw, NEVER any header content — scan the full record.
        haystack = message + " " + str(record.args) + " " + str(record.__dict__)
        self.assertNotIn(raw, haystack)
        _assert_no_raw_shapes(self, haystack, "the one permitted 500 line")


# ── §1.1 OperatorKey admin — mint surface (decision 8) ───────────────────────


def _post_operator_key_add(client, owner_pk, scope="self", name="ci op key"):
    from django.urls import reverse

    return client.post(
        reverse("admin:scraper_operatorkey_add"),
        {"owner": owner_pk, "scope": scope, "name": name},
    )


class TestOperatorKeyAdminMint(TestCase):
    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_raw_shown_exactly_once_no_store(self):
        from django.urls import reverse
        from scraper.models import OperatorKey

        owner = _user("svc-mint")
        resp = _post_operator_key_add(self.client, owner.pk)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(OperatorKey.objects.count(), 1)
        key = OperatorKey.objects.select_related("owner", "created_by").get()

        body = resp.content.decode("utf-8")
        raws = _OPS_RAW_RE.findall(body)
        self.assertEqual(len(raws), 1, "raw operator key shown EXACTLY once")
        raw = raws[0]
        self.assertEqual(OperatorKey.hash_key(raw), key.key_hash)
        self.assertEqual(key.prefix, raw[:8])
        self.assertEqual(key.owner.pk, owner.pk)
        self.assertEqual(key.scope, "self")
        self.assertEqual(key.created_by.username, "testadmin")
        self.assertIn(
            "no-store", resp.headers.get("Cache-Control", "").lower()
        )

        # …and every later surface shows the prefix only, never the raw.
        for url in (
            reverse("admin:scraper_operatorkey_changelist"),
            reverse("admin:scraper_operatorkey_change", args=[key.pk]),
        ):
            page = self.client.get(url).content.decode("utf-8")
            self.assertNotIn(raw, page, url)

    def test_cap_three_active_then_fourth_refused(self):
        from scraper.models import OperatorKey

        owner = _user("svc-cap")
        for i in range(3):
            resp = _post_operator_key_add(self.client, owner.pk, name=f"k{i}")
            self.assertEqual(resp.status_code, 200, i)
        self.assertEqual(
            OperatorKey.objects.filter(owner=owner, revoked_at__isnull=True).count(),
            3,
        )

        fourth = _post_operator_key_add(self.client, owner.pk, name="k3")
        self.assertEqual(fourth.status_code, 200)  # form re-rendered
        self.assertIn(b"active operator key", fourth.content)
        self.assertEqual(
            OperatorKey.objects.filter(owner=owner).count(), 3, "no 4th row"
        )
        # The refused POST leaks no raw.
        self.assertEqual(_OPS_RAW_RE.findall(fourth.content.decode()), [])

    def test_revoked_key_frees_a_slot(self):
        from django.utils import timezone as tz
        from scraper.models import OperatorKey

        owner = _user("svc-free")
        for _ in range(3):
            _make_operator_key(owner)
        dead = OperatorKey.objects.filter(owner=owner).first()
        OperatorKey.objects.filter(pk=dead.pk).update(revoked_at=tz.now())

        resp = _post_operator_key_add(self.client, owner.pk, name="replacement")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(OperatorKey.objects.filter(owner=owner).count(), 4)
        self.assertEqual(
            OperatorKey.objects.filter(
                owner=owner, revoked_at__isnull=True
            ).count(),
            3,
        )

    def test_superuser_owner_mint_succeeds_stores_derived_staff(self):
        # wave-87: no scope field, no superuser-self refusal — an admin's
        # opk is staff-scope by design (derived), stored for display only.
        from scraper.models import OperatorKey

        superuser = get_user_model().objects.get(username="testadmin")
        resp = _post_operator_key_add(self.client, superuser.pk, scope="self")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(OperatorKey.objects.count(), 1)
        self.assertEqual(
            OperatorKey.objects.get().scope, OperatorKey.SCOPE_STAFF
        )

    def test_legacy_scope_post_value_is_ignored_plain_owner_gets_self(self):
        # wave-87: the form has no scope field — a smuggled staff value in
        # the POST is ignored; the plain owner mints with derived SELF.
        from scraper.models import OperatorKey

        owner = _user("svc-plain")  # not staff
        resp = _post_operator_key_add(self.client, owner.pk, scope="staff")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(OperatorKey.objects.count(), 1)
        self.assertEqual(
            OperatorKey.objects.get().scope, OperatorKey.SCOPE_SELF
        )

    def test_staff_non_superuser_owner_gets_derived_self(self):
        # wave-87: the is_staff user flag no longer grants staff scope —
        # a non-admin staff owner derives SELF.
        from scraper.models import OperatorKey

        owner = _user("svc-staffok", is_staff=True)
        resp = _post_operator_key_add(self.client, owner.pk, scope="staff")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            OperatorKey.objects.get().scope, OperatorKey.SCOPE_SELF
        )

    def test_save_model_rechecks_cap_inside_transaction(self):
        """The race closure: form clean passed, but 3 active keys land before
        save — the in-transaction re-check refuses and NOTHING persists."""
        from django.core.exceptions import ValidationError
        from scraper.admin import OperatorKeyAdmin
        from scraper.models import OperatorKey

        owner = _user("svc-race")
        for _ in range(3):
            _make_operator_key(owner)

        ma = OperatorKeyAdmin(OperatorKey, dj_admin.site)
        rf = RequestFactory()
        req = rf.post("/admin/scraper/operatorkey/add")
        req.user = get_user_model().objects.get(username="testadmin")
        obj = OperatorKey(owner=owner, scope=OperatorKey.SCOPE_SELF, name="race")

        with self.assertRaises(ValidationError):
            ma.save_model(req, obj, form=None, change=False)
        self.assertEqual(OperatorKey.objects.filter(owner=owner).count(), 3)

    def test_has_delete_permission_false_and_revoke_action(self):
        from django.urls import reverse
        from scraper.admin import OperatorKeyAdmin
        from scraper.models import OperatorKey

        owner = _user("svc-revoke")
        key_a, _raw_a = _make_operator_key(owner)
        key_b, _raw_b = _make_operator_key(owner)

        ma = OperatorKeyAdmin(OperatorKey, dj_admin.site)
        rf = RequestFactory()
        req = rf.get("/")
        req.user = get_user_model().objects.get(username="testadmin")
        self.assertFalse(ma.has_delete_permission(req, None))

        resp = self.client.post(
            reverse("admin:scraper_operatorkey_changelist"),
            {"action": "revoke_selected", "_selected_action": [key_a.pk]},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        key_a.refresh_from_db()
        key_b.refresh_from_db()
        self.assertIsNotNone(key_a.revoked_at)
        self.assertIsNone(key_b.revoked_at)

    def test_changelist_columns(self):
        from scraper.admin import OperatorKeyAdmin

        self.assertEqual(
            OperatorKeyAdmin.list_display,
            (
                "prefix",
                "name",
                "owner",
                "scope",
                "created_at",
                "last_used_at",
                "revoked_at",
                "is_active",
            ),
        )


# ── §1.2 McpAdminAudit admin — read-only ──────────────────────────────────────


class TestMcpAdminAuditAdmin(TestCase):
    def test_read_only_triple_and_columns(self):
        from scraper.admin import McpAdminAuditAdmin
        from scraper.models import McpAdminAudit

        ma = McpAdminAuditAdmin(McpAdminAudit, dj_admin.site)
        rf = RequestFactory()
        req = rf.get("/")
        req.user = get_user_model().objects.get(username="testadmin")

        self.assertFalse(ma.has_add_permission(req))
        self.assertFalse(ma.has_change_permission(req, None))
        self.assertFalse(ma.has_delete_permission(req, None))
        self.assertEqual(
            ma.list_display,
            ("created_at", "actor", "operator_prefix", "action", "target"),
        )

    def test_audit_model_closed_action_vocab(self):
        from scraper.models import McpAdminAudit

        choices = {value for value, _label in McpAdminAudit.ACTION_CHOICES}
        self.assertEqual(
            choices,
            {
                "mint_token",
                "patch_token",
                "revoke_token",
                "patch_tool",
                "deactivate_tool",
                "activate_tool",
                "resync_catalog",
            },
        )


# ── §1.2 retention — 365d default, days<=0 disable ───────────────────────────


class TestMcpAdminAuditRetention(TestCase):
    def _audit(self, action="mint_token"):
        from scraper.models import McpAdminAudit

        owner = _user("svc-audit-" + _secrets.token_hex(4))
        key, _raw = _make_operator_key(owner)
        return McpAdminAudit.objects.create(
            actor=owner,
            operator_key=key,
            operator_prefix=key.prefix,
            action=action,
            target="mcp_token:1",
        )

    @staticmethod
    def _age(row, days):
        from scraper.models import McpAdminAudit

        McpAdminAudit.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(days=days)
        )

    @override_settings(RETENTION_DAYS_MCP_ADMIN_AUDIT=365)
    def test_purge_window_and_dry_run_preview(self):
        from scraper import retention
        from scraper.models import McpAdminAudit

        fresh = self._audit()
        old = self._audit()
        self._age(old, 400)
        inside = self._audit()
        self._age(inside, 100)

        dry = retention.purge_retention(dry_run=True)
        self.assertEqual(dry["mcp_admin_audit_expired"], 1)
        self.assertEqual(McpAdminAudit.objects.count(), 3, "preview deletes nothing")

        report = retention.purge_retention()
        self.assertEqual(report["mcp_admin_audit_purged"], 1)
        self.assertFalse(McpAdminAudit.objects.filter(pk=old.pk).exists())
        self.assertTrue(McpAdminAudit.objects.filter(pk=inside.pk).exists())
        self.assertTrue(McpAdminAudit.objects.filter(pk=fresh.pk).exists())

    @override_settings(RETENTION_DAYS_MCP_ADMIN_AUDIT=0)
    def test_days_zero_disables(self):
        from scraper import retention
        from scraper.models import McpAdminAudit

        ancient = self._audit()
        self._age(ancient, 4000)
        report = retention.purge_retention()
        self.assertEqual(report["mcp_admin_audit_purged"], 0)
        self.assertTrue(McpAdminAudit.objects.filter(pk=ancient.pk).exists())

    def test_default_setting_is_365(self):
        from django.conf import settings as dj_settings

        self.assertEqual(dj_settings.RETENTION_DAYS_MCP_ADMIN_AUDIT, 365)
