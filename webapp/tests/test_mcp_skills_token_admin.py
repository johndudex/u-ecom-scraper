"""mcp-skills W2 suite 6 — ``enabled_skills`` token plane (plan §2 b1, §6).

RED-first: written BEFORE ``McpToken.enabled_skills`` / migration 0058 /
manifest / seam claim / admin mint+PATCH parity exist.

Covers (each pinned against the plan, not against the implementation):
  * manifest shape — the five pinned (name, description) pairs, verbatim;
  * migration 0058 posture — the AddField default is the FULL set and hits
    every row deliberately: revoked rows carry it INERT, an expired-then-
    extended token reactivates FULL (security F3 — ACTUAL behavior, the
    §2-decided posture, not an aspiration);
  * mint parity — omitted ``enabled_skills`` → default-all; explicit list
    accepted; unknown names → 422 WITH the offender list (consistency F7);
  * PATCH — allowlist entry, unknown names 422, unknown TOP-LEVEL keys
    ignored; PATCH on a REVOKED token is an inert row-write (security F9);
  * serializer scoping (consistency F1/F7) — mint 201 + detail carry the
    key; LIST rows NEVER do (absence pinned, keeps ``_ROW_KEYS_*`` green);
  * seam — the ACTIVE introspect body gains exactly the 7th key
    ``enabled_skills`` (sorted ∩ manifest, stale names dropped silently);
    the INACTIVE body stays exactly ``{"active": false}`` (no new oracle);
  * audit rows on skills changes;
  * admin form checkboxes from the manifest, pre-checked default-all;
  * the tools plane (McpTokenTool / tool_count / enabled_tools echo) is
    untouched by every skills operation above.
"""

from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from scraper.mcp_pairing import encrypt_paired_key
from scraper.models import (
    ApiKey,
    McpAdminAudit,
    McpToken,
    McpTokenTool,
    McpTool,
)

SEAM_SECRET = "ci-skills-seam-9c4b1e"
TEST_PAIRING_KEY = Fernet.generate_key().decode()
INTROSPECT_URL = "/api/mcp/introspect/"
ADMIN = "/api/mcp/admin"
TOKENS_URL = f"{ADMIN}/tokens/"

_ROW_KEYS_SELF = {
    "id", "prefix", "name", "service_user", "tool_count", "created_at",
    "expires_at", "last_used_at", "revoked_at", "is_active",
}

PINNED_DESCRIPTIONS = {
    "scraper-new-site-playbook": (
        "Use when the user wants to scrape a site, a list of item URLs, "
        "listing pages, or search results and no job exists yet. The "
        "end-to-end path from pre-checks through input_mode choice, field "
        "specification, and create_job, including both 409 recovery "
        "branches. Start here before the first create_job on a host."
    ),
    "scraper-job-lifecycle-monitoring": (
        "Use after create_job returns, or whenever the user asks whether a "
        "job is done, stuck, or failed. Polling semantics over the "
        "three-state projection: why parked jobs are not failures, sane "
        "cadence and give-up heuristics, mid-run sample peeks, and when "
        "cancel_job is appropriate."
    ),
    "scraper-output-retrieval": (
        "Use when a job is complete (or failed with salvageable data) and "
        "the user wants rows, a sample, the whole file, or the scraper "
        "code. The decision tree over the four artifact tools, their caps, "
        "and the output document shape."
    ),
    "scraper-schema-and-fields": (
        "Use when specifying fields (target_fields, schema_text, or "
        "field_instructions), when asking what a site can provide, or when "
        "output came back missing fields. Input-layer precedence, "
        "validate-first discipline, the discovery ladder, and "
        "declared-unavailable vs missing."
    ),
    "scraper-troubleshooting-and-errors": (
        "Use on any tool error, 401, rate limit, unknown-tool denial, "
        "stalled job, or auth confusion. Action-per-error recovery, not a "
        "bare code table."
    ),
}


