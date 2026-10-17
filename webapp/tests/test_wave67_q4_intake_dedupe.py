"""[wave-67 Q4 part 2] Parked-site dedupe — 422 with a force escape.

Plan line: "Same-host+scope+page_type+input dedupe ≤30min → 422 with
override escape (wave-65 F2 idiom)."

An admission-parked row younger than 30min means the wall is MINUTES old —
a second submission would just queue another doomed job behind it (the
doomed census burned avg 191min of queue per walled job). Both submission
lanes (UI intake + Partner API) refuse with the parked job id; the user
can still force through, which stamps ``admission_override`` so the
runtime admission gate never parks that generation.

Host comparator is the pipeline's own ``registrable_of`` rule (wave-32 B3):
subdomains + www are the SAME domain.
"""

import os
import sys
import time
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from django.test import Client, TestCase  # noqa: E402
from django.urls import reverse  # noqa: E402
from scraper.models import ScrapeJob  # noqa: E402

admission = pytest.importorskip("scraper.admission")

WALLED_URL = "https://www.books.example.com/shop/some-product"
FRESH_MINUTES = 10
STALE_MINUTES = 31


def _park_row(url=WALLED_URL, minutes_ago=FRESH_MINUTES, **kw):
    d = dict(
        url=url,
        status=ScrapeJob.STATUS_PARKED,
        error_message="[admission] walled: all 3 rungs challenged",
    )
    d.update(kw)
    job = ScrapeJob.objects.create(**d)
    ScrapeJob.objects.filter(pk=job.pk).update(
        last_parked_at=time.time() - minutes_ago * 60
    )
    job.refresh_from_db()
    return job


@pytest.mark.django_db
class TestDedupeHelper:
    def test_fresh_park_same_registrable_matches(self):
        row = _park_row(url="https://books.example.com/other-page")
        hit = admission.admission_parked_dedupe(
            WALLED_URL, "product", "url_list", "all"
        )
        assert hit is not None
        assert hit["parked_job_id"] == row.id
        assert hit["parked_at"] is not None

    def test_stale_park_is_not_a_block(self):
        _park_row(minutes_ago=STALE_MINUTES)
        assert (
            admission.admission_parked_dedupe(
                WALLED_URL, "product", "url_list", "all"
            )
            is None
        )

    def test_other_registrable_never_blocks(self):
        _park_row(url="https://walled-other.com/shop/x")
        assert (
            admission.admission_parked_dedupe(
                WALLED_URL, "product", "url_list", "all"
            )
            is None
        )

    def test_page_type_mismatch_does_not_block(self):
        """A walled PRODUCT site says nothing about the same host's articles
        lane — scope-shape mismatch degrades to allowed."""
        _park_row()
        assert (
            admission.admission_parked_dedupe(
                WALLED_URL, "article", "url_list", "all"
            )
            is None
        )

    def test_input_mode_mismatch_does_not_block(self):
        _park_row()
        assert (
            admission.admission_parked_dedupe(
                WALLED_URL, "product", "navigation", "all"
            )
            is None
        )

    def test_non_parked_rows_never_block(self):
        ScrapeJob.objects.create(
            url=WALLED_URL, status=ScrapeJob.STATUS_COMPLETED
        )
        ScrapeJob.objects.create(url=WALLED_URL, status=ScrapeJob.STATUS_RUNNING)
        assert (
            admission.admission_parked_dedupe(
                WALLED_URL, "product", "url_list", "all"
            )
            is None
        )

    def test_unparseable_url_degrades_to_none(self):
        _park_row()
        assert (
            admission.admission_parked_dedupe(
                "not a url", "product", "url_list", "all"
            )
            is None
        )


class _IntakeHarness(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("staff", password="pw")
        self.client.force_login(self.user)
        fm = patch("scraper.views._fm_exists", MagicMock(return_value=False))
        self.mock_fm_exists = fm.start()
        self.addCleanup(fm.stop)
        exists = patch("src.artifacts.exists", MagicMock(return_value=False))
        self.mock_artifact_exists = exists.start()
        self.addCleanup(exists.stop)
        write = patch("src.artifacts.write_json", MagicMock(), create=True)
        self.mock_write_json = write.start()
        self.addCleanup(write.stop)

    def _post(self, **over):
        data = {
            "url": "https://books.example.com/",
            "nav_method": "list",
            "list_urls": "https://books.example.com/products/the-book",
        }
        data.update(over)
        with patch("scraper.tasks.run_scrape_task", MagicMock()):
            return self.client.post(
                reverse("intake_create_job"), data,
                HTTP_X_REQUESTED_WITH="XMLHttpRequest")


class TestIntakeLane(_IntakeHarness):
    def test_fresh_park_422s_with_parked_job_id(self):
        row = _park_row()
        resp = self._post()
        self.assertEqual(resp.status_code, 422)
        j = resp.json()
        self.assertTrue(j.get("admission_parked"))
        self.assertEqual(j.get("parked_job_id"), row.id)
        # the parked row itself is untouched — still there, still parked
        self.assertEqual(ScrapeJob.objects.count(), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, ScrapeJob.STATUS_PARKED)

    def test_force_escape_creates_stamped_job(self):
        _park_row()
        resp = self._post(force="1")
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        job = ScrapeJob.objects.exclude(
            status=ScrapeJob.STATUS_PARKED
        ).get()
        self.assertTrue(job.admission_override)

    def test_stale_park_creates_normally_unstamped(self):
        _park_row(minutes_ago=STALE_MINUTES)
        resp = self._post()
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        job = ScrapeJob.objects.exclude(
            status=ScrapeJob.STATUS_PARKED
        ).get()
        self.assertFalse(job.admission_override)

    def test_other_host_park_creates_normally(self):
        _park_row(url="https://walled-other.com/shop/x")
        resp = self._post()
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        self.assertFalse(
            ScrapeJob.objects.exclude(
                status=ScrapeJob.STATUS_PARKED
            ).get().admission_override
        )


class TestApiLaneWiring:
    """No API-key request harness exists in the tree — the partner lane is
    pinned at source level (same pattern the fleet uses for wiring pins),
    with the helper behavior covered by TestDedupeHelper above."""

    def _src(self, *parts):
        return open(os.path.join(ROOT, "webapp", *parts), encoding="utf-8").read()

    def test_writers_raise_422_before_create_with_strict_force_parse(self):
        src = self._src("scraper", "api", "writers.py")
        i_dedupe = src.index("admission_parked_dedupe(")
        i_create = src.index("ScrapeJob.objects.create(", i_dedupe)
        body = src[i_dedupe:i_create]
        assert 'errors.ApiError(' in body
        assert '422' in body
        assert '"admission_parked"' in body
        # strict force parse — only JSON true escapes (wave-31 idiom)
        assert 'body.get("force") is not True' in body

    def test_writers_stamp_override_on_create(self):
        src = self._src("scraper", "api", "writers.py")
        i_dedupe = src.index("admission_parked_dedupe(")
        i_create = src.index("ScrapeJob.objects.create(", i_dedupe)
        tail = src[i_create : i_create + 2500]
        assert "admission_override=" in tail

    def test_intake_lane_wires_dedupe_before_create(self):
        src = self._src("scraper", "views.py")
        i_fn = src.index("def intake_create_job")
        i_dedupe = src.index("admission_parked_dedupe(", i_fn)
        i_create = src.index("ScrapeJob.objects.create(", i_dedupe)
        body = src[i_dedupe:i_create]
        assert '"admission_parked": True' in body
        assert 'request.POST.get("force") != "1"' in body


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
