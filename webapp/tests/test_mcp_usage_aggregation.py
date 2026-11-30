"""W1 [mcp-dashboard] — ping-free usage aggregation (plan §3, §5).

RED-first: written BEFORE ``webapp/scraper/mcp_usage.py`` exists (plan §6
W1) — the module-level import fails collection until it lands.

"Real calls" = McpToolCall rows whose ``tool`` is NOT one of the three
enumeration sentinels — failures included, and ``skill:<name>`` reads ARE
real usage (plan §1). Ping-ness is by TOOL NAME regardless of ``ok``: a
failing ``__skills_list__`` row is still a ping. Every summary here is
"real calls (enumeration pings excluded)" — the plan §1 presentation rule.
"""

import secrets as _secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from scraper import mcp_usage
from scraper.models import (
    ApiKey,
    McpAdminAudit,
    McpToken,
    McpTool,
    McpToolCall,
    OperatorKey,
)


def _svc_user(username):
    User = get_user_model()
    user, _ = User.objects.get_or_create(username=username)
    return user


def _paired_token(user, name="CI agg token", **kw):
    """Direct-ORM minted pair (ApiKey + McpToken), the ``_api_token``
    idiom (test_mcp_admin_api_tokens.py:178) — nothing in this suite
    decrypts, so the cipher blob is a stand-in."""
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


def _call(token, tool, ok=True, error_class="", age=None, ref=None):
    """Seed one usage row; ``age`` backdates created_at to ``ref - age``
    (the test_mcp_seam.py:630-638 idiom)."""
    row = McpToolCall.objects.create(
        token=token,
        tool=tool,
        ok=ok,
        error_class=error_class,
        latency_ms=10,
        call_id=f"agg-{_secrets.token_hex(6)}",
    )
    if age is not None:
        McpToolCall.objects.filter(pk=row.pk).update(
            created_at=(ref or timezone.now()) - timedelta(days=age)
        )
    return row


# ── PING_TOOL_NAMES exact-tuple pin (REV 2 cons-F7) ──────────────────────────


class TestPingToolNames(TestCase):
    """PING_TOOL_NAMES is EXACTLY the three enumeration sentinels.

    Service-side counterpart pin: ``mcp_service/tests/test_usage_d4.py``
    (sentinel pins at :90, :355, :357, :401) over the write-side constants
    at ``mcp_service/middleware.py:72-84`` — which carries the reciprocal
    cross-reference comment naming this module's home. A unilateral rename
    on either side fails its own suite; the constant cannot drift silently
    (cons-F7: containers stay decoupled — no shared import).
    """

    def test_exact_tuple(self):
        self.assertEqual(
            mcp_usage.PING_TOOL_NAMES,
            ("__list__", "__skills_list__", "__resources_list__"),
        )
        # skill:<name> reads are REAL usage, never pings (plan §1).
        for name in mcp_usage.PING_TOOL_NAMES:
            self.assertFalse(name.startswith("skill:"))


class TestHelpers(TestCase):
    def test_is_ping_tool(self):
        for name in mcp_usage.PING_TOOL_NAMES:
            self.assertTrue(mcp_usage.is_ping_tool(name), name)
        self.assertFalse(mcp_usage.is_ping_tool("check_site"))
        self.assertFalse(mcp_usage.is_ping_tool("skill:playbook"))

    def test_wants_pings(self):
        for yes in ("1", "true", "yes", "TRUE", "Yes", " 1 "):
            self.assertTrue(mcp_usage.wants_pings(yes), yes)
        for no in (None, "", "0", "false", "no", "off"):
            self.assertFalse(mcp_usage.wants_pings(no), repr(no))

    def test_error_family(self):
        self.assertEqual(mcp_usage.error_family("tool_error:-32000"), "tool_error")
        self.assertEqual(mcp_usage.error_family("tool_error"), "tool_error")
        self.assertEqual(mcp_usage.error_family("authz_denied"), "authz_denied")
        self.assertEqual(mcp_usage.error_family(""), "")


# ── Sentinel-name guard (REV 2 sec-F4) ───────────────────────────────────────


