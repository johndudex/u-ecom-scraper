"""[wave-68 D6.5] Read-only [MODEL] report page (admin get_urls).

Design contracts pinned here:

- Parse rule: content startswith "[MODEL] " then whitespace-split tokens,
  each `key=value` on FIRST "=". Keys parse unordered. Missing keys →
  defaults; llm_calls/tokens_* default "na" (dead rows never fabricate
  numbers), ok defaults 1 (legacy rows predate ok — the header discloses
  this assumption), swapped defaults 0.
- The page is a 7-day rolling window (mandatory job__created_at filter) —
  the retention story (7d purge) and the report's semantics must match.
- Per-(job, agent) groups: homogeneous when all rows share requested AND
  effective; anything else counts mixed. Groups with <3 rows render greyed
  (not enough samples to trust).
- Per-site breakout uses job.site_name.
- Legacy rows (no source token) with a litellm/ requested land in the
  prefix-STRIPPED bucket so legacy CODE_WRITER_MODEL=litellm/x and any
  future bare-x rows aggregate together.
"""

import os
import sys
from datetime import timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "webapp")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.contrib.admin.models import LogEntry  # noqa: E402,F401
from django.utils import timezone  # noqa: E402
from scraper.admin import _parse_model_row  # noqa: E402
from scraper.models import ScrapeJob, SessionLog  # noqa: E402

FULL_ROW = (
    "[MODEL] requested=litellm/openrouter/z-ai/glm-5.3-flash source=admin "
    "effective=litellm/openrouter/z-ai/glm-5.3-flash ok=1 swapped=0 "
    "agent=cleanup ladder=default llm_calls=3 tokens_in=2100 tokens_out=400 "
    "tokens_reasoning=210"
)


class TestParseRule:
    def test_full_row_parses_unordered_keys(self):
        out = _parse_model_row(FULL_ROW)
        assert out is not None
        assert out["requested"] == "litellm/openrouter/z-ai/glm-5.3-flash"
        assert out["source"] == "admin"
        assert out["ok"] == "1"
        assert out["llm_calls"] == "3"
        assert out["tokens_reasoning"] == "210"

    def test_non_model_row_returns_none(self):
        assert _parse_model_row("[2026-10-18 12:00:00] [SiteAnalyzer] hello") is None
        assert _parse_model_row("") is None

    def test_missing_tokens_take_defaults(self):
        out = _parse_model_row("[MODEL] requested=glm-5.3-flash")
        assert out is not None
        assert out["ok"] == "1", "legacy rows predate ok= — header discloses"
        assert out["swapped"] == "0"
        assert out["llm_calls"] == "na"
        assert out["tokens_out"] == "na"
        assert out["source"] == ""

    def test_value_with_equals_only_splits_on_first(self):
        out = _parse_model_row("[MODEL] requested=a=b source=admin")
        assert out["requested"] == "a=b"
        assert out["source"] == "admin"


def _job(db, url="https://example.com/p", site_name="Example", age_days=0):
    job = ScrapeJob.objects.create(
        url=url, status="completed", input_mode="url_list",
        page_type="product", site_name=site_name,
    )
    if age_days:
        ScrapeJob.objects.filter(pk=job.pk).update(
            created_at=timezone.now() - timedelta(days=age_days)
        )
        job.refresh_from_db()
    return job


def _model_row(job, agent="cleanup", content=FULL_ROW):
    return SessionLog.objects.create(
        job=job, role=SessionLog.ROLE_SYSTEM, agent=agent, content=content,
    )


@pytest.mark.django_db
class TestReportPage:
    def _get(self, client_admin):
        from django.urls import reverse

        return client_admin.get(reverse("admin:admin_scrapejob_model_report"))

    @pytest.fixture
    def client_admin(self, db):
        from django.contrib.auth.models import User
        from django.test import Client

        u = User.objects.create_superuser("w68rep", "w68rep@example.com", "x")
        c = Client()
        c.force_login(u)
        return c

    def test_url_resolves_and_renders(self, client_admin):
        resp = self._get(client_admin)
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "tokens are not dollars" in body.lower()
        assert "7 days" in body, "the retention window is disclosed"

    def test_window_excludes_rows_older_than_7d(self, client_admin, db):
        # the page renders site names + job ids, never job URLs —
        # discriminate via site_name
        old = _job(db, url="https://old.example.com/", site_name="OldSite",
                   age_days=8)
        _model_row(old)
        fresh = _job(db, url="https://fresh.example.com/",
                     site_name="FreshSite", age_days=1)
        _model_row(fresh)
        body = self._get(client_admin).content.decode()
        assert "FreshSite" in body
        assert "OldSite" not in body

    def test_groups_homogeneous_mixed_and_greyed(self, client_admin, db):
        j = _job(db, url="https://grp.example.com/")
        _model_row(j, agent="site-analyzer")
        _model_row(j, agent="site-analyzer")
        _model_row(j, agent="cleanup", content=_parse_row_txt("glm-5.3-flash", "admin"))
        _model_row(
            j, agent="cleanup",
            content=_parse_row_txt("glm-5-turbo", "admin"),
        )
        ctx = self._context(client_admin)
        by_agent = {g["agent"]: g for g in ctx["groups"]}
        assert by_agent["site-analyzer"]["greyed"] is True  # 2 samples < 3
        assert by_agent["site-analyzer"]["homogeneous"] is True
        assert by_agent["cleanup"]["homogeneous"] is False  # requested varied
        assert ctx["totals"]["mixed_groups"] == 1

    def test_per_site_breakout(self, client_admin, db):
        a = _job(db, url="https://aa.example.com/", site_name="Alpha")
        b = _job(db, url="https://bb.example.com/", site_name="Beta")
        _model_row(a)
        _model_row(a)
        _model_row(a)
        _model_row(b)
        ctx = self._context(client_admin)
        sites = {s["site"]: s for s in ctx["sites"]}
        assert sites["Alpha"]["rows"] == 3
        assert sites["Beta"]["rows"] == 1

    def test_swap_and_ok0_counted(self, client_admin, db):
        j = _job(db, url="https://swap.example.com/")
        _model_row(j, content=_parse_row_txt("glm-5.3-flash", "env",
                                             swapped="1", ok="1"))
        _model_row(j, content=_parse_row_txt("glm-5.3-flash", "env",
                                             swapped="0", ok="0"))
        ctx = self._context(client_admin)
        assert ctx["totals"]["swapped_rows"] == 1
        assert ctx["totals"]["not_ok_rows"] == 1

    def test_legacy_litellm_row_lands_in_stripped_bucket(self, client_admin, db):
        j = _job(db, url="https://legacy.example.com/")
        _model_row(j, content="[MODEL] requested=litellm/standardcompute "
                              "effective=litellm/standardcompute llm_calls=2 "
                              "tokens_in=10 tokens_out=20")
        ctx = self._context(client_admin)
        buckets = {b["bucket"]: b for b in ctx["model_buckets"]}
        assert "standardcompute" in buckets, (
            "legacy litellm/ requested must strip into the bare bucket"
        )
        assert buckets["standardcompute"]["legacy"] is True
        assert buckets["standardcompute"]["llm_calls"] == 2

    def _context(self, client_admin):
        resp = self._get(client_admin)
        assert resp.status_code == 200
        return resp.context


def _parse_row_txt(requested, source, swapped="0", ok="1"):
    return (
        f"[MODEL] requested={requested} source={source} "
        f"effective={requested} ok={ok} swapped={swapped} "
        f"ladder=default llm_calls=1 tokens_in=100 tokens_out=50 "
        f"tokens_reasoning=10"
    )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
