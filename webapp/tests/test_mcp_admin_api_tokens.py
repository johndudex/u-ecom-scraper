"""W2 — MCP admin-plane endpoints 1-5: tokens/ (mint + list), tokens/{id}/
(detail + patch), tokens/{id}/revoke (scratch/mcp_admin_api/plan.md §3 rows
1-5, §6 row 2).

RED-first: written BEFORE the handlers/urlpatterns/mount exist (plan §7 W2) —
every request below 404s until ``scraper/api/mcp_admin.py`` grows its
``urlpatterns`` and ``scraper/urls.py`` mounts ``api/mcp/admin/``.

This module also owns the SHARED D3 authz-negative matrix
(`_assert_authz_negatives`) — the other two W2 suites import it, and this
suite runs it against ALL 13 endpoints.

Secrets discipline: raw opk_/mcp_/pk_ values are NEVER printed in assertion
messages — leaks are reported by prefix only.
"""

import json
import os
import re
import secrets as _secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from scraper.models import (
    ApiKey,
    McpAdminAudit,
    McpToken,
    McpTokenTool,
    McpTool,
)

from .test_mcp_operator_auth import (
    _MCP_RAW_RE,
    _OPS_RAW_RE,
    _PK_RAW_RE,
    _FakeRedis,
    _make_operator_key,
    _make_paired_token,
    _opk_raw,
    _user,
)

ADMIN = "/api/mcp/admin"
TOKENS_URL = f"{ADMIN}/tokens/"

TEST_PAIRING_KEY = Fernet.generate_key().decode()

# House pagination bounds (api/readers.py:260-284 mirror): bad page/page_size
# values → 422 invalid_page_size; an in-range-but-over-the-end page → 422
# invalid_page.
_ROW_KEYS_SELF = {
    "id", "prefix", "name", "service_user", "tool_count", "created_at",
    "expires_at", "last_used_at", "revoked_at", "is_active",
}
_ROW_KEYS_STAFF = _ROW_KEYS_SELF | {"created_by"}

# The 13 wire endpoints (plan §3) — method, path, staff_only, resync-gate.
# Used by the D3 matrix so EVERY endpoint carries the full negative set.
ALL_ENDPOINTS = [
    ("post", f"{TOKENS_URL}", False, False),
    ("get", f"{TOKENS_URL}", False, False),
    ("get", f"{ADMIN}/tokens/1/", False, False),
    ("patch", f"{ADMIN}/tokens/1/", False, False),
    ("post", f"{ADMIN}/tokens/1/revoke", False, False),
    ("get", f"{ADMIN}/tools/", False, False),
    ("get", f"{ADMIN}/tools/1/", False, False),
    ("patch", f"{ADMIN}/tools/1/", True, False),
    ("post", f"{ADMIN}/tools/1/deactivate", True, False),
    ("post", f"{ADMIN}/tools/1/activate", True, False),
    ("post", f"{ADMIN}/tools/resync", True, True),
    ("get", f"{ADMIN}/usage/", False, False),
    ("get", f"{ADMIN}/audit/", True, False),
]


# ── shared helpers (imported by the other W2 suites) ─────────────────────────


def _assert_no_raws(tc, text, context):
    """Serialization sweep: no mcp_/pk_/opk_ raw shape in a response body."""
    for pattern, label in (
        (_OPS_RAW_RE, "opk"),
        (_MCP_RAW_RE, "mcp"),
        (_PK_RAW_RE, "pk"),
    ):
        hits = pattern.findall(text)
        if hits:
            tc.fail(
                f"{label}-shaped raw leaked in a response ({context}): first "
                f"hit prefix {hits[0][:8]}…, {len(hits)} hit(s)"
            )