def _svc_user(username="svc-skills"):
    User = get_user_model()
    user, _ = User.objects.get_or_create(username=username)
    return user


def _operator_key(owner, scope="self"):
    """A live OperatorKey row + its raw (the admin bearer plane)."""
    from scraper.models import OperatorKey

    raw = "opk_" + __import__("secrets").token_urlsafe(32)
    key = OperatorKey.objects.create(
        owner=owner,
        scope=scope,
        prefix=raw[:8],
        key_hash=OperatorKey.hash_key(raw),
    )
    return key, raw


def _make_paired_token(name="CI skills token", owner=None, **kw):
    """Token with a REAL paired ApiKey + real Fernet cipher (seam-active)."""
    owner = owner if owner is not None else _svc_user()
    raw_api = "pk_" + __import__("secrets").token_urlsafe(32)
    key = ApiKey.objects.create(
        user=owner, prefix=raw_api[:8], key_hash=ApiKey.hash_key(raw_api)
    )
    import secrets as _s

    raw = "mcp_" + _s.token_urlsafe(32)
    token = McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret=encrypt_paired_key(raw_api),
        **kw,
    )
    return token, raw, raw_api


class SkillsManifestTestCase(TestCase):
    def test_manifest_is_the_five_pinned_pairs(self):
        from scraper.mcp_skills import SKILLS_MANIFEST, full_skill_set

        self.assertEqual(
            dict(SKILLS_MANIFEST),
            PINNED_DESCRIPTIONS,
            "manifest drifted from the served frontmatter pins",
        )
        self.assertEqual(
            list(SKILLS_MANIFEST),
            sorted(SKILLS_MANIFEST),
            "manifest ordering must be sorted (the frozen-snapshot idiom)",
        )
        self.assertEqual(full_skill_set(), sorted(PINNED_DESCRIPTIONS))


@override_settings(
    MCP_SERVICE_SECRET=SEAM_SECRET,
    MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY,
)
class MigrationPostureTestCase(TestCase):
    """Security F3: the AddField default hits EVERY row, deliberately."""

    def test_migration_0058_is_plain_addfield_full_default(self):
        mig_dir = Path(__file__).resolve().parents[1] / "scraper" / "migrations"
        files = sorted(p.name for p in mig_dir.glob("0058*.py"))
        self.assertEqual(len(files), 1, files)
        text = files and (mig_dir / files[0]).read_text()
        self.assertIn("enabled_skills", text)
        self.assertIn("full_skill_set", text)
        self.assertNotIn("RunPython", text, "no filtered backfill — by design")
        self.assertNotIn("exclude", text, "revoked/expired rows NOT filtered")

    def test_revoked_row_carries_full_set_and_introspects_inactive(self):
        from scraper.mcp_skills import full_skill_set

        token, raw, _ = _make_paired_token(revoked_at=timezone.now())
        token.refresh_from_db()
        # The field default (what migration 0058 backfilled) is FULL:
        self.assertEqual(token.enabled_skills, full_skill_set())
        body = self._introspect(raw)
        self.assertEqual(body, {"active": False})  # inert, byte-exact

    def test_expired_then_extended_reactivates_full(self):
        from scraper.mcp_skills import full_skill_set

        token, raw, _ = _make_paired_token(
            expires_at=timezone.now() - timedelta(days=1)
        )
        self.assertEqual(self._introspect(raw), {"active": False})
        # Operator extends expiry (PATCH-able) → reactivation is FULL:
        token.expires_at = timezone.now() + timedelta(days=1)
        token.save()
        body = self._introspect(raw)
        self.assertTrue(body["active"])
        self.assertEqual(body["enabled_skills"], full_skill_set())

    def _introspect(self, raw):
        client = Client()
        resp = client.post(
            INTROSPECT_URL,
            data={"token": raw},
            headers={"X-MCP-Service-Secret": SEAM_SECRET},
            REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)
        return resp.json()


