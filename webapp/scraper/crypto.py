"""Fernet-at-rest encryption for Model Credentials (user spec, 2026-10-20:
"keys in DB, but encrypt it and decrypt key can be env variable which
backend gets").

The key lives in the ``MODEL_CONFIG_ENCRYPTION_KEY`` env var (a Fernet key —
``django/entrypoint`` or compose env; generate with
``python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"``).
Fail CLOSED: unset or invalid → ``EncryptionNotConfigured`` — nothing is
ever silently encrypted with a derived/fallback key (that would brick the
rows the day the fallback changes). Plaintext never touches a model field:
the caller encrypts and stores ``(token, hint)``; the hint is last-4 only.
"""
from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken  # noqa: F401 (re-export)

KEY_ENV_VAR = "MODEL_CONFIG_ENCRYPTION_KEY"


class EncryptionNotConfigured(Exception):
    """MODEL_CONFIG_ENCRYPTION_KEY is missing or not a valid Fernet key."""


def _fernet() -> Fernet:
    value = os.environ.get(KEY_ENV_VAR, "").strip()
    if not value:
        raise EncryptionNotConfigured(
            f"{KEY_ENV_VAR} is not set — model credentials cannot be "
            f"encrypted/decrypted. Generate a key with: python -c "
            f"\"from cryptography.fernet import Fernet; "
            f"print(Fernet.generate_key().decode())\""
        )
    try:
        return Fernet(value.encode())
    except (ValueError, TypeError) as exc:
        raise EncryptionNotConfigured(
            f"{KEY_ENV_VAR} is set but not a valid Fernet key ({exc.__class__.__name__})"
        ) from exc


def encrypt_secret(plaintext: str) -> tuple[bytes, str]:
    """(token, hint) for a credential value — hint is "…last4", never more."""
    token = _fernet().encrypt(plaintext.encode())
    hint = f"…{plaintext[-4:]}" if len(plaintext) >= 4 else "…"
    return token, hint


def decrypt_secret(token: bytes) -> str:
    """Inverse of encrypt_secret. Raises InvalidToken on tamper/rotation —
    CALLERS decide the fallback (the routing seam degrades to the global
    key; the admin test buttons surface the error)."""
    return _fernet().decrypt(bytes(token)).decode()
