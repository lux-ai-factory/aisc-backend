"""Worker-delegated model listing for adapters the backend cannot run (ADR 0009).

The backend is dependency-free by design: it lists a **builtin** adapter's models
in-process, but a **plugin-shipped / browser-backed** adapter (e.g. the example's
``dev-targets-chat``, whose ``list_models`` drives the page DOM with Playwright)
is listed on the **eval worker**, which has the adapter's deps and Chromium. The
result is cached (Django cache; Redis is already in the stack) for a short TTL so
the UI's picker does not drive a browser on every open, and a forced refresh
bypasses the cache.

The target key is passed to the worker **encrypted** (as the run path does) and is
decrypted only inside the worker; it is never logged here (I7).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from django.conf import settings
from django.core.cache import cache

from aisc_backend.models.ai_system import AIComponent
from aisc_backend.repositories.project_config_repository import ProjectConfigRepository
from aisc_backend.services import celery_service
from aisc_backend.services import component_secrets
from aisc_backend.services import components as component_service
from aisc_backend.utils.encryption import encrypt_value

project_config_repository = ProjectConfigRepository()

#: Cache namespace; a bump invalidates every cached listing.
_NAMESPACE = "adapter-models:v1"
#: A dispatched listing job -> the cache key to fill when it finishes.
_JOB_PREFIX = "adapter-models-job:"
_JOB_TTL = 3600


def cache_key(
    project_pid,
    adapter_id: str,
    adapter_version: str,
    protocol: str,
    url: str,
    adapter_config: dict | None,
) -> str:
    """A key over everything that changes the answer (secrets excluded).

    The adapter config is hashed: the model-relevant knobs (``model``, ``path``,
    ``protocol_version`` …) live there, and the key must change when they do.
    """
    digest = hashlib.sha256(
        json.dumps(adapter_config or {}, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    return ":".join(
        [_NAMESPACE, str(project_pid), adapter_id, adapter_version, protocol, url, digest]
    )


def get_cached(key: str) -> list[str] | None:
    return cache.get(key)


def set_cached(key: str, models: list[str]) -> None:
    cache.set(key, list(models), settings.MODEL_LISTING_CACHE_TTL)


def clear_cached(key: str) -> None:
    cache.delete(key)


async def encrypted_secret_for(component: AIComponent) -> str | None:
    """The component's key, still encrypted (the worker decrypts it)."""
    key_name = component.secret_key or component_secrets.component_key_name(component.pid)
    row = await project_config_repository.get_secret_by_key(component.project_id, key_name)
    return row.encrypted_value if row is not None and row.encrypted_value else None


async def encrypted_headers_for(component: AIComponent) -> dict[str, str]:
    headers: dict[str, str] = {}
    for header in await component_secrets.secret_header_names(component):
        row = await project_config_repository.get_secret_by_key(
            component.project_id,
            component_secrets.component_header_name(component.pid, header),
        )
        if row is not None and row.encrypted_value:
            headers[header] = row.encrypted_value
    return headers


async def _allowlist_context(project) -> dict[str, list[str]]:
    from aisc_backend.services import allowed_hosts as hosts

    return {
        "allowed": [row.host for row in await hosts.project_entries(project)],
        "floor": hosts.floor_hosts(),
        "stack": sorted(hosts.stack_hosts()),
    }


async def build_spec(
    *,
    project,
    adapter_id: str,
    adapter_version: str,
    protocol: str,
    url: str,
    adapter_config: dict | None,
    encrypted_secret: str | None,
    encrypted_headers: dict[str, str] | None,
) -> dict[str, Any]:
    """The payload the eval worker's ``list_models`` task expects."""
    install_target = component_service.adapter_install_target(adapter_id)
    allowlist = await _allowlist_context(project)
    return {
        "adapter": adapter_id or "",
        "version": adapter_version or "",
        "module": (install_target or {}).get("module", ""),
        "class": (install_target or {}).get("class_name", ""),
        "config": adapter_config or {},
        "url": url or "",
        "protocol": protocol or "",
        "secret_encrypted_value": encrypted_secret,
        "secret_headers": encrypted_headers or {},
        "allowed": allowlist["allowed"],
        "floor": allowlist["floor"],
        "stack": allowlist["stack"],
        "verify_ssl": settings.MODEL_LISTING_SSL_VERIFY,
        "install_target": install_target,
        "timeout_s": settings.MODEL_LISTING_WORKER_TIMEOUT,
    }


async def start_listing(
    *,
    project,
    adapter_id: str,
    adapter_version: str,
    protocol: str,
    url: str,
    adapter_config: dict | None,
    encrypted_secret: str | None,
    encrypted_headers: dict[str, str] | None,
    refresh: bool,
    fallback_models: list[str],
) -> dict:
    """Return the listing now, or a job handle when the worker must run (ADR 0009).

    A fresh cache entry (and no ``refresh``) is a single-shot ``ready`` response.
    A miss/refresh **dispatches** the worker and returns immediately with a
    ``warming`` handle, so a cold adapter build (venv + Chromium, minutes) does not
    block the request or silently fall back; the UI polls :func:`listing_status`.
    """
    key = cache_key(project.pid, adapter_id, adapter_version, protocol, url, adapter_config)
    if not refresh:
        cached = get_cached(key)
        if cached is not None:
            return {"status": "ready", "models": list(cached), "error": None, "job_id": None}

    spec = await build_spec(
        project=project,
        adapter_id=adapter_id,
        adapter_version=adapter_version,
        protocol=protocol,
        url=url,
        adapter_config=adapter_config,
        encrypted_secret=encrypted_secret,
        encrypted_headers=encrypted_headers,
    )
    job_id = await celery_service.start_list_models(spec)
    cache.set(_JOB_PREFIX + job_id, {"key": key, "fallback": list(fallback_models)}, _JOB_TTL)
    return {"status": "warming", "models": [], "error": None, "job_id": job_id}


async def listing_status(job_id: str) -> dict:
    """The state of a dispatched listing: ``warming``, ``ready`` or ``error``.

    On success the list is cached under the job's key; on a terminal failure the
    adapter's declared models are returned with a non-fatal error.
    """
    job = cache.get(_JOB_PREFIX + job_id) or {}
    fallback = list(job.get("fallback") or [])
    state = await celery_service.get_list_models_state(job_id)

    if state == "SUCCESS":
        result = await celery_service.get_list_models_result(job_id) or {}
        models = result.get("models") or []
        if models:
            if job.get("key"):
                set_cached(job["key"], models)
            cache.delete(_JOB_PREFIX + job_id)
            return {"status": "ready", "models": list(models), "error": None, "job_id": job_id}
        cache.delete(_JOB_PREFIX + job_id)
        return {
            "status": "error",
            "models": fallback,
            "error": result.get("error") or "no models were listed",
            "job_id": job_id,
        }
    if state in ("FAILURE", "REVOKED"):
        return {
            "status": "error",
            "models": fallback,
            "error": "the model listing worker failed",
            "job_id": job_id,
        }
    return {"status": "warming", "models": [], "error": None, "job_id": job_id}


def encrypt_form_secret(secret: str) -> str:
    """Encrypt a key typed into the unsaved form so it travels to the worker (I7)."""
    return encrypt_value(secret)