@override_settings(
    MCP_SERVICE_SECRET=SEAM_SECRET,
    MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY,
)
class SeamClaimTestCase(TestCase):
    def test_active_body_seven_keys_sorted_intersection(self):
        token, raw, _ = _make_paired_token(
            enabled_skills=[
                "scraper-troubleshooting-and-errors",  # unsorted on purpose
                "scraper-output-retrieval",
                "scraper-retired-name",  # stale → dropped silently
            ]
        )
        resp = self._post(raw)
        body = resp.json()
        self.assertEqual(
            set(body),
            {
                "active", "token_id", "client_id", "enabled_tools",
                "enabled_skills", "upstream_api_key", "expires_at",
            },
            "the §3 amendment is exactly the 7th key",
        )
        self.assertEqual(
            body["enabled_skills"],
            ["scraper-output-retrieval", "scraper-troubleshooting-and-errors"],
        )

    def test_inactive_body_stays_exactly_active_false(self):
        token, raw, _ = _make_paired_token(revoked_at=timezone.now())
        resp = self._post(raw)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'{"active": false}')

    def _post(self, raw):
        client = Client()
        return client.post(
            INTROSPECT_URL,
            data={"token": raw},
            headers={"X-MCP-Service-Secret": SEAM_SECRET},
            REMOTE_ADDR="127.0.0.1",
        )