def _assert_authz_negatives(tc, method, path, *, staff_only=False, resync=False):
    """The D3 negative matrix for ONE endpoint: no credential → 401; garbage
    Bearer / partner pk_ / paired-pk_-of-a-LIVE-token / live mcp_ / X-API-Key →
    401 ALL BYTE-IDENTICAL; revoked operator key → 403; session cookies
    without Bearer → 401; self key on staff-only endpoints → 403;
    non-superuser staff key on resync → 403."""
    suffix = _secrets.token_hex(4)

    partner_owner = _user(f"neg-api-{suffix}")
    raw_pk_solo = "pk_" + _secrets.token_urlsafe(32)
    ApiKey.objects.create(
        user=partner_owner,
        prefix=raw_pk_solo[:8],
        key_hash=ApiKey.hash_key(raw_pk_solo),
    )
    live_svc = _user(f"neg-svc-{suffix}")
    _live_token, raw_mcp, raw_pk_paired = _make_paired_token(
        live_svc, name=f"neg live {suffix}"
    )
    rev_owner = _user(f"neg-rev-{suffix}")
    _rk, raw_revoked = _make_operator_key(rev_owner, revoked_at=timezone.now())
    self_owner = _user(f"neg-self-{suffix}")
    _sk, raw_self = _make_operator_key(self_owner, scope="self")
    staff_owner = _user(f"neg-staff-{suffix}", is_staff=True)
    _tk, raw_staff = _make_operator_key(staff_owner, scope="staff")

    def call(client=None, headers=None):
        c = client or Client()
        kwargs = {"headers": headers or {}}
        if method in ("post", "patch", "put"):
            return getattr(c, method)(
                path,
                data=json.dumps({"name": "ci-neg"}),
                content_type="application/json",
                **kwargs,
            )
        return getattr(c, method)(path, **kwargs)

    missing = call()
    tc.assertEqual(missing.status_code, 401, f"[{method} {path}] no credential")

    cases_401 = {
        "garbage-bearer": {"Authorization": f"Bearer {_opk_raw()}"},
        "partner-apikey-as-bearer": {"Authorization": f"Bearer {raw_pk_solo}"},
        "paired-pk-of-live-token": {"Authorization": f"Bearer {raw_pk_paired}"},
        "live-mcp-bearer": {"Authorization": f"Bearer {raw_mcp}"},
        "x-api-key-header": {"X-API-Key": raw_pk_solo},
    }
    bodies = {missing.content}
    for label, headers in cases_401.items():
        resp = call(headers=headers)
        tc.assertEqual(resp.status_code, 401, f"[{label} on {path}]")
        bodies.add(resp.content)
    tc.assertEqual(
        len(bodies), 1, f"[{path}] all five 401 shapes byte-identical"
    )

    resp = call(headers={"Authorization": f"Bearer {raw_revoked}"})
    tc.assertEqual(resp.status_code, 403, f"[revoked operator key on {path}]")

    session = Client()
    session.login(username=staff_owner.username, password="x")
    resp = call(client=session)
    tc.assertEqual(resp.status_code, 401, f"[session-only on {path}]")
    tc.assertEqual(resp.content, missing.content, "session 401 byte-equal")

    if staff_only:
        resp = call(headers={"Authorization": f"Bearer {raw_self}"})
        tc.assertEqual(
            resp.status_code, 403, f"[self key on staff-only {path}]"
        )
    if resync:
        resp = call(headers={"Authorization": f"Bearer {raw_staff}"})
        tc.assertEqual(
            resp.status_code, 403, f"[non-superuser staff key on {path}]"
        )


def _api_token(user, name="CI token", enabled=(), **kw):
    """Direct-ORM token+paired-ApiKey fixture (list/patch/revoke tests)."""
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
        **kw,
    )
    for tool in enabled:
        McpTokenTool.objects.create(token=token, tool=tool)
    return token, raw, raw_api


def _client_bearer(raw):
    return Client(headers={"Authorization": f"Bearer {raw}"})


class _AdminPlaneCase(TestCase):
    """Common setUp: clear the W1 stamp cache, pair under a real Fernet key."""

    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()


# ── D3: the negative matrix against EVERY endpoint ───────────────────────────


class TestAuthzNegativesEveryEndpoint(_AdminPlaneCase):
    def test_full_matrix_all_13_endpoints(self):
        for method, path, staff_only, resync in ALL_ENDPOINTS:
            with self.subTest(f"{method.upper()} {path}"):
                _assert_authz_negatives(
                    self,
                    method,
                    path,
                    staff_only=staff_only,
                    resync=resync,
                )


# ── endpoint 1: POST tokens/ (mint) ──────────────────────────────────────────


