"""Model Config backend — standalone admin page at /model-config/ (2026-10-22).

The user's three flat things, now a dedicated page with LiteLLM-style
working (tabs: Models · Credentials · Agents; fetch the live /models list
from a row's endpoint+credential; provider + status columns). Superuser is
REQUIRED (the INVERSE of the token manager's refusal — here it's the gate):
- Models: model id + URL + optional credential + Test buttons (a real
  1-token call AND a /models allowlist check — the user asked for both)
- Model Credentials: Fernet-at-rest provider keys (scraper.crypto; the
  decryption key lives in MODEL_CONFIG_ENCRYPTION_KEY)
- Agent Model Config: each agent picks a Model; the mirror save in
  AgentModelConfig keeps the runtime string the pipeline reads.

Contract: every mutation re-renders the body fragment (the client swaps
innerHTML into #mc-body and re-reads the json_script payload — delegated
handlers in model_config.html are bound once and survive re-injection);
errors return JSON {"error"}. Key material NEVER appears in any response —
hints are last-4, test/fetch failures record exception classes and status
codes only.
"""
from __future__ import annotations

import json
import time
import urllib.error
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import (
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from ..admin import fetch_model_catalog
from ..crypto import (
    EncryptionNotConfigured,
    decrypt_secret,
    encrypt_secret,
)
from ..models import AgentModelConfig, ModelConfig, ModelCredential


def _staff_ajax(fn):
    """Guard: login + SUPERUSER (this section is admin-only) + AJAX."""

    def wrap(request):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "login required"}, status=302)
        if not request.user.is_superuser:
            return JsonResponse(
                {"error": "Model Config is admin-only."}, status=403
            )
        if request.headers.get("x-requested-with") != "XMLHttpRequest":
            return JsonResponse({"error": "AJAX required"}, status=400)
        return fn(request)

    return wrap


def _provider_label(mc: ModelConfig) -> str:
    """Display-only provider: credential's provider string, else the URL
    host, else the global proxy. Not a stored field."""
    if mc.credential_id and mc.credential.provider:
        return mc.credential.provider
    if mc.base_url:
        return urlparse(mc.base_url).netloc or mc.base_url
    return "global proxy"


def _status_label(last_tests: dict | None) -> str:
    if not last_tests:
        return "untested"
    return "healthy" if any(r.get("ok") for r in last_tests.values()) else "failing"


def _worst_test(last_tests: dict | None) -> tuple[str, dict] | None:
    """The one badge shown inline: a failing kind if any, else the last
    kind. Every kind's detail stays in the cell tooltip."""
    if not last_tests:
        return None
    failing = [(k, r) for k, r in last_tests.items() if not r.get("ok")]
    return (failing or list(last_tests.items()))[-1]


def _tests_title(last_tests: dict | None) -> str:
    """Cell tooltip: one 'kind: detail' line per recorded test."""
    if not last_tests:
        return "never tested — use the pin / list buttons"
    return "\n".join(f"{k}: {r.get('detail', '')}" for k, r in last_tests.items())


def _panel_context() -> dict:
    models = [
        {
            "id": m.pk,
            "name": m.name,
            "model_id": m.model_id,
            "base_url": m.base_url,
            "credential_id": m.credential_id,
            "is_active": m.is_active,
            "last_tests": m.last_tests or {},
            "provider": _provider_label(m),
            "status": _status_label(m.last_tests),
            "worst_test": _worst_test(m.last_tests),
            "tests_title": _tests_title(m.last_tests),
        }
        for m in ModelConfig.objects.select_related("credential")
    ]
    credentials = [
        {
            "id": c.pk,
            "name": c.name,
            "provider": c.provider,
            "key_hint": c.key_hint,
        }
        for c in ModelCredential.objects.all()
    ]
    agents = [
        {
            "agent": a.agent,
            "model_ref_id": a.model_ref_id,
            "enabled": a.enabled,
            "model": a.model,
        }
        for a in AgentModelConfig.objects.all().order_by("agent")
    ]
    try:
        encryption_ready = True
        setup_message = ""
        encrypt_secret("ping")  # fail-closed probe
    except EncryptionNotConfigured as exc:
        encryption_ready = False
        setup_message = str(exc)
    hints = []
    for attr in ("LITELLM_BASE_URL", "ZAI_BASE_URL"):
        url = str(getattr(settings, attr, "") or "").strip().rstrip("/")
        if url and url not in hints:
            hints.append(url)
    return {
        "mc_models": models,
        "mc_credentials": credentials,
        "mc_agents": agents,
        "mc_catalog": fetch_model_catalog(),
        "mc_encryption_ready": encryption_ready,
        "mc_setup_message": setup_message,
        # URL picker suggestions for the model form's base_url — the two
        # known endpoints; any other value stays free-text.
        "mc_endpoint_hints": hints,
        # Client-side edit-fill + header-summary data (json_script keeps it
        # XSS-safe); the tables themselves are server-rendered.
        "mc_payload": {
            "models": models,
            "credentials": credentials,
            "agents": agents,
        },
    }


