"""Wave-86 workstream B — the cross-user read note on the MCP usage docs page.

The /mcp/docs/ page carries a short note inside the EXISTING "Tool
visibility & limits" section (no new TOC anchor — test_mcp_docs_page's
test_toc_lists_all_seven_sections pins seven) documenting the
``all_users`` read-widening switch: which tools carry it, the
``forbidden`` refusal for ordinary tokens, the admin-owner requirement,
and the live per-call pairing check.

[wave-87b RE-TARGET] the "admin-read flag" wording is gone with the
column — the prose now says the token's OWNER must be an administrator.
Mirrors test_mcp_docs_page.py's client pattern (the shared app shell
authenticates the default test client) and re-pins the D6 discipline over
the page's own markup so the new prose stays leakage-clean.
"""

from django.test import TestCase
from django.urls import reverse

# The phrases the note must render (kept in one place so template and
# assertion can't drift apart silently). The third marker pins the
# wave-87b owner-role prose specifically — "administrator" alone already
# renders elsewhere in this section, so it can't discriminate.
NOTE_MARKERS = (
    "all_users",
    "forbidden",
    "owner is an administrator",
)


def _docs_content(body: str) -> str:
    """The docs page's own markup — same extraction contract as
    test_mcp_docs_page.py (between its explicit root markers)."""
    start = body.index('<div id="mcp-docs-root">')
    end = body.index("<!-- /mcp-docs-root -->")
    return body[start:end]


class TestMcpDocsAdminReadNote(TestCase):
    def test_admin_read_note_renders(self):
        resp = self.client.get(reverse("mcp_docs"))
        self.assertEqual(resp.status_code, 200)
        content = _docs_content(resp.content.decode("utf-8"))
        for marker in NOTE_MARKERS:
            with self.subTest(marker=marker):
                self.assertIn(marker, content)

    def test_note_lives_in_tool_visibility_section(self):
        # Additive placement only: the note sits inside section 4, and NO
        # eighth TOC anchor appears (the seven-section TOC pin elsewhere
        # stays untouched by construction).
        resp = self.client.get(reverse("mcp_docs"))
        body = resp.content.decode("utf-8")
        self.assertIn('id="tool-visibility"', body)
        section = body.split('id="tool-visibility"', 1)[1].split("<section", 1)[0]
        for marker in NOTE_MARKERS:
            with self.subTest(marker=marker):
                self.assertIn(marker, section)
        toc = body.split('class="docs-toc')[1].split("</nav>")[0]
        self.assertNotIn("#admin-read", toc)
        self.assertEqual(toc.count('href="#'), 8)  # quickstart + 7 sections

    def test_note_is_marker_clean(self):
        # The adapted D6 vocabulary over the page's own markup — the new
        # prose must never name internals (mirrors the leakage test's
        # closed set, spot-pinning the wave-86 additions).
        resp = self.client.get(reverse("mcp_docs"))
        content = _docs_content(resp.content.decode("utf-8")).lower()
        for marker in (
            "railway.internal",
            "browser_service",
            "key_hash",
            "workspace/",
            "scrapers/",
            "x-api-key",
            "introspect",
        ):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, content)
