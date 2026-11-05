"""Pytest fixtures for the scraper app.

Ensures a superuser exists so the DebugAutoLoginMiddleware can auto-login during
tests — views are ``@login_required`` and tests use an unauthenticated
``self.client``. With ``DEBUG_AUTO_LOGIN=True`` (test_settings) + a superuser,
the middleware authenticates each request, so tests get 200 instead of 302.

Function-scoped + autouse so the superuser is created within each Django
TestCase's transaction (session-scoped fixtures aren't reliably visible to
TestCase due to per-test transaction rollback).
"""

import pytest


@pytest.fixture(autouse=True)
def _ensure_test_superuser(django_db_blocker):
    from django.contrib.auth import get_user_model

    with django_db_blocker.unblock():
        User = get_user_model()
        if not User.objects.filter(is_superuser=True).exists():
            User.objects.create_superuser(
                username="testadmin", password="testpass", email=""
            )


@pytest.fixture(autouse=True)
def _disarm_invocation_cancel():
    """Mirror of tests/conftest.py's fixture, for this suite.

    The tool context (cancel latch + tool deadline) is a process-global
    shared by BOTH suites once the twin-name alias shims (2026-11-05 gate
    RCA) made ``agents.*`` and ``webapp.agents.*`` one module object — and
    both suites run in the same pytest process in the full gate. Without
    this, any earlier test that latched a cancel or stamped a tool deadline
    poisons every later tool-using test here (seen live: scrape_dispatch's
    browser dispatches skipped by run_scraper's job-81 deadline guard with a
    stale "~0s left" deadline).
    """
    from agents.tools.context import (
        is_invocation_cancelled,
        reset_invocation_latches,
        set_tool_context,
        set_tool_deadline,
    )

    def _rearm():
        if is_invocation_cancelled():
            set_tool_context({}, agent_name="")
        reset_invocation_latches()
        set_tool_deadline(None)

    _rearm()
    yield
    _rearm()
