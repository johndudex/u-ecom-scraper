"""MCP docs page (W-DOCS, guardian ledger Row 3 — user amendment).

The /mcp/docs/ page: a login-gated end-to-end MCP usage guide. Pins, per the
amendment:

  1. anonymous → login redirect; authenticated → 200.
  2. the five required sections render with stable anchors.
  3. the tool catalog renders FROM THE DB (the 18 migration-seeded partner
     rows; app-surface and deactivated rows never render).
  4. leakage — the ADAPTED D6 vocabulary (Row 3 ruling): the client
     connection URL (localhost:8003/mcp) and the Authorization header NAME
     in snippets are ALLOWED content; internal topology, seam paths, secret
     names, and implementation internals are not.
  5. an "MCP usage docs" link exists from the MCP token admin changelist.
  6. snippets carry PLACEHOLDER tokens only — never a real raw-token shape.
"""

import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from scraper.models import McpTool

# test_views.py idiom — strip the DebugAutoLoginMiddleware so @login_required
# actually sees an AnonymousUser.
NO_AUTO_LOGIN = [m for m in settings.MIDDLEWARE if "DebugAutoLogin" not in m]

# The normative 18 (scraper/mcp_catalog.py SNAPSHOT_PARTNER_TOOLS names;
# wave-84 appended restart_job), pinned here so a seed drift fails THIS
# page's test, not a client's session.
PARTNER_TOOL_NAMES = (
    "check_site",
    "discover_fields",
    "validate_schema",
    "list_extractors",
    "get_extractor",
    "patch_extractor",
    "archive_extractor",
    "unarchive_extractor",
    "create_job",
    "list_jobs",
    "get_job_status",
    "cancel_job",
    "get_job_callback",
    "get_job_sample",
    "get_job_output",
    "download_job_output",
    "get_job_scraper_code",
    "restart_job",
)

REQUIRED_SECTION_ANCHORS = (
    "overview",
    "admin-walkthrough",
    "client-setup",
    "tool-visibility",
    "usage-troubleshooting",
)

# Adapted D6 marker vocabulary (Row 3 ruling): everything the page must never
# say, in ANY casing. The client URL (localhost:8003/mcp) and the literal
# header name "Authorization: Bearer" are allowed content, NOT markers.
FORBIDDEN_MARKERS = (
    "railway.internal",
    "browser-service",
    "browser_service",
    "key_hash",
    "workspace/",
    "scrapers/",
    ".env",
    "MCP_SERVICE_SECRET",
    "MCP_PAIRING_ENCRYPTION_KEY",
    "paired_key_secret",
    "/api/mcp/introspect",
    "/api/mcp/usage",
    "X-API-Key",
    "postgres",
    "redis",
    "celery",
    "Traceback",
    "django:8000",
    "mcp_service:8003",
)

# The shared app shell (scraper/base.html) ships on EVERY app page a wave-16
# CSS comment naming browser_service — inherited chrome, not docs content
# (pre-existing; flagged to the Guardian, outside W-DOCS's authorized diff).
# The FULL vocabulary therefore pins the docs page's OWN markup (the
# mcp-docs-root span); every OTHER marker is additionally pinned page-wide.
CHROME_PREEXISTING_MARKERS = ("browser_service",)

_CONTENT_START = '<div id="mcp-docs-root">'
_CONTENT_END = "<!-- /mcp-docs-root -->"


def _docs_content(body: str) -> str:
    """The docs page's own markup — between its explicit root markers."""
    start = body.index(_CONTENT_START)
    end = body.index(_CONTENT_END)
    return body[start:end]


# The mint idiom's raw shape ("mcp_" + 43 urlsafe chars) — no real-looking
# raw may ever ship inside a docs snippet.
_RAW_MCP_RE = re.compile(r"\bmcp_[A-Za-z0-9_-]{43}\b")

TOKEN_PLACEHOLDER = "mcp_YOUR_TOKEN_HERE"