class TestSentinelNameGuard(TestCase):
    """The three sentinels are RESERVED names: a catalog tool named exactly
    like one would have its REAL rows hidden by default and purged at 7d —
    silent real-usage loss (the §1 collision class). McpTool.clean()
    rejects them at the full_clean() boundary (deliberately NOT a field
    validators= entry — Django deconstructs validators into migration
    state, and the D10 gate caught the resulting spurious AlterField);
    the rejected set IS mcp_usage.PING_TOOL_NAMES (the check
    lazy-imports the tuple — this loop is the equality pin), and the
    existing regex validator stays untouched."""

    def test_validator_rejects_every_sentinel_name(self):
        for name in mcp_usage.PING_TOOL_NAMES:
            tool = McpTool(name=name, route="ci/agg-sentinel", description="CI guard")
            with self.assertRaises(ValidationError):
                tool.full_clean()

    def test_regular_names_still_pass(self):
        tool = McpTool(
            name="ci_agg_regular", route="ci/agg-regular", description="CI control"
        )
        tool.full_clean()  # no raise


# ── Aggregation fixture (plan §5) ────────────────────────────────────────────


class AggregationCase(TestCase):
    """User A (2 tokens), user B (1), user C (minted pair, ZERO calls) +
    lifecycle seeds: one revoked token, one expired token, one
    expired-then-extended token, a user whose EVERY token is revoked, and
    one ping-only token (REV 2 cons-F4)."""

    def setUp(self):
        self.user_a = _svc_user("agg-a")
        self.user_b = _svc_user("agg-b")
        self.user_c = _svc_user("agg-c")  # minted pair, zero calls
        self.user_revoked_all = _svc_user("agg-revoked-all")
        self.user_expired = _svc_user("agg-expired")
        self.user_extended = _svc_user("agg-extended")
        self.user_ping = _svc_user("agg-ping-only")

        self.token_a1 = _paired_token(self.user_a, name="a1")  # active
        self.token_a2 = _paired_token(self.user_a, name="a2")  # REVOKED
        self.token_b1 = _paired_token(self.user_b, name="b1")  # active
        self.token_c1 = _paired_token(self.user_c, name="c1")  # zero calls
        self.token_d1 = _paired_token(self.user_revoked_all, name="d1")
        self.token_exp = _paired_token(
            self.user_expired,
            name="exp",
            expires_at=timezone.now() - timedelta(days=1),
        )
        # expired-then-extended: moving expires_at to the future
        # reactivates FULL (models.py:863-870 posture) — the drift pin
        # must bite on it.
        self.token_ext = _paired_token(
            self.user_extended,
            name="ext",
            expires_at=timezone.now() - timedelta(days=1),
        )
        McpToken.objects.filter(pk=self.token_ext.pk).update(
            expires_at=timezone.now() + timedelta(days=30)
        )
        self.token_ping = _paired_token(self.user_ping, name="ping-only")

        McpToken.objects.filter(pk__in=[self.token_a2.pk, self.token_d1.pk]).update(
            revoked_at=timezone.now()
        )

        # token_a1 call set. Seed ORDER pins which failing row is newest
        # for last_error_class_by_token: tool_error:-32000 is the newest
        # REAL fail; the failing ping is newer still but excluded by
        # default.
        self.fresh_ok = _call(self.token_a1, "check_site", ok=True)
        self.fresh_fail_plain = _call(
            self.token_a1, "check_site", ok=False, error_class="tool_error"
        )
        self.fresh_fail_code = _call(
            self.token_a1, "check_site", ok=False, error_class="tool_error:-32000"
        )
        self.ping_list_ok = _call(self.token_a1, "__list__", ok=True)
        self.ping_skills_fail = _call(
            self.token_a1, "__skills_list__", ok=False, error_class="authz_denied"
        )
        self.ping_resources_ok = _call(self.token_a1, "__resources_list__", ok=True)
        self.skill_read = _call(self.token_a1, "skill:playbook", ok=True)
        self.call_b = _call(self.token_b1, "get_job_status", ok=True)
        self.ping_only_call = _call(self.token_ping, "__list__", ok=True)

        # Fixed reference: every 30d assertion passes now=ref so the
        # EXACTLY-30d row is deterministic (created_at__gte boundary pin,
        # REV 2 cons-F4).
        self.ref = timezone.now()
        self.row_31d = _call(self.token_a1, "check_site", ok=True, age=31, ref=self.ref)
        self.row_29d = _call(
            self.token_a1, "get_job_status", ok=True, age=29, ref=self.ref
        )
        self.row_30d = _call(self.token_a1, "check_site", ok=True, age=30, ref=self.ref)


