from django.urls import path

from . import views
from .api import model_config as api_model_config
from .api import tokens as api_tokens

urlpatterns = [
    path("", views.home, name="home"),
    path("fm/artifact/<path:key>/", views.fm_artifact, name="fm_artifact"),
    path("sites/", views.site_list, name="site_list"),
    path("sites/add/", views.site_add, name="site_add"),
    path("sites/<int:site_id>/", views.site_detail, name="site_detail"),
    path("sites/<int:site_id>/edit/", views.site_edit, name="site_edit"),
    path("sites/<int:site_id>/delete/", views.site_delete, name="site_delete"),
    path("sites/<int:site_id>/archive/", views.site_archive, name="site_archive"),
    path("sites/<int:site_id>/unarchive/", views.site_unarchive, name="site_unarchive"),
    path("sites/<int:site_id>/scrape/", views.site_scrape, name="site_scrape"),
    path("sites/<int:site_id>/rerun/", views.site_rerun, name="site_rerun"),
    path(
        "sites/<int:site_id>/scraper-code/",
        views.site_scraper_code,
        name="site_scraper_code",
    ),
    path(
        "sites/<int:site_id>/scraper-archive/<str:filename>/",
        views.site_scraper_archive_view,
        name="site_scraper_archive_view",
    ),
    path(
        "sites/<int:site_id>/scraper-archive/<str:filename>/download/",
        views.site_scraper_archive_download,
        name="site_scraper_archive_download",
    ),
    path(
        "sites/<int:site_id>/output/<str:filename>/",
        views.site_output_view,
        name="site_output_view",
    ),
    path(
        "sites/<int:site_id>/output/<str:filename>/download/",
        views.site_output_download,
        name="site_output_download",
    ),
    path("sites/<int:site_id>/sync-urls/", views.site_sync_urls, name="site_sync_urls"),
    path("schedule-next/", views.schedule_next, name="schedule_next"),
    path("probe-cache/", views.probe_cache, name="probe_cache"),
    path("probe-tester/", views.probe_tester, name="probe_tester"),
    path(
        "probe-tester/cached-method/",
        views.probe_tester_cached_method,
        name="probe_tester_cached_method",
    ),
    path(
        "probe-tester/clear-cache/",
        views.probe_tester_clear_cache,
        name="probe_tester_clear_cache",
    ),
    path(
        "probe-tester/update-cache/",
        views.probe_tester_update_cache,
        name="probe_tester_update_cache",
    ),
    path("jobs/", views.job_list, name="job_list"),
    path("jobs/<int:job_id>/", views.job_detail, name="job_detail"),
    path("jobs/<int:job_id>/cancel/", views.job_cancel, name="job_cancel"),
    path("jobs/<int:job_id>/restart/", views.job_restart, name="job_restart"),
    path("jobs/<int:job_id>/update/", views.job_update, name="job_update"),
    path("jobs/<int:job_id>/api/", views.job_api, name="job_api"),
    path("jobs/<int:job_id>/logs/", views.job_logs_api, name="job_logs_api"),
    path("jobs/<int:job_id>/events/", views.job_events, name="job_events"),
    path("jobs/<int:job_id>/resume/", views.job_resume, name="job_resume"),
    path(
        "jobs/<int:job_id>/pending-approvals/",
        views.pending_approvals_fragment,
        name="pending_approvals_fragment",
    ),
    path("approvals/", views.approval_list, name="approval_list"),
    path("approvals/count/", views.approval_count, name="approval_count"),
    path("approvals/<int:approval_id>/", views.approval_detail, name="approval_detail"),
    path(
        "jobs/<int:job_id>/approve/<int:approval_id>/",
        views.approval_inline,
        name="approval_inline",
    ),
    path("jobs/<int:job_id>/scraper-code/", views.scraper_code, name="scraper_code"),
    path("jobs/<int:job_id>/dagster-code/", views.dagster_code, name="dagster_code"),
    path(
        "jobs/<int:job_id>/output/<str:filename>/",
        views.job_output_view,
        name="job_output_view",
    ),
    path(
        "jobs/<int:job_id>/output/<str:filename>/download/",
        views.job_output_download,
        name="job_output_download",
    ),
    path("jobs/<int:job_id>/tool-calls/", views.tool_calls_api, name="tool_calls_api"),
    path("jobs/<int:job_id>/agent-summary/", views.agent_summary, name="agent_summary"),
    path("agent-playground/", views.agent_playground, name="agent_playground"),
    path(
        "agent-playground/list/",
        views.agent_playground_list,
        name="agent_playground_list",
    ),
    path(
        "agent-playground/<int:playground_id>/",
        views.agent_playground_detail,
        name="agent_playground_detail",
    ),
    path("health/", views.health_dashboard, name="health"),
    path("learnt-skills/", views.learnt_skills, name="learnt_skills"),
    path("docs/sync_api", views.docs_sync_api, name="docs_sync_api"),
    path("docs/async_api", views.docs_async_api, name="docs_async_api"),
    path("docs/assets/<str:filename>", views._serve_doc_asset, name="docs_asset"),
    # MCP usage guide (W-DOCS, guardian ledger Row 3) — login-required docs
    # page; NOT the service seam (that lives under api/mcp/ below and is
    # internal-only).
    path("mcp/docs/", views.mcp_docs, name="mcp_docs"),
    # MCP overview dashboard (mcp-dashboard W2, plan §2) — staff-only
    # cross-tenant page: login + is_staff (404 no-oracle), every service
    # user, token, and ping-free usage number via scraper.mcp_usage.
    path("mcp/overview/", views.mcp_overview, name="mcp_overview"),
    path("learnt-skills/<slug:skill_name>/update/", views.learnt_skill_update, name="learnt_skill_update"),
    path("learnt-skills/<slug:skill_name>/delete/", views.learnt_skill_delete, name="learnt_skill_delete"),
    path("api/health/", views.health_api, name="health_api"),
    path("api/version/", views.version_api, name="version_api"),
    path("jobs-dashboard/", views.jobs_dashboard, name="jobs_dashboard"),
    path("intake/", views.intake, name="intake"),
    path("intake/check-site/", views.intake_check_site, name="intake_check_site"),
    path("intake/validate-schema/", views.intake_validate_schema, name="intake_validate_schema"),
    path("intake/discover-fields/", views.intake_discover_fields, name="intake_discover_fields"),
    path("intake/create-job/", views.intake_create_job, name="intake_create_job"),
    path("intake/jobs/", views.intake_jobs, name="intake_jobs"),
    path("intake/maintenance/", views.intake_maintenance, name="intake_maintenance"),
    path("intake/status/", views.intake_site_status, name="intake_site_status"),
    path("model-config/", api_model_config.page, name="model_config_page"),
    path("intake/model-config/", api_model_config.panel, name="intake_model_config_panel"),
    path("intake/model-config/models/save/", api_model_config.model_save, name="intake_model_config_model_save"),
    path("intake/model-config/models/delete/", api_model_config.model_delete, name="intake_model_config_model_delete"),
    path("intake/model-config/models/fetch/", api_model_config.fetch_models, name="intake_model_config_fetch_models"),
    path("intake/model-config/models/test/", api_model_config.model_test, name="intake_model_config_model_test"),
    path("intake/model-config/credentials/save/", api_model_config.credential_save, name="intake_model_config_credential_save"),
    path("intake/model-config/credentials/delete/", api_model_config.credential_delete, name="intake_model_config_credential_delete"),
    path("intake/model-config/agents/save/", api_model_config.agent_save, name="intake_model_config_agent_save"),
    path("intake/tokens/", api_tokens.token_list, name="intake_token_list"),
    path("intake/tokens/create/", api_tokens.token_create, name="intake_token_create"),
    path("intake/tokens/<int:key_id>/revoke/", api_tokens.token_revoke, name="intake_token_revoke"),
]

