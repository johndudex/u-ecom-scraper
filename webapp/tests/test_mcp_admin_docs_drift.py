"""W3 §5.3 — /mcp/docs/ admin-section drift pin (plan scratch/mcp_admin_api/
plan.md §5.3, D9: docs lag = FAIL).

Pins, all derived from code (no hand-maintained list):

- (a) urlconf↔spec equality for the admin plane — same derivation as the
      decoupling suite (the duplicate assertion here is INTENTIONAL: this
      is the docs-drift file, that is the catalog file).
- (b) the rendered /mcp/docs/ management section carries EVERY
      (method, path) from admin_endpoint_table() — which itself is built
      from scraper.api.mcp_admin.urlpatterns, so the page cannot rot away
      from the routes.
- (c) reverse() resolves every named admin route (catches renames).
- (d) len(admin_endpoint_table()) == len(scraper.api.mcp_admin.urlpatterns)
      — the fail-closed completeness pin (consistency F9).
- (e) leak-marker scan over the rendered docs content reusing
      test_mcp_docs_page's FORBIDDEN_MARKERS vocabulary (imported, not
      copied — after the guardian G1 supersession it admits the sanctioned
      /api/mcp/admin/* paths); ADDITIONALLY the page contains neither seam
      path (/api/mcp/introspect, /api/mcp/usage).
- (f) guardian G2: the rendered page never contains the literal
      "X-API-Key" — the docs section words the auth contrast as "the
      partner API-key header".
"""
from django.test import TestCase
from django.urls import reverse
from scraper.mcp_catalog import (
    _load_spec_document,
    _spec_operations,
    normalize_route,
    normalize_spec_path,
)

# G1 narrowed the generic "/api/mcp/" marker to these two seam paths; this
# file re-asserts them explicitly so the intent survives any future
# vocabulary edit in test_mcp_docs_page.py.
SEAM_PATHS = ("/api/mcp/introspect", "/api/mcp/usage")


def _admin_surface():
    """(method, normalized-path) set — urlconf side and spec side."""
    from scraper.api import mcp_admin

    prefix = reverse("api_mcp_admin_audit")[: -len("audit/")].rstrip("/")
    urlconf = set()
    for pattern in mcp_admin.urlpatterns:
        for method in pattern.callback.require_methods:
            urlconf.add(
                (method.upper(), prefix + normalize_route(str(pattern.pattern)))
            )
    spec = {
        (method.upper(), normalize_spec_path(path))
        for path, method, _op, _summary, marked in _spec_operations(
            _load_spec_document()
        )
        if marked
    }
    return urlconf, spec


class TestUrlconfSpecEquality(TestCase):
    """(a) — the D9 pin, duplicated here on purpose (this is the docs file)."""

    def test_admin_urlconf_equals_spec(self):
        urlconf, spec = _admin_surface()
        self.assertEqual(urlconf, spec)


class TestDocsSectionRendersTable(TestCase):
    """(b) — every urlconf-derived (method, path) renders on /mcp/docs/."""

    def test_every_endpoint_row_renders(self):
        from scraper.api.mcp_admin import admin_endpoint_table

        resp = self.client.get(reverse("mcp_docs"))
        self.assertEqual(resp.status_code, 200)
        for entry in admin_endpoint_table():
            with self.subTest(path=entry["path"]):
                self.assertContains(resp, entry["path"])
                for method in entry["methods"].split(","):
                    self.assertContains(resp, method.strip())


class TestAdminRoutesResolvable(TestCase):
    """(c) — reverse() succeeds for every named admin route (catches
    renames). Parameterized routes reverse with a dummy value per named
    group, derived from the pattern itself."""

    def test_every_named_route_reverses(self):
        from scraper.api import mcp_admin

        for pattern in mcp_admin.urlpatterns:
            with self.subTest(name=pattern.name):
                kwargs = {
                    group: 1
                    for group in pattern.pattern.regex.groupindex
                }
                self.assertTrue(reverse(pattern.name, kwargs=kwargs))


class TestTableCompleteness(TestCase):
    """(d) — the table is the urlpatterns, nothing more, nothing less."""

    def test_table_len_equals_urlpatterns_len(self):
        from scraper.api import mcp_admin

        self.assertEqual(
            len(mcp_admin.admin_endpoint_table()),
            len(mcp_admin.urlpatterns),
        )

    def test_builder_raises_on_route_without_meta_entry(self):
        """A named route lacking its scope/description entry must RAISE —
        a route can never silently render blank (consistency F9)."""
        from unittest.mock import patch

        from scraper.api import mcp_admin

        class _StubPattern:
            name = "api_mcp_admin_not_a_real_route"
            pattern = "not-a-real-route/"
            callback = mcp_admin.usage_list  # carries require_methods

        with patch.object(mcp_admin, "urlpatterns", [_StubPattern()]):
            with self.assertRaises(KeyError):
                mcp_admin.admin_endpoint_table()


class TestDocsLeakDiscipline(TestCase):
    """(e)+(f) — the imported marker vocabulary + the explicit seam pins +
    the G2 wording pin over the rendered page."""

    def test_no_forbidden_markers_in_docs_content(self):
        from tests.test_mcp_docs_page import FORBIDDEN_MARKERS, _docs_content

        resp = self.client.get(reverse("mcp_docs"))
        content = _docs_content(resp.content.decode("utf-8")).lower()
        for marker in FORBIDDEN_MARKERS:
            with self.subTest(marker=marker):
                self.assertNotIn(marker.lower(), content)

    def test_no_seam_paths_on_page(self):
        resp = self.client.get(reverse("mcp_docs"))
        for seam in SEAM_PATHS:
            with self.subTest(seam=seam):
                self.assertNotContains(resp, seam)

    def test_no_partner_api_key_header_literal(self):
        # Guardian G2: the contrast is worded, never the literal header name.
        resp = self.client.get(reverse("mcp_docs"))
        self.assertNotContains(resp, "X-API-Key")
