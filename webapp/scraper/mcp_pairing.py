"""Fernet-at-rest encryption for MCP token pairing (W2, plan_django.md §4.5 /
plan_contract.md §4).

Mirrors :mod:`scraper.crypto` but keyed on the DEDICATED
``MCP_PAIRING_ENCRYPTION_KEY`` — NEVER ``MODEL_CONFIG_ENCRYPTION_KEY``
(contract §4: no shared blast radius with the LLM provider keys). Fail CLOSED:
unset or invalid → :class:`PairingKeyNotConfigured` — nothing is ever
encrypted with a derived/fallback key, and the admin mint refuses entirely
rather than storing a plaintext pairing.

The encrypted plaintext is the RAW paired :class:`~scraper.models.ApiKey`
value (``McpToken.paired_key_secret``). It decrypts ONLY for the introspect
seam response (W3) — never serialized, never logged, never in the admin.
"""
from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken  # noqa: F401 (re-export)

KEY_ENV_VAR = "MCP_PAIRING_ENCRYPTION_KEY"


class PairingKeyNotConfigured(Exception):
    """MCP_PAIRING_ENCRYPTION_KEY is missing or not a valid Fernet key."""


def _key_value() -> str:
    """The configured Fernet key, preferring the Django setting (deploy-parity
    surface, settings.py next to BROWSER_SERVICE_URL) over the raw env var."""
    from django.conf import settings

    value = str(getattr(settings, "MCP_PAIRING_ENCRYPTION_KEY", "") or "").strip()
    if value:
        return value
    return os.environ.get(KEY_ENV_VAR, "").strip()


def _fernet() -> Fernet:
    value = _key_value()
    if not value:
        raise PairingKeyNotConfigured(
            f"{KEY_ENV_VAR} is not set — MCP token pairing cannot be "
            f"encrypted/decrypted and the mint refuses. Generate a key with: "
            f"python -c \"from cryptography.fernet import Fernet; "
            f"print(Fernet.generate_key().decode())\""
        )
    try:
        return Fernet(value.encode())
    except (ValueError, TypeError) as exc:
        raise PairingKeyNotConfigured(
            f"{KEY_ENV_VAR} is set but not a valid Fernet key ({exc.__class__.__name__})"
        ) from exc


def assert_configured() -> None:
    """Raise :class:`PairingKeyNotConfigured` when the key is unset/invalid —
    the admin add form calls this so the mint refuses BEFORE anything is
    created."""
    _fernet()


def encrypt_paired_key(raw_api_key: str) -> str:
    """Fernet-encrypt a raw paired ApiKey value for ``paired_key_secret``."""
    return _fernet().encrypt(raw_api_key.encode()).decode()


def decrypt_paired_secret(cipher_text: str) -> str:
    """Inverse of :func:`encrypt_paired_key`. Raises ``InvalidToken`` on
    tamper/rotation — callers decide the fallback (the seam reports
    ``active:false``; the admin never decrypts)."""
    return _fernet().decrypt(cipher_text.encode()).decode()