# Partner API v1 (docs/specs/sync_api.yaml) — own sub-app, X-API-Key auth
from django.urls import include  # noqa: E402

urlpatterns += [path("api/v1/", include("scraper.api.urls"))]

# MCP service seam (scratch/mcp/plan_contract.md §2, W3) — the mcp_service
# container's ONLY entry into Django (token introspection + usage write-back).
# Mounted HERE in the app urlconf on purpose: scraper/api/urls.py is the
# PARTNER urlconf (guardian MUST-NOT — no behavior change to the existing
# partner HTTP API or its auth). Trailing slash ALWAYS, both sides byte-pin
# the exact strings: APPEND_SLASH would 301 a slash-less POST with the body
# dropped — the total-outage-looks-like-bad-token class. X-MCP-Service-Secret
# auth + internal-only source guard live in the views (api/mcp_seam.py).
from .api import mcp_seam  # noqa: E402

urlpatterns += [
    path("api/mcp/introspect/", mcp_seam.introspect, name="mcp_introspect"),
    path("api/mcp/usage/", mcp_seam.usage, name="mcp_usage"),
]

# MCP admin plane (scratch/mcp_admin_api/plan.md §3, W2) — the operator-key
# REST surface for MCP management (/api/mcp/admin/*): token mint/list/patch/
# revoke, the tool catalog + kill switch, resync, usage and audit reads.
# Mounted HERE in the app urlconf for the same reason as the seam above:
# scraper/api/urls.py is the PARTNER urlconf (guardian MUST-NOT — no behavior
# change to the existing partner HTTP API or its auth). Bearer operator-key
# auth (opk_…, api/mcp_admin.py) — no session fallback, csrf_exempt is
# correct for header auth. Trailing slash ALWAYS (same APPEND_SLASH lesson).
urlpatterns += [path("api/mcp/admin/", include("scraper.api.mcp_admin"))]