def _panel_response(request) -> HttpResponse:
    return render(request, "scraper/_model_config_panel.html", _panel_context())


@require_http_methods(["GET"])
@_staff_ajax
def panel(request):
    return _panel_response(request)


@login_required
def page(request):
    """Standalone /model-config/ page (the /intake drawer was removed)."""
    if not request.user.is_superuser:
        return HttpResponseForbidden("Model Config is admin-only.")
    return render(request, "scraper/model_config.html", _panel_context())


@require_http_methods(["POST"])
@_staff_ajax
def fetch_models(request):
    """LiteLLM-style add-model: GET /models on the FORM's url + credential
    (pre-save) and return the live id list. Errors carry status codes and
    exception classes only — never URLs, headers, or key material."""
    base = (
        request.POST.get("base_url", "").strip()
        or str(getattr(settings, "LITELLM_BASE_URL", "") or "")
    ).rstrip("/")
    if not base:
        return JsonResponse(
            {"error": "no base URL (form and LITELLM_BASE_URL both blank)"},
            status=400,
        )
    headers = {}
    cred_id = request.POST.get("credential", "").strip()
    if cred_id:
        cred = ModelCredential.objects.filter(pk=cred_id).first()
        if not cred:
            return JsonResponse({"error": "unknown credential"}, status=404)
        try:
            key = decrypt_secret(cred.encrypted_key)
        except Exception as exc:  # noqa: BLE001 — the class IS the detail
            return JsonResponse(
                {"error": f"credential unreadable: {type(exc).__name__}"},
                status=400,
            )
    else:
        # Same resolution as model_test: no credential row → the global
        # LITELLM_API_KEY authenticates the fetch.
        key = str(getattr(settings, "LITELLM_API_KEY", "") or "")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = Request(f"{base}/models", headers=headers)
    try:
        with urlopen(req, timeout=30) as resp:  # noqa: S310 — admin-configured URL
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return JsonResponse(
            {"error": f"HTTP {exc.code} fetching /models"}, status=502
        )
    except Exception as exc:  # noqa: BLE001 — the class IS the detail
        return JsonResponse(
            {"error": f"fetch failed: {type(exc).__name__}"}, status=502
        )
    ids = [str(m.get("id")) for m in payload.get("data", []) if m.get("id")]
    return JsonResponse({"models": ids})


@require_http_methods(["POST"])
@_staff_ajax
def model_save(request):
    pk = request.POST.get("id", "").strip()
    mc = ModelConfig.objects.filter(pk=pk).first() if pk else ModelConfig()
    mc.name = request.POST.get("name", "").strip()
    mc.model_id = request.POST.get("model_id", "").strip()
    mc.base_url = request.POST.get("base_url", "").strip()
    mc.is_active = request.POST.get("is_active") in ("true", "on", "1")
    cred_id = request.POST.get("credential", "").strip()
    mc.credential_id = int(cred_id) if cred_id.isdigit() else None
    try:
        mc.full_clean()
        mc.save()
    except Exception as exc:
        return JsonResponse({"error": _clean_error(exc)}, status=400)
    return _panel_response(request)


@require_http_methods(["POST"])
@_staff_ajax
def model_delete(request):
    mc = ModelConfig.objects.filter(pk=request.POST.get("id", "")).first()
    if not mc:
        return JsonResponse({"error": "unknown model"}, status=404)
    mc.delete()
    return _panel_response(request)


@require_http_methods(["POST"])
@_staff_ajax
def credential_save(request):
    pk = request.POST.get("id", "").strip()
    cred = (
        ModelCredential.objects.filter(pk=pk).first()
        if pk
        else ModelCredential()
    )
    cred.name = request.POST.get("name", "").strip()
    cred.provider = request.POST.get("provider", "").strip()
    key = request.POST.get("key", "")
    if key:
        # Blank on edit = keep the existing encrypted value (the form never
        # round-trips key material).
        try:
            cred.encrypted_key, cred.key_hint = encrypt_secret(key)
        except EncryptionNotConfigured as exc:
            return JsonResponse({"error": str(exc)}, status=503)
    if not pk and not key:
        return JsonResponse(
            {"error": "A key is required for a new credential."}, status=400
        )
    try:
        cred.full_clean()
        cred.save()
    except Exception as exc:
        return JsonResponse({"error": _clean_error(exc)}, status=400)
    return _panel_response(request)


@require_http_methods(["POST"])
@_staff_ajax
def credential_delete(request):
    cred = ModelCredential.objects.filter(
        pk=request.POST.get("id", "")
    ).first()
    if not cred:
        return JsonResponse({"error": "unknown credential"}, status=404)
    # ModelConfig.credential is SET_NULL — model rows keep working on the
    # global key; no cascade surprise.
    cred.delete()
    return _panel_response(request)