class TestPerUserSummary(AggregationCase):
    def test_default_excludes_pings_counts_skill_reads_and_failures(self):
        summary = mcp_usage.per_user_summary(now=self.ref)
        a = summary[self.user_a.pk]
        self.assertEqual(a["username"], "agg-a")
        # 10 rows on token_a1 minus exactly the 3 pings; the skill: read
        # and BOTH real failures are counted.
        self.assertEqual(a["total"], 7)
        self.assertEqual(a["errors"], 2)
        self.assertEqual(a["errors_30d"], 2)
        # The failing __skills_list__ ping is NOT an error under default.
        self.skill_read.refresh_from_db()
        self.assertEqual(a["last_call_at"], self.skill_read.created_at)
        # Other users.
        self.assertEqual(summary[self.user_b.pk]["total"], 1)
        self.assertEqual(summary[self.user_b.pk]["errors"], 0)

    def test_thirty_day_window_boundary_inclusive(self):
        summary = mcp_usage.per_user_summary(now=self.ref)
        a = summary[self.user_a.pk]
        self.assertEqual(a["total"], 7)
        # 31d row OUT, 29d row IN, exactly-30d row IN (gte) -> 6 inside.
        self.assertEqual(a["total_30d"], 6)
        # Same boundary at token grain.
        t = mcp_usage.per_token_summary(now=self.ref)[self.token_a1.pk]
        self.assertEqual(t["total_30d"], 6)

    def test_include_pings_adds_exactly_the_three_pings(self):
        summary = mcp_usage.per_user_summary(include_pings=True, now=self.ref)
        a = summary[self.user_a.pk]
        self.assertEqual(a["total"], 10)  # 7 real + 3 pings
        self.assertEqual(a["total_30d"], 9)
        # Only when pings are included does the failing ping count.
        self.assertEqual(a["errors"], 3)

    def test_zero_call_ping_only_and_all_revoked_users_present(self):
        """Dict completeness (merged view shapes): zero-call user, ping-only
        user, and the all-revoked user are keys — never dropped by the
        grouped query's INNER-join semantics."""
        summary = mcp_usage.per_user_summary(now=self.ref)
        for user in (
            self.user_c,
            self.user_ping,
            self.user_revoked_all,
            self.user_expired,
            self.user_extended,
        ):
            entry = summary[user.pk]
            self.assertEqual(entry["total"], 0, user.username)
            self.assertEqual(entry["errors"], 0)
            self.assertIsNone(entry["last_call_at"])
        for row in mcp_usage.users_with_tokens():
            self.assertIn(row["user_id"], summary)
        self.assertEqual(summary[self.user_c.pk]["username"], "agg-c")


class TestPerTokenSummary(AggregationCase):
    def test_same_math_at_token_grain_and_ping_only_key_present_with_zero(self):
        summary = mcp_usage.per_token_summary(now=self.ref)
        a1 = summary[self.token_a1.pk]
        self.assertEqual((a1["total"], a1["total_30d"], a1["errors"]), (7, 6, 2))
        self.skill_read.refresh_from_db()
        self.assertEqual(a1["last_call_at"], self.skill_read.created_at)
        self.assertEqual(summary[self.token_b1.pk]["total"], 1)
        # REV 2 cons-F4: the ping-only token's key is PRESENT with
        # total == 0 — never null, never absent — under the default.
        ping = summary[self.token_ping.pk]
        self.assertEqual((ping["total"], ping["total_30d"], ping["errors"]), (0, 0, 0))
        self.assertIsNone(ping["last_call_at"])
        # Zero-call tokens (minted pair, revoked) likewise survive.
        for token in (
            self.token_c1,
            self.token_a2,
            self.token_d1,
            self.token_exp,
            self.token_ext,
        ):
            self.assertIn(token.pk, summary)
            self.assertEqual(summary[token.pk]["total"], 0)

    def test_include_pings_token_grain(self):
        summary = mcp_usage.per_token_summary(include_pings=True, now=self.ref)
        self.assertEqual(summary[self.token_a1.pk]["total"], 10)
        self.assertEqual(summary[self.token_ping.pk]["total"], 1)