@override_settings(
    MCP_SERVICE_SECRET=SEAM_SECRET,
    MCP_PAIRING_ENCRYPTION_KEY=TEST_PAIRING_KEY,
)
class MintPatchParityTestCase(TestCase):
    def setUp(self):
        self.owner = _svc_user("svc-skills-admin")
        self.key, self.raw = _operator_key(self.owner)
        self.client = Client()

    def _post(self, body):
        return self.client.post(
            TOKENS_URL,
            data=json_dumps(body),
            content_type="application/json",
            headers={"Authorization": f"Bearer {self.raw}"},
        )

    def _patch(self, token_id, body):
        return self.client.patch(
            f"{TOKENS_URL}{token_id}/",
            data=json_dumps(body),
            content_type="application/json",
            headers={"Authorization": f"Bearer {self.raw}"},
        )

    def _get(self, path):
        return self.client.get(
            path, headers={"Authorization": f"Bearer {self.raw}"}
        )

    def test_mint_omitted_defaults_all_and_echoes(self):
        from scraper.mcp_skills import full_skill_set

        resp = self._post({"name": "skills-default"})
        self.assertEqual(resp.status_code, 201, resp.content[:200])
        body = resp.json()
        self.assertEqual(
            set(body),
            {
                "id", "prefix", "name", "service_user", "expires_at",
                "enabled_tools", "enabled_skills", "raw_token", "note",
            },
            "mint response key set gains enabled_skills (9 keys)",
        )
        self.assertEqual(body["enabled_skills"], full_skill_set())

    def test_mint_explicit_list_accepted_and_echoed(self):
        resp = self._post(
            {
                "name": "skills-subset",
                "enabled_skills": ["scraper-output-retrieval"],
            }
        )
        self.assertEqual(resp.status_code, 201, resp.content[:200])
        self.assertEqual(
            resp.json()["enabled_skills"], ["scraper-output-retrieval"]
        )

    def test_mint_unknown_names_422_with_offenders(self):
        resp = self._post(
            {
                "name": "skills-bogus",
                "enabled_skills": [
                    "scraper-output-retrieval",
                    "scraper-not-a-skill",
                ],
            }
        )
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["code"], "validation_failed")
        self.assertIn("scraper-not-a-skill", body["message"])
        self.assertEqual(
            body.get("details", {}).get("unknown_skills"),
            ["scraper-not-a-skill"],
        )

    def test_patch_allowlist_and_detail_key_set(self):
        token, _, _ = _make_paired_token(owner=self.owner)
        resp = self._patch(
            token.pk,
            {
                "enabled_skills": ["scraper-schema-and-fields"],
                "bogus_top_level": {"ignored": True},
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content[:200])
        body = resp.json()
        self.assertEqual(
            set(body),
            _ROW_KEYS_SELF | {"enabled_tools", "enabled_skills"},
            "detail key set gains enabled_skills",
        )
        self.assertEqual(body["enabled_skills"], ["scraper-schema-and-fields"])

    def test_patch_unknown_names_422(self):
        token, _, _ = _make_paired_token(owner=self.owner)
        resp = self._patch(token.pk, {"enabled_skills": ["scraper-bogus"]})
        self.assertEqual(resp.status_code, 422)
        self.assertIn("scraper-bogus", resp.json()["message"])

    def test_patch_on_revoked_token_is_inert_row_write(self):
        from scraper.mcp_skills import full_skill_set

        token, raw, _ = _make_paired_token(
            owner=self.owner, revoked_at=timezone.now()
        )
        resp = self._patch(
            token.pk, {"enabled_skills": ["scraper-output-retrieval"]}
        )
        self.assertEqual(resp.status_code, 200, resp.content[:200])
        token.refresh_from_db()
        self.assertEqual(
            token.enabled_skills, ["scraper-output-retrieval"]
        )  # the row write happened…
        client = Client()
        seam = client.post(
            INTROSPECT_URL,
            data={"token": raw},
            headers={"X-MCP-Service-Secret": SEAM_SECRET},
            REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(
            seam.json(), {"active": False}
        )  # …and is INERT: revoked is terminal
        self.assertNotEqual(token.enabled_skills, full_skill_set())

    def test_audit_row_written_for_skills_patch(self):
        token, _, _ = _make_paired_token(owner=self.owner)
        self._patch(token.pk, {"enabled_skills": ["scraper-output-retrieval"]})
        row = McpAdminAudit.objects.filter(
            action=McpAdminAudit.ACTION_PATCH_TOKEN,
            target=f"mcp_token:{token.pk}",
        ).latest("pk")
        self.assertIn("enabled_skills", row.detail)

    def test_list_rows_never_carry_enabled_skills(self):
        _make_paired_token(owner=self.owner, name="list-row-probe")
        resp = self._get(TOKENS_URL)
        self.assertEqual(resp.status_code, 200)
        rows = resp.json()["tokens"]
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(set(row), _ROW_KEYS_SELF)  # absence pinned
            self.assertNotIn("enabled_skills", row)

    def test_tools_plane_untouched_by_skills_ops(self):
        McpTool.objects.create(name="ci_skills_tool", enabled_by_default=True)
        resp = self._post({"name": "tools-untouched"})
        self.assertEqual(resp.status_code, 201)
        token = McpToken.objects.get(pk=resp.json()["id"])
        tools_before = sorted(
            token.enabled_tools.values_list("name", flat=True)
        )
        self.assertIn("ci_skills_tool", tools_before)  # default set honored
        before = McpTokenTool.objects.count()
        self._patch(token.pk, {"enabled_skills": ["scraper-output-retrieval"]})
        self.assertEqual(McpTokenTool.objects.count(), before)
        detail = self._get(f"{TOKENS_URL}{token.pk}/").json()
        self.assertEqual(detail["enabled_tools"], tools_before)  # untouched


class AdminFormTestCase(TestCase):
    def test_form_checkboxes_from_manifest_prechecked_all(self):
        from scraper.admin import McpTokenAdminForm
        from scraper.mcp_skills import SKILLS_MANIFEST, full_skill_set

        form = McpTokenAdminForm()
        self.assertEqual(
            [c[0] for c in form.fields["enabled_skills"].choices],
            sorted(SKILLS_MANIFEST),
        )
        self.assertEqual(
            form.initial.get("enabled_skills"), full_skill_set()
        )  # add-form pre-checks everything (default-ON mint posture)
        self.assertFalse(form.fields["enabled_skills"].required)


def json_dumps(obj):
    import json

    return json.dumps(obj)