@override_settings(MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY)
class TestMint(_AdminPlaneCase):
    def _post(self, raw_opk, payload=None, **extra):
        body = {} if payload is None else payload
        return self.client.post(
            TOKENS_URL,
            data=json.dumps(body),
            content_type="application/json",
            headers={"Authorization": f"Bearer {raw_opk}"},
            **extra,
        )

    def test_self_mint_forced_user_raw_split_and_note(self):
        owner = _user("mint-self-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        tool = McpTool.objects.create(
            name="ci_mint_default", route="ci/mint/default", description="d",
            enabled_by_default=True,
        )

        resp = self._post(raw, {"name": "CI self pair"})
        self.assertEqual(resp.status_code, 201)
        self.assertIn("no-store", resp.headers.get("Cache-Control", "").lower())

        body = resp.json()
        # Decision 5: self body carries ONLY the mcp_ raw — no pk_-shaped
        # string anywhere in the body, and no raw_paired_key key.
        # [SUPERSESSION mcp-skills W2, flagged in
        # scratch/mcp_skills/guardian_ledger.md] mint 8 -> 9 keys: the body
        # gains `enabled_skills` (mint-parity echo, consistency F7).
        self.assertEqual(
            set(body),
            {
                "id", "prefix", "name", "service_user", "expires_at",
                "enabled_tools", "enabled_skills", "raw_token", "note",
            },
        )
        self.assertEqual(body["service_user"], owner.pk, "user FORCED to owner")
        self.assertEqual(body["name"], "CI self pair")
        self.assertTrue(re.fullmatch(r"mcp_[A-Za-z0-9_-]{43}", body["raw_token"]))
        self.assertEqual(_PK_RAW_RE.findall(resp.content.decode()), [])
        self.assertIn("forwarded by the service", body["note"])

        # The displayed raw IS the credential; the DB never stores it.
        token = McpToken.objects.get(pk=body["id"])
        self.assertEqual(McpToken.hash_key(body["raw_token"]), token.key_hash)
        self.assertEqual(token.prefix, body["raw_token"][:8])
        self.assertEqual(token.api_key.user_id, owner.pk)
        self.assertEqual(token.created_by_id, owner.pk)
        self.assertEqual(token.api_key.label, "mcp-pairing: CI self pair")
        # enabled_tools omitted → pre-check enabled_by_default=True rows —
        # ALL of them, including the migration-seeded partner defaults.
        expected_defaults = sorted(
            McpTool.objects.filter(enabled_by_default=True).values_list(
                "name", flat=True
            )
        )
        self.assertIn(tool.name, expected_defaults)
        self.assertEqual(body["enabled_tools"], expected_defaults)
        self.assertEqual(token.enabled_tools.count(), len(expected_defaults))

        # The cipher round-trips to the paired ApiKey raw (which self never
        # sees) under the DEDICATED key.
        from scraper import mcp_pairing

        decrypted = mcp_pairing.decrypt_paired_secret(token.paired_key_secret)
        self.assertEqual(ApiKey.hash_key(decrypted), token.api_key.key_hash)

        # Audit row with actor + operator prefix.
        audit = McpAdminAudit.objects.get(action=McpAdminAudit.ACTION_MINT_TOKEN)
        self.assertEqual(audit.actor_id, owner.pk)
        self.assertEqual(audit.operator_prefix, _key.prefix)
        self.assertEqual(audit.target, f"mcp_token:{token.pk}")

    def test_self_mint_accepts_own_service_user_value(self):
        owner = _user("mint-selfown-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        resp = self._post(raw, {"service_user": owner.pk})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(McpToken.objects.get().api_key.user_id, owner.pk)

    def test_self_mint_foreign_service_user_403(self):
        owner = _user("mint-foreign-" + _secrets.token_hex(3))
        other = _user("mint-other-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        resp = self._post(raw, {"service_user": other.pk})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(json.loads(resp.content)["code"], "forbidden")
        self.assertEqual(ApiKey.objects.count(), 0, "zero rows")
        self.assertEqual(McpToken.objects.count(), 0, "zero rows")

    def test_staff_mint_chosen_user_both_raws(self):
        staff_owner = _user("mint-staff-" + _secrets.token_hex(3), is_staff=True)
        _key, raw = _make_operator_key(staff_owner, scope="staff")
        svc = _user("mint-svc-" + _secrets.token_hex(3))
        expires = timezone.now() + timedelta(days=30)
        resp = self._post(
            raw,
            {
                "name": "CI staff pair",
                "service_user": svc.pk,
                "expires_at": expires.isoformat(),
            },
        )
        self.assertEqual(resp.status_code, 201)
        self.assertIn("no-store", resp.headers.get("Cache-Control", "").lower())

        body = resp.json()
        self.assertEqual(body["service_user"], svc.pk)
        self.assertTrue(body["expires_at"].endswith("Z"))
        # Staff scope carries BOTH raws; the pk_ raw appears EXACTLY once.
        self.assertIn("raw_paired_key", body)
        self.assertEqual(_PK_RAW_RE.findall(resp.content.decode()), [body["raw_paired_key"]])
        token = McpToken.objects.get(pk=body["id"])
        self.assertEqual(ApiKey.hash_key(body["raw_paired_key"]), token.api_key.key_hash)
        self.assertEqual(token.api_key.user_id, svc.pk)
        self.assertEqual(token.created_by_id, staff_owner.pk)

    def test_staff_mint_omitting_service_user_422(self):
        staff_owner = _user("mint-nosvc-" + _secrets.token_hex(3), is_staff=True)
        _key, raw = _make_operator_key(staff_owner, scope="staff")
        resp = self._post(raw, {"name": "no user"})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(json.loads(resp.content)["code"], "validation_failed")
        self.assertEqual(McpToken.objects.count(), 0)

    def test_staff_mint_refuses_superuser_and_inactive_targets(self):
        staff_owner = _user("mint-bad-" + _secrets.token_hex(3), is_staff=True)
        _key, raw = _make_operator_key(staff_owner, scope="staff")
        superuser = get_user_model().objects.get(username="testadmin")
        inactive = _user("mint-dead-" + _secrets.token_hex(3), is_active=False)
        for label, pk in (
            ("superuser", superuser.pk),
            ("inactive", inactive.pk),
            ("unknown", 10 ** 9),
        ):
            with self.subTest(label=label):
                resp = self._post(raw, {"service_user": pk})
                self.assertEqual(resp.status_code, 422)
                self.assertEqual(
                    json.loads(resp.content)["code"], "validation_failed"
                )
        self.assertEqual(McpToken.objects.count(), 0)
        self.assertEqual(ApiKey.objects.count(), 0)

    def test_unknown_tool_names_422_with_offenders(self):
        owner = _user("mint-badtool-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        McpTool.objects.create(name="ci_known_one", route="ci/known1", description="d")
        resp = self._post(
            raw, {"enabled_tools": ["ci_known_one", "ci_missing_a", "ci_missing_b"]}
        )
        self.assertEqual(resp.status_code, 422)
        body = json.loads(resp.content)
        self.assertEqual(body["code"], "validation_failed")
        self.assertEqual(
            sorted(body["details"]["unknown_tools"]),
            ["ci_missing_a", "ci_missing_b"],
        )
        self.assertEqual(McpToken.objects.count(), 0)

    def test_label_parity_unnamed(self):
        owner = _user("mint-unnamed-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        resp = self._post(raw, {})
        self.assertEqual(resp.status_code, 201)
        token = McpToken.objects.get()
        self.assertEqual(token.api_key.label, "mcp-pairing: (unnamed)")
        self.assertEqual(resp.json()["name"], "")

    def test_double_mint_two_live_pairs_non_idempotent(self):
        owner = _user("mint-twice-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        first = self._post(raw, {"name": "one"})
        second = self._post(raw, {"name": "two"})
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(
            McpToken.objects.filter(revoked_at__isnull=True).count(), 2,
            "retry mints a SECOND live pair (W0 decision 3)",
        )

    def test_cap_fourth_active_pair_409_then_revoke_frees_slot(self):
        staff_owner = _user("mint-cap-" + _secrets.token_hex(3), is_staff=True)
        _key, raw = _make_operator_key(staff_owner, scope="staff")
        svc = _user("mint-capsvc-" + _secrets.token_hex(3))
        for i in range(3):
            resp = self._post(raw, {"name": f"cap{i}", "service_user": svc.pk})
            self.assertEqual(resp.status_code, 201, i)

        fourth = self._post(raw, {"name": "cap3", "service_user": svc.pk})
        self.assertEqual(fourth.status_code, 409)
        body = json.loads(fourth.content)
        self.assertEqual(body["code"], "token_limit_reached")
        self.assertEqual(body["details"]["limit"], 3)
        self.assertEqual(McpToken.objects.count(), 3, "zero rows on refusal")
        self.assertEqual(ApiKey.objects.count(), 3)

        first_id = McpToken.objects.order_by("id").first().pk
        revoke = self.client.post(
            f"{TOKENS_URL}{first_id}/revoke",
            headers={"Authorization": f"Bearer {raw}"},
        )
        self.assertEqual(revoke.status_code, 200)
        after = self._post(raw, {"name": "replacement", "service_user": svc.pk})
        self.assertEqual(after.status_code, 201, "revoke freed the slot")

    def test_atomicity_four_way_rollback_on_audit_failure(self):
        owner = _user("mint-atomic-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        McpTool.objects.create(
            name="ci_atomic_tool", route="ci/atomic", description="d",
            enabled_by_default=True,
        )
        with mock.patch.object(
            McpAdminAudit.objects,
            "create",
            side_effect=RuntimeError("ci audit boom"),
        ):
            resp = self._post(raw, {"name": "atomic"})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(ApiKey.objects.count(), 0, "ApiKey rolled back")
        self.assertEqual(McpToken.objects.count(), 0, "McpToken rolled back")
        self.assertEqual(McpTokenTool.objects.count(), 0, "enablement rolled back")
        self.assertEqual(McpAdminAudit.objects.count(), 0)
        _assert_no_raws(self, resp.content.decode(), "atomicity 500")

    def test_compensating_revoke_on_post_commit_response_failure(self):
        owner = _user("mint-comp-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        from scraper.api import mcp_admin

        real_json_response = mcp_admin.JsonResponse
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("ci post-commit boom")
            return real_json_response(*args, **kwargs)

        with mock.patch.object(mcp_admin, "JsonResponse", flaky):
            resp = self._post(raw, {"name": "compensated"})

        self.assertEqual(resp.status_code, 503)
        # The pair EXISTS (the mint committed) but is revoked + audited — a
        # live pair whose raws were never delivered must not exist.
        token = McpToken.objects.get()
        self.assertIsNotNone(token.revoked_at)
        token.api_key.refresh_from_db()
        self.assertIsNotNone(token.api_key.revoked_at)
        comp = McpAdminAudit.objects.get(
            action=McpAdminAudit.ACTION_REVOKE_TOKEN,
            detail="compensating: post-commit response failure",
        )
        self.assertEqual(comp.target, f"mcp_token:{token.pk}")
        self.assertTrue(
            McpAdminAudit.objects.filter(
                action=McpAdminAudit.ACTION_MINT_TOKEN
            ).exists(),
            "the mint itself completed and is audited",
        )

    def test_fail_closed_pairing_key_503_zero_rows(self):
        owner = _user("mint-nokey-" + _secrets.token_hex(3))
        _key, raw = _make_operator_key(owner, scope="self")
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "MCP_PAIRING_ENCRYPTION_KEY"
        }
        with mock.patch.dict(os.environ, env, clear=True), self.settings(
            MCP_PAIRING_ENCRYPTION_KEY=""
        ):
            resp = self._post(raw, {"name": "unconfigured"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(json.loads(resp.content)["code"], "pairing_not_configured")
        self.assertEqual(ApiKey.objects.count(), 0, "zero rows")
        self.assertEqual(McpToken.objects.count(), 0, "zero rows")

    def test_mint_budget_concurrency_refused_429(self):
        from scraper.api import mcp_admin, ratelimit

        owner = _user("mint-budget-" + _secrets.token_hex(3))
        key, raw = _make_operator_key(owner, scope="self")
        fake = _FakeRedis()
        # Pre-hold THIS key's concurrent-mint slot → the handler's budget
        # check must refuse with the 10s lock TTL as Retry-After.
        fake.store[f"rl:mcpadmin-mint:{key.key_hash[:16]}:lock"] = "1"
        with mock.patch.object(mcp_admin, "_conn", return_value=fake), \
                mock.patch.object(ratelimit, "_conn", return_value=fake):
            resp = self._post(raw, {"name": "budgeted"})
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(json.loads(resp.content)["code"], "rate_limited")
        self.assertEqual(resp["Retry-After"], "10")
        self.assertEqual(McpToken.objects.count(), 0)


@override_settings(MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY)
class TestMintCapRace(TransactionTestCase):
    """Decision 6 race pin: two CONCURRENT mints against a service user at
    cap 2 → exactly one 201 (select_for_update serializes the count check).

    TransactionTestCase (not TestCase): thread connections must see the
    committed fixture rows — a TestCase's wrapping transaction would hide
    them from other connections."""

    def setUp(self):
        from scraper.api import mcp_admin

        mcp_admin._last_used_stamps.clear()

    def test_two_concurrent_mints_exactly_one_succeeds(self):
        from scraper.api import mcp_admin, ratelimit

        User = get_user_model()
        suffix = _secrets.token_hex(4)
        staff_owner = User.objects.create_user(
            f"race-staff-{suffix}", password="x", is_staff=True
        )
        # Two DIFFERENT staff keys (independent mint budgets) so the per-key
        # concurrency lock doesn't answer before the DB race can run.
        _k1, raw1 = _make_operator_key(staff_owner, scope="staff")
        _k2, raw2 = _make_operator_key(staff_owner, scope="staff")
        svc = User.objects.create_user(f"race-svc-{suffix}", password="x")
        for _ in range(2):  # the user sits at cap 2 (cap is 3)
            _api_token(svc, name=f"race pre {suffix}")

        class _AllowRedis:
            def pipeline(self):
                return self

            def incr(self, key):
                return self

            def expire(self, key, seconds):
                return self

            def set(self, key, value, nx=False, ex=None):
                return self

            def execute(self):
                return [1, True, True]

            def delete(self, *keys):
                return len(keys)

        barrier = threading.Barrier(2)

        def mint(raw_opk):
            from django.db import connection

            barrier.wait()
            try:
                client = Client(headers={"Authorization": f"Bearer {raw_opk}"})
                return client.post(
                    TOKENS_URL,
                    data=json.dumps({"name": "race", "service_user": svc.pk}),
                    content_type="application/json",
                ).status_code
            finally:
                connection.close()

        with mock.patch.object(mcp_admin, "_conn", _AllowRedis()), \
                mock.patch.object(ratelimit, "_conn", _AllowRedis()):
            with ThreadPoolExecutor(max_workers=2) as pool:
                # Submit BOTH before collecting: waiting on the first future
                # would deadlock the barrier against main.
                futures = [pool.submit(mint, raw1), pool.submit(mint, raw2)]
                statuses = sorted(f.result() for f in futures)

        self.assertEqual(statuses, [201, 409], "exactly one mint wins the cap")
        self.assertEqual(
            McpToken.objects.filter(
                api_key__user=svc, revoked_at__isnull=True
            ).count(),
            3,
        )


# ── endpoints 2-3: GET tokens/ · GET tokens/{id}/ ────────────────────────────


class TestTokensListDetail(_AdminPlaneCase):
    def setUp(self):
        super().setUp()
        self.suffix = _secrets.token_hex(4)
        self.owner = _user(f"list-self-{self.suffix}")
        _key, self.raw_self = _make_operator_key(self.owner, scope="self")
        self.staff_owner = _user(f"list-staff-{self.suffix}", is_staff=True)
        _skey, self.raw_staff = _make_operator_key(self.staff_owner, scope="staff")
        self.tool_a = McpTool.objects.create(
            name=f"ci_list_a_{self.suffix}", route="ci/list/a", description="d"
        )
        self.tool_b = McpTool.objects.create(
            name=f"ci_list_b_{self.suffix}", route="ci/list/b", description="d"
        )
        self.t_own, _raw, _pk = _api_token(
            self.owner,
            name=f"own token {self.suffix}",
            enabled=[self.tool_a, self.tool_b],
        )
        self.other = _user(f"list-other-{self.suffix}")
        self.t_other, _raw2, _pk2 = _api_token(
            self.other, name=f"other token {self.suffix}"
        )

    def _get(self, path, raw):
        return _client_bearer(raw).get(path)

    def test_self_list_own_only_envelope_and_row_keys(self):
        resp = self._get(TOKENS_URL, self.raw_self)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            set(body), {"tokens", "page", "page_size", "total_items", "total_pages"}
        )
        self.assertEqual(body["page"], 1)
        self.assertEqual(body["page_size"], 20)
        self.assertEqual(body["total_items"], 1)
        self.assertEqual([t["id"] for t in body["tokens"]], [self.t_own.pk])
        row = body["tokens"][0]
        self.assertEqual(set(row), _ROW_KEYS_SELF, "created_by omitted for self")
        self.assertEqual(row["service_user"], self.owner.pk)
        self.assertEqual(row["tool_count"], 2)
        self.assertTrue(row["is_active"])
        self.assertIsNone(row["revoked_at"])

    def test_staff_list_all_rows_carry_created_by(self):
        resp = self._get(TOKENS_URL, self.raw_staff)
        self.assertEqual(resp.status_code, 200)
        ids = {t["id"] for t in resp.json()["tokens"]}
        self.assertIn(self.t_own.pk, ids)
        self.assertIn(self.t_other.pk, ids)
        for row in resp.json()["tokens"]:
            self.assertEqual(set(row), _ROW_KEYS_STAFF)
        own_row = next(
            t for t in resp.json()["tokens"] if t["id"] == self.t_own.pk
        )
        self.assertEqual(own_row["created_by"], self.owner.pk)

    def test_include_revoked_false_hides_revoked(self):
        McpToken.objects.filter(pk=self.t_own.pk).update(revoked_at=timezone.now())
        default = self._get(TOKENS_URL, self.raw_self).json()
        self.assertEqual(default["total_items"], 1, "include_revoked defaults true")
        self.assertIsNotNone(default["tokens"][0]["revoked_at"])
        hidden = self._get(f"{TOKENS_URL}?include_revoked=false", self.raw_self)
        self.assertEqual(hidden.json()["total_items"], 0)

    def test_q_matches_prefix_and_name_staff_username(self):
        from urllib.parse import urlencode

        def q_get(value, raw):
            return self._get(f"{TOKENS_URL}?{urlencode({'q': value})}", raw).json()

        self.assertEqual(
            [t["id"] for t in q_get(self.t_own.prefix, self.raw_self)["tokens"]],
            [self.t_own.pk],
        )
        self.assertEqual(
            [t["id"] for t in q_get(f"own token {self.suffix}", self.raw_self)["tokens"]],
            [self.t_own.pk],
        )
        # Staff ALSO matches created_by__username (A5 search parity).
        self.assertEqual(
            [t["id"] for t in q_get(self.owner.username, self.raw_staff)["tokens"]],
            [self.t_own.pk],
        )
        # Self q never matches other tenants' rows.
        self.assertEqual(
            q_get("other token", self.raw_self)["total_items"], 0
        )

    def test_pagination_bounds(self):
        for i in range(3):
            _api_token(self.owner, name=f"extra {i} {self.suffix}")
        sized = self._get(f"{TOKENS_URL}?page_size=2", self.raw_self).json()
        self.assertEqual(sized["page_size"], 2)
        self.assertEqual(sized["total_items"], 4)
        self.assertEqual(sized["total_pages"], 2)
        page2 = self._get(f"{TOKENS_URL}?page_size=2&page=2", self.raw_self)
        self.assertEqual(page2.status_code, 200)

        over = self._get(f"{TOKENS_URL}?page=999", self.raw_self)
        self.assertEqual(over.status_code, 422)
        self.assertEqual(json.loads(over.content)["code"], "invalid_page")
        for bad in ("0", "101", "abc"):
            with self.subTest(bad=bad):
                resp = self._get(f"{TOKENS_URL}?page_size={bad}", self.raw_self)
                self.assertEqual(resp.status_code, 422)
                self.assertEqual(
                    json.loads(resp.content)["code"], "invalid_page_size"
                )
        bad_page = self._get(f"{TOKENS_URL}?page=abc", self.raw_self)
        self.assertEqual(
            json.loads(bad_page.content)["code"], "invalid_page_size"
        )

    def test_detail_row_plus_enabled_tools(self):
        resp = self._get(f"{TOKENS_URL}{self.t_own.pk}/", self.raw_self)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        # [SUPERSESSION mcp-skills W2, flagged in
        # scratch/mcp_skills/guardian_ledger.md] detail key set gains
        # `enabled_skills` (token_patch returns this builder, so PATCH of
        # skills must echo it — consistency F1/F7).
        self.assertEqual(
            set(body),
            _ROW_KEYS_SELF | {"enabled_tools", "enabled_skills"},
            "self detail omits created_by too",
        )
        self.assertEqual(
            body["enabled_tools"],
            sorted([self.tool_a.name, self.tool_b.name]),
        )

    def test_foreign_id_404_byte_equal_nonexistent(self):
        foreign = self._get(f"{TOKENS_URL}{self.t_other.pk}/", self.raw_self)
        nonexistent = self._get(f"{TOKENS_URL}{10 ** 9}/", self.raw_self)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(nonexistent.status_code, 404)
        self.assertEqual(
            foreign.content,
            nonexistent.content,
            "foreign-owned-id 404 is byte-equal to nonexistent-id 404",
        )

    def test_serialization_never_emits_secrets(self):
        for path in (
            TOKENS_URL,
            f"{TOKENS_URL}{self.t_own.pk}/",
            f"{TOKENS_URL}?q=ci",
        ):
            resp = self._get(path, self.raw_staff)
            text = resp.content.decode()
            for banned in ("key_hash", "paired_key_secret", "api_key"):
                self.assertNotIn(banned, text, f"{banned} in {path}")
            _assert_no_raws(self, text, path)


# ── endpoint 4: PATCH tokens/{id}/ ───────────────────────────────────────────


class TestPatchToken(_AdminPlaneCase):
    def setUp(self):
        super().setUp()
        self.suffix = _secrets.token_hex(4)
        self.owner = _user(f"patch-self-{self.suffix}")
        _key, self.raw_self = _make_operator_key(self.owner, scope="self")
        self.tool_a = McpTool.objects.create(
            name=f"ci_patch_a_{self.suffix}", route="ci/patch/a", description="d"
        )
        self.tool_b = McpTool.objects.create(
            name=f"ci_patch_b_{self.suffix}", route="ci/patch/b", description="d"
        )
        self.token, self.raw_token, _pk = _api_token(
            self.owner, name=f"patchme {self.suffix}", enabled=[self.tool_a]
        )

    def _patch(self, payload, raw=None):
        return _client_bearer(raw or self.raw_self).patch(
            f"{TOKENS_URL}{self.token.pk}/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_allowlist_roundtrip_and_fresh_enabled_at(self):
        before = timezone.now()
        expires = timezone.now() + timedelta(days=14)
        resp = self._patch(
            {
                "name": "renamed",
                "expires_at": expires.isoformat(),
                "enabled_tools": [self.tool_b.name],
                "rogue_key": "silently ignored",
            }
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["name"], "renamed")
        self.assertEqual(body["enabled_tools"], [self.tool_b.name])
        self.assertNotIn("rogue_key", body, "unknown top-level keys ignored")
        self.assertTrue(body["expires_at"].endswith("Z"))

        self.token.refresh_from_db()
        self.assertEqual(self.token.name, "renamed")
        self.assertGreater(self.token.expires_at, expires - timedelta(seconds=5))
        self.assertEqual(
            set(self.token.enabled_tools.values_list("name", flat=True)),
            {self.tool_b.name},
        )
        through = McpTokenTool.objects.get(token=self.token, tool=self.tool_b)
        self.assertGreaterEqual(through.enabled_at, before, "fresh enabled_at stamp")

        audit = McpAdminAudit.objects.get(action=McpAdminAudit.ACTION_PATCH_TOKEN)
        self.assertEqual(audit.actor_id, self.owner.pk)
        self.assertEqual(audit.target, f"mcp_token:{self.token.pk}")

    def test_unknown_enabled_tools_names_422(self):
        resp = self._patch({"enabled_tools": [self.tool_a.name, "ci_no_such_tool"]})
        self.assertEqual(resp.status_code, 422)
        body = json.loads(resp.content)
        self.assertEqual(body["details"]["unknown_tools"], ["ci_no_such_tool"])
        self.assertEqual(
            set(self.token.enabled_tools.values_list("name", flat=True)),
            {self.tool_a.name},
            "unchanged on refusal",
        )

    def test_empty_body_noop(self):
        resp = self._patch({})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["name"], f"patchme {self.suffix}")

    def test_foreign_token_404_byte_equal(self):
        other = _user(f"patch-other-{self.suffix}")
        t_other, _r, _p = _api_token(other, name=f"foreign {self.suffix}")
        foreign = _client_bearer(self.raw_self).patch(
            f"{TOKENS_URL}{t_other.pk}/",
            data=json.dumps({"name": "hijack"}),
            content_type="application/json",
        )
        nonexistent = _client_bearer(self.raw_self).patch(
            f"{TOKENS_URL}{10 ** 9}/",
            data=json.dumps({"name": "hijack"}),
            content_type="application/json",
        )
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(foreign.content, nonexistent.content)
        t_other.refresh_from_db()
        self.assertEqual(t_other.name, f"foreign {self.suffix}")


# ── endpoint 5: POST tokens/{id}/revoke ──────────────────────────────────────


@override_settings(MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY)
class TestRevokeToken(_AdminPlaneCase):
    def setUp(self):
        super().setUp()
        self.suffix = _secrets.token_hex(4)
        self.owner = _user(f"rev-self-{self.suffix}")
        _key, self.raw_self = _make_operator_key(self.owner, scope="self")

    def _mint(self, name="CI rev pair"):
        client = _client_bearer(self.raw_self)
        resp = client.post(
            TOKENS_URL,
            data=json.dumps({"name": name}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        return resp.json()

    def _revoke(self, token_id, raw=None):
        return _client_bearer(raw or self.raw_self).post(
            f"{TOKENS_URL}{token_id}/revoke"
        )

    def test_revoke_cascades_zero_grace(self):
        minted = self._mint()
        token = McpToken.objects.get(pk=minted["id"])

        resp = self._revoke(minted["id"])
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            set(body), {"id", "revoked", "paired_api_key_revoked"}
        )
        self.assertTrue(body["revoked"])
        self.assertTrue(body["paired_api_key_revoked"])

        token.refresh_from_db()
        token.api_key.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)
        self.assertIsNotNone(token.api_key.revoked_at)
        # Zero grace: the next introspect collapses (D6 proof).
        from scraper.api import mcp_seam

        self.assertIsNone(mcp_seam._introspect_token(minted["raw_token"]))
        audit = McpAdminAudit.objects.get(
            action=McpAdminAudit.ACTION_REVOKE_TOKEN,
            target=f"mcp_token:{token.pk}",
        )
        self.assertEqual(audit.actor_id, self.owner.pk)

    def test_revoke_idempotent_single_audit_row(self):
        minted = self._mint()
        first = self._revoke(minted["id"])
        second = self._revoke(minted["id"])
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200, "idempotent 200")
        self.assertTrue(second.json()["revoked"])
        self.assertEqual(
            McpAdminAudit.objects.filter(
                action=McpAdminAudit.ACTION_REVOKE_TOKEN,
                target=f"mcp_token:{minted['id']}",
            ).count(),
            1,
        )

    def test_revoked_tokens_listed_with_revoked_at(self):
        minted = self._mint()
        self._revoke(minted["id"])
        body = _client_bearer(self.raw_self).get(TOKENS_URL).json()
        row = next(t for t in body["tokens"] if t["id"] == minted["id"])
        self.assertIsNotNone(row["revoked_at"])
        self.assertFalse(row["is_active"])

    def test_foreign_revoke_404_byte_equal(self):
        other = _user(f"rev-other-{self.suffix}")
        t_other, _r, _p = _api_token(other, name=f"foreign {self.suffix}")
        foreign = self._revoke(t_other.pk)
        nonexistent = self._revoke(10 ** 9)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(foreign.content, nonexistent.content)
        t_other.refresh_from_db()
        self.assertIsNone(t_other.revoked_at)

    def test_no_delete_route_anywhere(self):
        minted = self._mint()
        for method in ("delete",):
            for path in (
                f"{TOKENS_URL}{minted['id']}/",
                f"{TOKENS_URL}{minted['id']}/revoke",
                TOKENS_URL,
            ):
                resp = getattr(_client_bearer(self.raw_self), method)(path)
                self.assertEqual(resp.status_code, 405, f"{method.upper()} {path}")

    def test_raws_never_reappear_after_mint(self):
        minted = self._mint()
        client = _client_bearer(self.raw_self)
        paths = [
            ("get", TOKENS_URL),
            ("get", f"{TOKENS_URL}{minted['id']}/"),
            ("patch", f"{TOKENS_URL}{minted['id']}/"),
            ("post", f"{TOKENS_URL}{minted['id']}/revoke"),
        ]
        for method, path in paths:
            kwargs = {}
            if method == "patch":
                kwargs = {
                    "data": json.dumps({"name": "sweep"}),
                    "content_type": "application/json",
                }
            resp = getattr(client, method)(path, **kwargs)
            self.assertEqual(resp.status_code, 200, path)
            text = resp.content.decode()
            self.assertNotIn("raw_token", text, path)
            self.assertNotIn("raw_paired_key", text, path)
            _assert_no_raws(self, text, path)

    def test_audit_row_per_mutating_call_with_actor_and_prefix(self):
        from scraper.models import OperatorKey

        minted = self._mint()
        client = _client_bearer(self.raw_self)
        client.patch(
            f"{TOKENS_URL}{minted['id']}/",
            data=json.dumps({"name": "audited"}),
            content_type="application/json",
        )
        self._revoke(minted["id"])

        op_key = OperatorKey.objects.get(owner=self.owner)
        rows = McpAdminAudit.objects.filter(operator_key=op_key)
        self.assertEqual(
            {r.action for r in rows},
            {"mint_token", "patch_token", "revoke_token"},
        )
        for row in rows:
            self.assertEqual(row.actor_id, self.owner.pk)
            self.assertEqual(row.operator_prefix, op_key.prefix)
            _assert_no_raws(self, row.detail, f"audit detail {row.action}")
