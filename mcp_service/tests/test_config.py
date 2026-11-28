"""Config validation + pinned seam constants (contract §1/§2).

The module refuses to boot (SystemExit, nonzero) when MCP_SERVICE_SECRET is
unset or equals the historical dev string unless MCP_DEV=1 — the local escape
hatch. Also pins the EXACT seam path strings the httpx client must call
byte-identically (APPEND_SLASH 301 trap, contract §2).
"""

from __future__ import annotations

import os

import pytest

from mcp_service import config
from mcp_service.tests.helpers import reload_config_with, seam_secret


def test_pins_exact_seam_paths_and_header() -> None:
    # Byte-identical strings — trailing slashes are load-bearing (contract §2:
    # a slash-less POST 301s with the body dropped = total outage that looks
    # like a bad token).
    assert config.INTROSPECT_PATH == "/api/mcp/introspect/"
    assert config.USAGE_PATH == "/api/mcp/usage/"
    assert config.SEAM_SECRET_HEADER == "X-MCP-Service-Secret"
    assert config.DEV_SECRET_SENTINEL == "dev-mcp-secret"


def test_real_env_loads() -> None:
    settings = config.settings
    assert settings.service_secret == seam_secret()
    assert settings.service_secret != config.DEV_SECRET_SENTINEL
    assert settings.django_base_url == os.environ.get(
        "DJANGO_BASE_URL", "http://django:8000"
    ).strip().rstrip("/")
    assert settings.service_port == int(os.environ.get("MCP_SERVICE_PORT", "8003"))


def test_env_whitespace_is_stripped() -> None:
    """[deploy 2026-11-28, prod+staging outage] A leading space in a Railway
    variable box made base_url ' http://…:8000' — httpx rejects the invalid
    URL, verify_token fail-closes to None, /health reports degraded. Every
    introspection failed while every manual curl (typed cleanly) worked.
    String env reads MUST strip whitespace so a stray space can never break
    the seam again."""
    from mcp_service.tests.helpers import seam_secret as _ss

    settings = reload_config_with({
        "DJANGO_BASE_URL": "  http://django:8000/  ",
        "MCP_SERVICE_SECRET": f"  {_ss()}  ",
    })
    assert settings.django_base_url == "http://django:8000"
    assert settings.service_secret == _ss()


def test_contract_bounds_hold() -> None:
    settings = config.settings
    # Contract §8: introspect timeout <= 1s, semaphore <= 32 in flight,
    # negative cache TTL <= 5s, IP bucket ~20 r/s burst 40.
    assert 0 < settings.introspect_timeout_s <= 1.0
    assert settings.introspect_max_concurrency <= 32
    assert 0 < settings.negative_cache_ttl_s <= 5.0
    assert settings.ip_bucket_rate_per_s == 20.0
    assert settings.ip_bucket_burst == 40


def test_refuses_unset_secret() -> None:
    with pytest.raises(SystemExit) as excinfo:
        reload_config_with({"MCP_SERVICE_SECRET": None, "MCP_DEV": None})
    assert excinfo.value.code not in (None, 0)  # nonzero exit, refuse-to-boot


def test_refuses_dev_secret_without_dev_flag() -> None:
    with pytest.raises(SystemExit) as excinfo:
        reload_config_with(
            {
                "MCP_SERVICE_SECRET": config.DEV_SECRET_SENTINEL,
                "MCP_DEV": None,
            }
        )
    assert excinfo.value.code not in (None, 0)


def test_mcp_dev_escape_accepts_dev_secret() -> None:
    settings = reload_config_with(
        {
            "MCP_SERVICE_SECRET": config.DEV_SECRET_SENTINEL,
            "MCP_DEV": "1",
        }
    )
    assert settings.dev_mode is True
    assert settings.service_secret == config.DEV_SECRET_SENTINEL


def test_mcp_dev_does_not_rescue_unset_secret() -> None:
    # The escape hatch forgives the dev STRING only — never an unset secret.
    with pytest.raises(SystemExit):
        reload_config_with({"MCP_SERVICE_SECRET": None, "MCP_DEV": "1"})


def test_timeout_clamped_to_contract_ceiling() -> None:
    settings = reload_config_with({"MCP_INTROSPECT_TIMEOUT_S": "30"})
    assert settings.introspect_timeout_s == 1.0  # clamped, never > 1s (§8c)


def test_negative_cache_ttl_clamped() -> None:
    settings = reload_config_with({"MCP_NEGATIVE_CACHE_TTL_S": "600"})
    assert settings.negative_cache_ttl_s == 5.0  # never > 5s (§8d)