class TestMcpDocsAccess(TestCase):
    """Amendment guardrail 1 — login-required."""

    @override_settings(MIDDLEWARE=NO_AUTO_LOGIN)
    def test_anonymous_redirected_to_login(self):
        resp = self.client.get(reverse("mcp_docs"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login/", resp["Location"])

    def test_authenticated_gets_200(self):
        resp = self.client.get(reverse("mcp_docs"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "scraper/mcp_docs.html")


class TestMcpDocsSections(TestCase):
    """Amendment 2a-2e — every required section renders with its anchor."""

    def test_required_section_anchors_present(self):
        resp = self.client.get(reverse("mcp_docs"))
        for anchor in REQUIRED_SECTION_ANCHORS:
            with self.subTest(anchor=anchor):
                self.assertContains(resp, f'id="{anchor}"')

    def test_overview_section_content(self):
        resp = self.client.get(reverse("mcp_docs"))
        # 2a — what it is + streamable HTTP + connect-by-URL + protocol note.
        self.assertContains(resp, "MCP server")
        self.assertContains(resp, "streamable HTTP")
        self.assertContains(resp, settings.MCP_PUBLIC_URL)

    def test_admin_walkthrough_section_content(self):
        resp = self.client.get(reverse("mcp_docs"))
        # 2b — the REAL W2 screens: service user + tools + expiry form, the
        # one-time raw screen, the afterwards shuttle, the revoke action,
        # and the paired-key-forwarded note.
        self.assertContains(resp, "Service-account user")
        self.assertContains(resp, "Enabled tools")
        self.assertContains(resp, "Expires")
        self.assertContains(resp, "shown once")
        self.assertContains(resp, "never be recovered")
        self.assertContains(resp, "Revoke")
        self.assertContains(resp, "forwarded by the service")

    def test_client_setup_section_content(self):
        resp = self.client.get(reverse("mcp_docs"))
        # 2c — Claude-style JSON config + generic HTTP client, both showing
        # WHERE the bearer token goes, placeholder tokens only.
        self.assertContains(resp, "mcpServers")
        self.assertContains(resp, "Authorization")
        self.assertContains(resp, f"Bearer {TOKEN_PLACEHOLDER}")
        self.assertContains(resp, "initialize")

    def test_claude_code_workflow_section_content(self):
        resp = self.client.get(reverse("mcp_docs"))
        # The add → verify → use → rotate loop for Claude Code clients
        # (full workflow beyond the one-liner; real-client validated
        # 2026-11-29). Rotation = remove + re-add (headers not editable).
        # [clarity pass 2 supersession] one-liner harmonized with the
        # quickstart (both carry -s user; the bare form no longer appears).
        self.assertContains(resp, "claude mcp add -s user --transport http")
        self.assertContains(resp, "claude mcp list")
        self.assertContains(resp, "/mcp")
        # [critique pass supersession] remove now carries -s user to target
        # the same scope the add used.
        self.assertContains(resp, "claude mcp remove -s user u-ecom-scraper")
        self.assertContains(resp, "-s user")

    def test_tool_visibility_section_content(self):
        resp = self.client.get(reverse("mcp_docs"))
        # 2d — per-token visibility: disabled == nonexistent (by design) +
        # the download cap pointing at the paginated alternative.
        self.assertContains(resp, "indistinguishable")
        self.assertContains(resp, "5 MB")
        self.assertContains(resp, "download_job_output")
        self.assertContains(resp, "get_job_output")

    def test_usage_troubleshooting_section_content(self):
        resp = self.client.get(reverse("mcp_docs"))
        # 2e — usage surface, 401 semantics, revoked/expired immediacy,
        # protocol expectations.
        self.assertContains(resp, "MCP Tool Call")
        self.assertContains(resp, "401")
        self.assertContains(resp, "read-only")
        self.assertContains(resp, "immediately")

    def test_job_state_projection_documented(self):
        resp = self.client.get(reverse("mcp_docs"))
        # The 3-state partner projection (api/state.py): scraper_ready IS
        # success — a client polling for "completed" would hang forever.
        # Verified live 2026-11-29 (job 2085: state=scraper_ready with
        # completed_at + internal_status=completed in the same payload).
        self.assertContains(resp, "Job states")
        self.assertContains(resp, "scraper_ready")
        self.assertContains(resp, "inprogress")
        self.assertContains(resp, "internal_status")
        self.assertContains(resp, "completed_at")

    def test_quickstart_section_for_first_time_users(self):
        resp = self.client.get(reverse("mcp_docs"))
        # [user directive 2026-11-29: "readers are idiots — make them able to
        # understand"] The three-step quickstart: get token → connect once →
        # just ask, with literal example prompts and the token-as-password
        # warning up front.
        self.assertContains(resp, "New here? Three steps")
        self.assertContains(resp, "Get a token")
        self.assertContains(resp, "Just ask — in normal English")
        self.assertContains(resp, "Treat it like a password")

    def test_toc_lists_all_seven_sections(self):
        resp = self.client.get(reverse("mcp_docs"))
        # TOC defect fix (2026-11-29): §7 Skills shipped without a TOC link.
        html = resp.content.decode()
        toc = html.split('class="docs-toc')[1].split("</nav>")[0]
        for anchor in (
            "#overview",
            "#admin-walkthrough",
            "#client-setup",
            "#tool-visibility",
            "#usage-troubleshooting",
            "#admin-api",
            "#skills",
        ):
            self.assertIn(anchor, toc)

    def test_plain_words_and_common_mistakes_present(self):
        resp = self.client.get(reverse("mcp_docs"))
        # Beginner framing + the three classic confusions, stated plainly.
        self.assertContains(resp, "In plain words")
        self.assertContains(resp, "Three mistakes everyone makes once")
        self.assertContains(resp, "As a user you do nothing")

    def test_critique_pass_fixes(self):
        resp = self.client.get(reverse("mcp_docs"))
        # Dual-critique pass (beginner + accuracy): quickstart in TOC with
        # install/start bridge + job-duration expectation; §2 names the
        # enabled_skills field + starter set; WRITE legend; §5 honest cost
        # semantics (convention not gate + the real mitigation) and both
        # 409s named; §3 generic-client relabel + Desktop file path + SSE
        # note; §7 rollout hedge.
        self.assertContains(resp, 'href="#quickstart">Start here')
        self.assertContains(resp, "install it from that link and run")
        self.assertContains(resp, "roughly ten minutes to an hour")
        self.assertContains(resp, "Enabled skills")
        self.assertContains(resp, "safe starter set")
        self.assertContains(resp, "changes things or spends credits")
        self.assertContains(resp, "convention, not a hard gate")
        self.assertContains(resp, "without <code>create_job</code>")
        self.assertContains(resp, "duplicate_running_job")
        self.assertContains(resp, "claude_desktop_config.json")
        self.assertContains(resp, "SSE-framed")

    def test_second_pass_clarity_fixes(self):
        resp = self.client.get(reverse("mcp_docs"))
        # Pass 2: harmonized one-liner (quickstart == §3, both -s user),
        # what-Claude-Code-is pointer, missing-tool → ask-admin path,
        # cost expectations, §6 skip gate.
        body = resp.content.decode()
        # Exactly ONE spelling of the add command across the whole page.
        self.assertEqual(body.count("claude mcp add -s user --transport http"), 2)
        self.assertNotIn(
            "claude mcp add --transport http",
            body.replace("claude mcp add -s user --transport http", ""),
        )
        self.assertContains(resp, "What is Claude Code?")
        self.assertContains(resp, "ask your")
        self.assertContains(resp, "What it costs")
        self.assertContains(resp, "Optional section")

    def test_connection_url_renders_from_setting(self):
        # Real state, not a hardcoded lie: the URL comes from
        # settings.MCP_PUBLIC_URL (local dev default, prod overrides).
        with override_settings(MCP_PUBLIC_URL="https://mcppublic.example.test/mcp"):
            resp = self.client.get(reverse("mcp_docs"))
        self.assertContains(resp, "https://mcppublic.example.test/mcp")


class TestMcpDocsCatalogFromDb(TestCase):
    """Amendment 3 — the catalog enumerates LIVE McpTool rows."""

    def test_eighteen_partner_tools_render_from_db(self):
        seeded = McpTool.objects.filter(source="partner", is_active=True)
        self.assertEqual(seeded.count(), 18)
        resp = self.client.get(reverse("mcp_docs"))
        for name in PARTNER_TOOL_NAMES:
            with self.subTest(tool=name):
                self.assertContains(resp, f"<code>{name}</code>")
        # Descriptions render too (spot-pin one hand-vetted fragment).
        self.assertContains(resp, "already known to the platform")

    def test_app_surface_and_deactivated_rows_do_not_render(self):
        McpTool.objects.create(
            name="ci_app_tool",
            route="ci/app",
            description="CI app tool",
            source=McpTool.SOURCE_APP,
        )
        McpTool.objects.create(
            name="ci_stale_tool",
            route="ci/stale",
            description="CI stale tool",
            is_active=False,
        )
        resp = self.client.get(reverse("mcp_docs"))
        self.assertNotContains(resp, "ci_app_tool")
        self.assertNotContains(resp, "ci_stale_tool")


class TestMcpDocsNoLeakage(TestCase):
    """Amendment guardrail 3 + Row 3 adapted vocabulary."""

    def test_no_internal_markers_in_docs_content(self):
        # Full vocabulary over the page's OWN markup.
        resp = self.client.get(reverse("mcp_docs"))
        content = _docs_content(resp.content.decode("utf-8")).lower()
        for marker in FORBIDDEN_MARKERS:
            with self.subTest(marker=marker):
                self.assertNotIn(marker.lower(), content)

    def test_no_internal_markers_page_wide(self):
        # Every marker NOT already present in the inherited shell must be
        # absent from the ENTIRE rendered document (chrome included).
        resp = self.client.get(reverse("mcp_docs"))
        lowered = resp.content.decode("utf-8").lower()
        page_wide = tuple(
            m for m in FORBIDDEN_MARKERS if m not in CHROME_PREEXISTING_MARKERS
        )
        for marker in page_wide:
            with self.subTest(marker=marker):
                self.assertNotIn(marker.lower(), lowered)

    def test_content_root_markers_present(self):
        # The extraction contract itself: exactly one root bracket pair.
        body = self.client.get(reverse("mcp_docs")).content.decode("utf-8")
        self.assertEqual(body.count(_CONTENT_START), 1)
        self.assertEqual(body.count(_CONTENT_END), 1)

    def test_allowed_client_url_renders(self):
        # Row 3 ruling: the CLIENT connection URL is REQUIRED content — the
        # one localhost shape allowed on the page.
        resp = self.client.get(reverse("mcp_docs"))
        self.assertContains(resp, settings.MCP_PUBLIC_URL)

    def test_placeholder_tokens_only(self):
        resp = self.client.get(reverse("mcp_docs"))
        body = resp.content.decode("utf-8")
        self.assertGreaterEqual(body.count(TOKEN_PLACEHOLDER), 2)
        self.assertIsNone(_RAW_MCP_RE.search(body), "real raw-token shape leaked")


class TestAdminLinksToDocs(TestCase):
    """Amendment 4e — a link to the page exists from the token admin."""

    def test_token_changelist_links_docs_page(self):
        resp = self.client.get(reverse("admin:scraper_mcptoken_changelist"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse("mcp_docs"))
        self.assertContains(resp, "MCP usage docs")


class TestMcpPublicUrlSetting(TestCase):
    """The new client-URL setting — local dev truth, never the internal one."""

    def test_default_is_local_dev_client_url(self):
        self.assertEqual(settings.MCP_PUBLIC_URL, "http://localhost:8003/mcp")
        self.assertNotIn("mcp_service", settings.MCP_PUBLIC_URL)


class TestMcpDocsSkillsSection(TestCase):
    """[mcp-skills W4, suite 8] Section 7 — ADD-only: REQUIRED_SECTION_ANCHORS
    stays untouched (presence-only pins; the drift file is admin-endpoint-
    scoped, so §7 trips nothing existing — consistency F8b)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("docs-skills-user")
        self.client.force_login(self.user)
        self.resp = self.client.get("/mcp/docs/")
        self.body = self.resp.content.decode("utf-8")
        self.content = _docs_content(self.body)

    def test_skills_section_renders_with_the_five_names(self):
        self.assertEqual(self.resp.status_code, 200)
        self.assertIn('id="skills"', self.body)
        for name in (
            "scraper-new-site-playbook",
            "scraper-job-lifecycle-monitoring",
            "scraper-output-retrieval",
            "scraper-schema-and-fields",
            "scraper-troubleshooting-and-errors",
        ):
            self.assertIn(name, self.content)

    def test_skills_section_teaches_visibility_and_degradation(self):
        # The per-token rule + the indistinguishability discipline:
        self.assertIn("enabled_skills", self.content)
        self.assertIn("indistinguishable", self.content)
        self.assertIn("ask the operator", self.content)
        # The degradation note (non-supporting clients):
        self.assertIn("plain resources", self.content)
        # The wire surface:
        self.assertIn("skills/list", self.content)
        self.assertIn("skill://", self.content)

    def test_skills_section_carries_client_support_caveat(self):
        # W0 decision 3: the Claude Code beta gating is DISCLOSED here, in
        # the client-agnostic phrasing — never engineered around.
        self.assertIn("public beta", self.content)
        self.assertIn("v2.1.331", self.content)
        self.assertIn("/login", self.content)
        self.assertIn("not scanned", self.content)

    def test_admin_api_section_still_renders_alongside(self):
        # §7 is additive: the §6 endpoint table (urlconf-rendered) is intact.
        self.assertIn('id="admin-api"', self.body)

    def test_skills_section_is_marker_clean(self):
        for marker in FORBIDDEN_MARKERS:
            if marker in CHROME_PREEXISTING_MARKERS:
                self.assertNotIn(marker, self.content)
            else:
                self.assertNotIn(marker.lower(), self.content.lower())