class TestPerTokenByTool(AggregationCase):
    def test_rows_split_ok_error_and_family_collapse(self):
        rows = {r["tool"]: r for r in mcp_usage.per_token_by_tool(self.token_a1.pk)}
        self.assertEqual(set(rows), {"check_site", "get_job_status", "skill:playbook"})
        for row in rows.values():
            self.assertEqual(
                set(row),
                {"tool", "calls", "errors", "error_families", "error_classes"},
            )
        cs = rows["check_site"]
        self.assertEqual((cs["calls"], cs["errors"]), (5, 2))
        # Families collapse tool_error:-32000 + tool_error -> tool_error
        # (counting both rows), while the RAW classes stay visible in the
        # class bucket.
        self.assertEqual(cs["error_families"], {"tool_error": 2})
        self.assertEqual(cs["error_classes"], {"tool_error": 1, "tool_error:-32000": 1})
        gj = rows["get_job_status"]
        self.assertEqual((gj["calls"], gj["errors"], gj["error_families"]), (1, 0, {}))
        sk = rows["skill:playbook"]
        self.assertEqual((sk["calls"], sk["errors"], sk["error_families"]), (1, 0, {}))

    def test_include_pings_adds_sentinel_tool_rows(self):
        rows = {
            r["tool"]: r
            for r in mcp_usage.per_token_by_tool(self.token_a1.pk, include_pings=True)
        }
        self.assertIn("__list__", rows)
        self.assertIn("__resources_list__", rows)
        sl = rows["__skills_list__"]
        self.assertEqual((sl["calls"], sl["errors"]), (1, 1))
        self.assertEqual(sl["error_families"], {"authz_denied": 1})

    def test_token_filter_first_no_bleed(self):
        rows = mcp_usage.per_token_by_tool(self.token_b1.pk)
        self.assertEqual({r["tool"] for r in rows}, {"get_job_status"})


class TestLastErrorClass(AggregationCase):
    def test_raw_class_of_newest_failing_real_row(self):
        got = mcp_usage.last_error_class_by_token()
        self.assertEqual(got[self.token_a1.pk], "tool_error:-32000")  # RAW
        self.assertNotIn(self.token_b1.pk, got)
        self.assertNotIn(self.token_c1.pk, got)
        # The ping-only token's ping is ok — and pings never count anyway.
        self.assertNotIn(self.token_ping.pk, got)

    def test_include_pings_sees_failing_ping(self):
        got = mcp_usage.last_error_class_by_token(include_pings=True)
        self.assertEqual(got[self.token_a1.pk], "authz_denied")