@require_http_methods(["POST"])
@_staff_ajax
def agent_save(request):
    agent = request.POST.get("agent", "").strip()
    row = AgentModelConfig.objects.filter(agent=agent).first()
    if not row:
        return JsonResponse({"error": f"unknown agent {agent!r}"}, status=404)
    ref_id = request.POST.get("model_ref", "").strip()
    if ref_id and not ModelConfig.objects.filter(pk=ref_id).exists():
        return JsonResponse({"error": "unknown model"}, status=404)
    row.model_ref_id = int(ref_id) if ref_id.isdigit() else None
    row.enabled = request.POST.get("enabled") in ("true", "on", "1")
    row.updated_by = request.user
    # update_fields MUST include "model" — the mirror (save()) writes it
    # only when model_ref is set; clearing the ref keeps the string.
    row.save(
        update_fields=["model_ref", "enabled", "model", "updated_at",
                       "updated_by"]
    )
    return _panel_response(request)


@require_http_methods(["POST"])
@_staff_ajax
def model_test(request):
    mc = ModelConfig.objects.select_related("credential").filter(
        pk=request.POST.get("id", "")
    ).first()
    if not mc:
        return JsonResponse({"error": "unknown model"}, status=404)
    kind = request.POST.get("kind", "call")
    if kind not in ("call", "models"):
        return JsonResponse({"error": "kind must be call|models"}, status=400)
    mc.last_tests = {**(mc.last_tests or {}), kind: _run_model_test(mc, kind)}
    mc.save(update_fields=["last_tests", "updated_at"])
    return _panel_response(request)


def _resolve_test_target(mc: ModelConfig) -> tuple[str, str] | tuple[None, str]:
    """(base_url, key) for a Test click, or (None, error_detail)."""
    base = (
        mc.base_url
        or str(getattr(settings, "LITELLM_BASE_URL", "") or "")
    ).rstrip("/")
    if not base:
        return None, "no base URL (row and LITELLM_BASE_URL both blank)"
    if mc.credential_id:
        try:
            key = decrypt_secret(mc.credential.encrypted_key)
        except Exception as exc:
            return None, f"credential unreadable: {type(exc).__name__}"
    else:
        key = str(getattr(settings, "LITELLM_API_KEY", "") or "")
    return base, key


def _run_model_test(mc: ModelConfig, kind: str) -> dict:
    """Fire one real request with the row's OWN url + key. Detail strings
    carry status codes and exception classes ONLY — never headers, bodies,
    or key material."""
    started = time.monotonic()
    result = {"ok": False, "detail": "", "at": timezone_now_iso(), "ms": 0}
    base, key = _resolve_test_target(mc)
    if base is None:
        result["detail"] = key
        return result
    headers = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        if kind == "call":
            body = json.dumps({
                "model": mc.model_id,
                "max_tokens": 1,
                "messages": [{"role": "user", "content": "ping"}],
            }).encode()
            headers["Content-Type"] = "application/json"
            req = Request(
                f"{base}/chat/completions", data=body, headers=headers,
                method="POST",
            )
        else:
            req = Request(f"{base}/models", headers=headers)
        with urlopen(req, timeout=30) as resp:  # noqa: S310 — admin-configured URL
            payload = json.loads(resp.read().decode("utf-8"))
        result["ms"] = int((time.monotonic() - started) * 1000)
        if kind == "call":
            answered = bool(payload.get("choices"))
            result["ok"] = answered
            result["detail"] = (
                "HTTP 200 — 1-token call answered"
                if answered
                else "HTTP 200 but no choices in response"
            )
        else:
            ids = [
                str(m.get("id"))
                for m in payload.get("data", [])
                if m.get("id")
            ]
            if mc.model_id in ids:
                result["ok"] = True
                result["detail"] = f"HTTP 200 — in allowlist ({len(ids)} models)"
            else:
                result["detail"] = (
                    f"HTTP 200 — id NOT in allowlist ({len(ids)} models)"
                )
    except urllib.error.HTTPError as exc:
        result["ms"] = int((time.monotonic() - started) * 1000)
        hint = (
            " (/models may not exist on this provider)"
            if kind == "models" and exc.code == 404
            else ""
        )
        result["detail"] = f"HTTP {exc.code}{hint}"
    except Exception as exc:  # noqa: BLE001 — the class IS the detail
        result["ms"] = int((time.monotonic() - started) * 1000)
        result["detail"] = f"fetch failed: {type(exc).__name__}"
    return result


def timezone_now_iso() -> str:
    from django.utils import timezone

    return timezone.localtime(timezone.now()).strftime("%H:%M:%S")


def _clean_error(exc: Exception) -> str:
    """ValidationError → the first field message; anything else → class
    name (never str(exc), which could carry URLs or values)."""
    from django.core.exceptions import ValidationError

    if isinstance(exc, ValidationError):
        messages = []
        for field_errors in exc.message_dict.values():
            messages.extend(str(m) for m in field_errors)
        return "; ".join(messages) or "invalid input"
    return f"save failed: {type(exc).__name__}"