class TestUsersAndBuckets(AggregationCase):
    def test_users_with_tokens_includes_zero_call_and_all_revoked(self):
        rows = mcp_usage.users_with_tokens()
        ids = {r["user_id"] for r in rows}
        self.assertEqual(
            ids,
            {
                self.user_a.pk,
                self.user_b.pk,
                self.user_c.pk,
                self.user_revoked_all.pk,
                self.user_expired.pk,
                self.user_extended.pk,
                self.user_ping.pk,
            },
        )
        by_id = {r["user_id"]: r["username"] for r in rows}
        self.assertEqual(by_id[self.user_c.pk], "agg-c")

    def test_bucket_annotation_matches_is_active_property(self):
        """The drift pin (plan §3): conditional-Q buckets replicate
        McpToken.is_active — with real revoked, expired, and
        expired-then-extended rows to bite on (REV 2 cons-F4)."""
        counts = mcp_usage.token_counts_per_user(now=self.ref)
        # Exact buckets for the single-token users.
        self.assertEqual(
            counts[self.user_revoked_all.pk],
            {"total": 1, "active": 0, "revoked": 1, "expired": 0},
        )
        self.assertEqual(
            counts[self.user_expired.pk],
            {"total": 1, "active": 0, "revoked": 0, "expired": 1},
        )
        self.assertEqual(
            counts[self.user_extended.pk],
            {"total": 1, "active": 1, "revoked": 0, "expired": 0},
        )
        self.assertEqual(
            counts[self.user_b.pk],
            {"total": 1, "active": 1, "revoked": 0, "expired": 0},
        )
        # user A: one active + one revoked token.
        self.assertEqual(
            counts[self.user_a.pk],
            {"total": 2, "active": 1, "revoked": 1, "expired": 0},
        )
        # Buckets partition the tokens for every user.
        for entry in counts.values():
            self.assertEqual(
                entry["active"] + entry["revoked"] + entry["expired"], entry["total"]
            )
        # annotation == property, per seeded token (each single-token user
        # maps its token's is_active to that user's active bucket 1:1 —
        # revoked, expired, and expired-then-extended all bite).
        single_token_users = {
            self.token_b1: self.user_b,
            self.token_c1: self.user_c,
            self.token_d1: self.user_revoked_all,
            self.token_exp: self.user_expired,
            self.token_ext: self.user_extended,
            self.token_ping: self.user_ping,
        }
        for token, user in single_token_users.items():
            bucket = counts[user.pk]
            self.assertEqual(bucket["total"], 1, token.name)
            token.refresh_from_db()
            self.assertEqual(
                bucket["active"] == 1,
                token.is_active,
                f"{token.name}: annotation vs is_active drift",
            )
        self.token_a1.refresh_from_db()
        self.token_a2.refresh_from_db()
        self.assertTrue(self.token_a1.is_active)
        self.assertFalse(self.token_a2.is_active)


class TestOperatorOverview(TestCase):
    def test_operator_card_shapes(self):
        owner = _svc_user("agg-op-owner")
        other = _svc_user("agg-op-other")
        none = _svc_user("agg-op-none")
        k1 = OperatorKey.objects.create(
            owner=owner,
            name="staff key",
            prefix="opk_aa1",
            key_hash="a" * 64,
            scope=OperatorKey.SCOPE_STAFF,
        )
        k2 = OperatorKey.objects.create(
            owner=other,
            name="self key",
            prefix="opk_bb2",
            key_hash="b" * 64,
            scope=OperatorKey.SCOPE_SELF,
        )
        McpAdminAudit.objects.create(
            actor=owner,
            operator_key=k1,
            operator_prefix=k1.prefix,
            action=McpAdminAudit.ACTION_MINT_TOKEN,
            target="mcp_token:1",
        )
        second = McpAdminAudit.objects.create(
            actor=owner,
            operator_key=k1,
            operator_prefix=k1.prefix,
            action=McpAdminAudit.ACTION_REVOKE_TOKEN,
            target="mcp_token:1",
        )
        McpAdminAudit.objects.create(
            actor=other,
            operator_key=k2,
            operator_prefix=k2.prefix,
            action=McpAdminAudit.ACTION_MINT_TOKEN,
            target="mcp_token:2",
        )

        got = mcp_usage.operator_overview()

        self.assertEqual(
            {k["name"] for k in got["operator_keys"]}, {"staff key", "self key"}
        )
        owner_row = next(k for k in got["operator_keys"] if k["owner_id"] == owner.pk)
        self.assertEqual(owner_row["owner_username"], "agg-op-owner")
        self.assertEqual(owner_row["scope"], OperatorKey.SCOPE_STAFF)
        self.assertEqual(got["audit_by_actor"][owner.pk]["n"], 2)
        self.assertEqual(got["audit_by_actor"][owner.pk]["last"], second.created_at)
        self.assertEqual(got["audit_by_actor"][other.pk]["n"], 1)
        self.assertNotIn(none.pk, got["audit_by_actor"])
