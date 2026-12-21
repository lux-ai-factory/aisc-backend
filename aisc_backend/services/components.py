"""
Components as the API reports them, and the preset/advanced payloads that fill one
(ADR 0009).

An endpoint component is a URL, a protocol, an adapter id/version and that
adapter's config as JSON, with its key in the project's secret store (the
component names the key; it never holds the value). A preset is a starting point:
it fills the columns and the adapter config, and "Custom" opens the adapter-plus-
config form for everything else. Presets are declared in
``aisc_plugin_interface.adapters``, so adding one is a registration.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from aisc_backend.models.ai_system import AIComponent, AIComponentType
from aisc_backend.services import component_roles
from aisc_backend.services import component_secrets as secrets
from aisc_plugin_interface.adapters import (
    BUILTIN_ADAPTERS,
    DataAdapter,
    EndpointAdapter,
    Secret,
    SourceAdapter,
    Turn,
    compat,
    preset as get_preset,
)

#: The registry strings that are not (yet) components.
KINDS = tuple(AIComponentType.values)


def _manifest_has_role(manifest: dict, role: str) -> bool:
    """Whether a catalogue manifest fills ``role`` (ADR 0016).

    Reads the manifest's ``roles`` (falling back to ``kind`` for an older plugin),
    normalising the ``data`` kind to the ``reader`` role, so a composite adapter
    (a source + a reader, say) is found in **each** of its columns.
    """
    roles = manifest.get("roles") or ([manifest.get("kind")] if manifest.get("kind") else [])
    return role in {"reader" if r == "data" else r for r in roles}


@dataclass(frozen=True)
class Target:
    """What an endpoint adapter builds a request against: a URL and its protocol.

    The adapter's own config (its model name, headers, templates) is the adapter
    instance's ``config``; the component's kind and adapter id are the caller's.
    """

    url: str = ""
    protocol: str = ""


def builtin_adapter(adapter_id: str) -> type[EndpointAdapter] | None:
    for cls in BUILTIN_ADAPTERS:
        if getattr(cls, "id", "") == adapter_id and issubclass(cls, EndpointAdapter):
            return cls
    return None


def adapter_class(adapter_id: str) -> type[EndpointAdapter] | None:
    """The adapter for an id: the standard library first, then any package the
    plugin-manager discovered ships it (ADR 0009)."""
    cls = builtin_adapter(adapter_id)
    if cls is not None:
        return cls
    try:
        from aisc_plugins.routers.plugin import plugin_loader
    except Exception:  # pragma: no cover - the loader is present in the app
        return None
    for package, versions in (plugin_loader.list_adapters() or {}).items():
        if package == "aisc-plugin-interface":
            continue
        for version, entry in versions.items():
            for manifest in entry.get("adapters", []):
                if manifest.get("id") == adapter_id and _manifest_has_role(manifest, "endpoint"):
                    try:
                        return plugin_loader.load_adapter(package, version, adapter_id)
                    except Exception:
                        return None
    return None


def builtin_data_adapter(adapter_id: str) -> type[DataAdapter] | None:
    for cls in BUILTIN_ADAPTERS:
        if getattr(cls, "id", "") == adapter_id and issubclass(cls, DataAdapter):
            return cls
    return None


def data_adapter_class(adapter_id: str) -> type[DataAdapter] | None:
    """The data adapter for an id: the standard library first, then a discovered
    package (ADR 0009). Mirrors :func:`adapter_class` for the data kind."""
    cls = builtin_data_adapter(adapter_id)
    if cls is not None:
        return cls
    try:
        from aisc_plugins.routers.plugin import plugin_loader
    except Exception:  # pragma: no cover - the loader is present in the app
        return None
    for package, versions in (plugin_loader.list_adapters() or {}).items():
        if package == "aisc-plugin-interface":
            continue
        for version, entry in versions.items():
            for manifest in entry.get("adapters", []):
                if manifest.get("id") == adapter_id and _manifest_has_role(manifest, "reader"):
                    try:
                        return plugin_loader.load_adapter(package, version, adapter_id)
                    except Exception:
                        return None
    return None


def builtin_source_adapter(adapter_id: str) -> type[SourceAdapter] | None:
    for cls in BUILTIN_ADAPTERS:
        if getattr(cls, "id", "") == adapter_id and issubclass(cls, SourceAdapter):
            return cls
    return None


def source_adapter_class(adapter_id: str) -> type[SourceAdapter] | None:
    """The source adapter for an id: the standard library first, then a discovered
    package (ADR 0014). Mirrors :func:`data_adapter_class` for the source kind."""
    cls = builtin_source_adapter(adapter_id)
    if cls is not None:
        return cls
    try:
        from aisc_plugins.routers.plugin import plugin_loader
    except Exception:  # pragma: no cover - the loader is present in the app
        return None
    for package, versions in (plugin_loader.list_adapters() or {}).items():
        if package == "aisc-plugin-interface":
            continue
        for version, entry in versions.items():
            for manifest in entry.get("adapters", []):
                if manifest.get("id") == adapter_id and _manifest_has_role(manifest, "source"):
                    try:
                        return plugin_loader.load_adapter(package, version, adapter_id)
                    except Exception:
                        return None
    return None


def resolve_data_adapter(
    format: str = "",
    adapter_id: str | None = None,
    accepts: set[str] | list[str] | None = None,
) -> type[DataAdapter] | None:
    """The data adapter for a component's format, or an explicit adapter id.

    With an ``adapter_id`` the named adapter wins (the caller validates it fits).
    Otherwise the first installed data adapter whose ``reads`` include the format
    (or ``*``); when ``accepts`` is given, its ``produces`` must intersect the slot's
    accepted value types. This is the data counterpart of
    :func:`resolve_endpoint_adapter`, so the form can show the auto-picked adapter
    (``csv``, ``tsv``, ``parquet``, ``onnx``; a custom package may add more). ADR 0011
    trimmed the standard library; an unknown format resolves to ``None``.
    """
    if adapter_id:
        return data_adapter_class(adapter_id)
    classes = [a for a in installed_adapters() if issubclass(a, DataAdapter)]
    wanted = set(accepts) if accepts else None
    f = format or ""

    def fits(cls: type[DataAdapter]) -> bool:
        reads = getattr(cls, "reads", ()) or ()
        if reads and "*" not in reads and f not in reads:
            return False
        if wanted is not None and not (set(getattr(cls, "produces", ()) or ()) & wanted):
            return False
        return True

    # An exact `reads` match wins over the `*` raw-file fallback, so a reference
    # (`url`/`hf`) picks its converter rather than `file`.
    for cls in classes:
        if f and f in (getattr(cls, "reads", ()) or ()) and fits(cls):
            return cls
    for cls in classes:
        if fits(cls):
            return cls
    return None


def needs_worker(cls: type | None) -> bool:
    """Does listing this adapter's models require the eval worker (ADR 0009)?

    A builtin adapter is dependency-free by construction and runs in-process. A
    plugin-shipped adapter that overrides ``list_models`` may need deps the backend
    does not have (a browser), so it runs on the worker; one that only declares
    static ``models`` needs nothing and stays in-process.
    """
    if cls is None:
        return False
    if builtin_adapter(getattr(cls, "id", "")) is not None:
        return False
    return getattr(cls, "list_models", None) is not EndpointAdapter.list_models


def resolve_endpoint_adapter(
    adapter_id: str | None = None, protocol: str | None = None
) -> type[EndpointAdapter] | None:
    """The endpoint adapter class for an id, or the default for a protocol.

    Resolved from :func:`installed_adapters` (the standard library plus every
    discovered package, ADR 0009), so a component with no explicit
    ``adapter`` still lists models through its protocol's adapter. The caller
    instantiates the class with the component's config.
    """
    classes = [a for a in installed_adapters() if issubclass(a, EndpointAdapter)]
    if adapter_id:
        return next((a for a in classes if getattr(a, "id", "") == adapter_id), None)
    if protocol:
        return next((a for a in classes if getattr(a, "speaks", "") == protocol), None)
    return None


def validate_config(adapter_id: str, config: dict | None) -> dict:
    """Validate a component's adapter config with the adapter's pydantic ``Config``.

    An unknown adapter (one whose package is not importable here) is stored as
    given; the worker validates it against the same ``Config`` at run time. The
    lookup covers endpoint and data adapters (ADR 0009).
    """
    cls = (adapter_class(adapter_id) or data_adapter_class(adapter_id)) if adapter_id else None
    if cls is None:
        return dict(config or {})
    return cls.Config.model_validate(config or {}).model_dump()


def adapter_install_target(adapter_id: str) -> dict | None:
    """Where a worker installs an adapter from and how it imports it, when it is
    not in the standard library (ADR 0009). ``None`` means builtin: the worker
    always installs ``aisc-plugin-interface`` and resolves the id from it."""
    if not adapter_id or builtin_adapter(adapter_id) is not None:
        return None
    try:
        from aisc_plugins.routers.plugin import plugin_loader
    except Exception:  # pragma: no cover - the loader is present in the app
        return None
    for package, versions in (plugin_loader.list_adapters() or {}).items():
        if package == "aisc-plugin-interface":
            continue
        for version, entry in versions.items():
            for manifest in entry.get("adapters", []):
                if manifest.get("id") == adapter_id:
                    return {
                        "package": package,
                        "version": version,
                        "source": entry.get("source", ""),
                        "module": manifest.get("module", ""),
                        "class_name": manifest.get("class", ""),
                    }
    return None


def component_address(component: AIComponent) -> str:
    """The address an endpoint talks to (ADR 0017).

    An endpoint is an **address source + a translator**: the address lives on the
    source's descriptor (``source_config['url']``); the legacy ``url`` column is a
    fallback. A data component's address is its ``url`` (unused in practice).
    """
    if component.component_type == AIComponentType.ENDPOINT:
        config = component.source_config or {}
        return str(config.get("url") or component.url or "")
    return component.url or ""


def target_of(component: AIComponent) -> Target:
    return Target(url=component_address(component), protocol=component.protocol or "")


def installed_adapters() -> list[type]:
    """The standard library plus every adapter a discovered package ships (ADR
    0009). A package that cannot be imported is skipped: the catalogue, not
    this call, reports it."""
    classes: list[type] = list(BUILTIN_ADAPTERS)
    try:
        from aisc_plugins.routers.plugin import plugin_loader
    except Exception:  # pragma: no cover - the loader is present in the app
        return classes
    for package, versions in (plugin_loader.list_adapters() or {}).items():
        if package == "aisc-plugin-interface":
            continue
        for version, entry in versions.items():
            for manifest in entry.get("adapters", []):
                try:
                    classes.append(plugin_loader.load_adapter(package, version, manifest["id"]))
                except Exception:
                    continue
    return classes


def slot_fit(slot, component: AIComponent, adapters: list[type]) -> tuple[bool, list[str]]:
    """Whether a component may fill a plugin slot, and with which adapters.

    One rule, from ``aisc_plugin_interface.adapters.compat`` (ADR 0009). A
    datashape component carries its own value, so it needs no adapter and fits a
    slot that accepts ``json`` directly. A reference model/dataset (format
    ``hf``/``url``) fits through the data adapter that reads that format — e.g. a
    plugin-shipped ``remote`` adapter (ADR 0012).
    """
    accepts = compat.accepts_of(slot)
    if component.component_type == AIComponentType.ENDPOINT:
        classes = compat.endpoint_slot_candidates(
            component.protocol or "",
            slot,
            [a for a in adapters if issubclass(a, EndpointAdapter)],
        )
        return bool(classes), [a.id for a in classes]
    if component.component_type == AIComponentType.DATASHAPE:
        return "json" in accepts, []
    classes = compat.data_slot_candidates(
        component.format or "",
        slot,
        [a for a in adapters if issubclass(a, DataAdapter)],
    )
    if classes:
        return True, [a.id for a in classes]
    # No adapter for the format: a slot that accepts raw "file" bytes gets a core
    # passthrough (the bytes themselves), not an adapter (ADR 0011).
    if "file" in accepts:
        return True, []
    return False, []


def resolve_input_adapter(
    slot,
    component: AIComponent,
    requested: str | None,
    config: dict | None,
    adapters: list[type],
    component_roles_list: list[str] | None = None,
) -> tuple[str, str, dict]:
    """The adapter for one evaluation input (ADR 0009).

    An explicit request wins unless the slot locks the choice
    (``adapter_required``); otherwise the slot's default, otherwise the first that
    fits. Raises ``ValueError`` when the requested adapter does not fit the
    component. Returns ``(adapter_id, adapter_version, config)``.
    """
    required_roles = (getattr(slot, "roles", None) or []) if slot is not None else []
    if required_roles:
        have_roles = (
            component_roles_list if component_roles_list is not None
            else getattr(component, "roles", []) or []
        )
        if not component_roles.roles_fit(have_roles, required_roles):
            effective = set(component_roles.effective_roles(have_roles))
            missing = sorted(
                set(component_roles.normalize_roles(required_roles)) - effective
            )
            raise ValueError(
                f"component {component.name!r} does not have required role(s): "
                f"{', '.join(missing)}"
            )
    fits, adapter_ids = slot_fit(slot, component, adapters) if slot is not None else (True, [])
    locked = bool(getattr(slot, "adapter_required", False)) and getattr(slot, "adapter", None)
    if locked:
        chosen = slot.adapter
    else:
        chosen = requested or (getattr(slot, "adapter", None) if slot is not None else None)
    if not chosen:
        chosen = adapter_ids[0] if adapter_ids else ""
    if chosen and adapter_ids and chosen not in adapter_ids:
        raise ValueError(
            f"adapter {chosen!r} does not fit component {component.name!r}"
        )
    if (
        not fits
        and component.component_type in (AIComponentType.DATASET, AIComponentType.MODEL)
    ):
        # A clear, user-visible failure instead of a silent raw-bytes fallback: no
        # installed data adapter reads this format and the slot takes no raw file.
        raise ValueError(
            f"no adapter for format {component.format or 'unknown'!r} on component "
            f"{component.name!r}; upload a supported format or choose a data adapter"
        )
    cls = next((a for a in adapters if getattr(a, "id", "") == chosen), None)
    if cls is not None and config is not None:
        config = cls.Config.model_validate(config).model_dump()
    return chosen, (getattr(cls, "version", "") if cls is not None else ""), dict(config or {})


def provenance_of(
    component: AIComponent, adapter_id: str, adapter_version: str, config: dict
) -> dict:
    """The endpoint snapshot recorded on an input at dispatch (ADR 0009). Secrets
    are never in the config, and the hash is over the config alone."""
    import hashlib
    import json

    digest = hashlib.sha256(
        json.dumps(config or {}, sort_keys=True, default=str).encode()
    ).hexdigest()
    return {
        "url": component.url or "",
        "protocol": component.protocol or "",
        "adapter": adapter_id,
        "version": adapter_version,
        "config_hash": digest,
    }


def face_for(slot, component: AIComponent, adapter_id: str, adapters: list[type]) -> str:
    """The face protocol a plugin speaks for this input: the accepted face the
    chosen adapter serves (ADR 0009). Empty when the slot is unknown."""
    cls = next((a for a in adapters if getattr(a, "id", "") == adapter_id), None)
    serves = set(getattr(cls, "serves", ()) or ()) if cls is not None else set()
    accepts = compat.accepts_of(slot) if slot is not None else set()
    common = sorted(serves & accepts)
    if common:
        return common[0]
    return component.protocol or ""


async def resolve_secret(component: AIComponent) -> Secret:
    """The component's key and secret headers, resolved for one call. The value is
    read only here, immediately before the adapter uses it."""
    key_name = component.secret_key or secrets.component_key_name(component.pid)
    key = await secrets.get_secret(component.project_id, key_name)
    headers: dict[str, str] = {}
    for header in await secrets.secret_header_names(component):
        value = await secrets.get_secret(
            component.project_id, secrets.component_header_name(component.pid, header)
        )
        if value is not None:
            headers[header] = value
    return Secret(key=key, headers=headers)


async def component_row(component: AIComponent) -> dict:
    # A file component's auto-picked data adapter (its `format` → adapter); the
    # explicit override, if any, is `component.adapter`. ADR 0009/0010.
    data_adapter = ""
    if component.component_type in (AIComponentType.DATASET, AIComponentType.MODEL):
        cls = resolve_data_adapter(component.format or "", None)
        data_adapter = getattr(cls, "id", "") if cls is not None else ""
    return {
        "pid": str(component.pid),
        "name": component.name,
        "description": component.description or "",
        "component_type": component.component_type,
        "format": component.format or "",
        "source": component.source or "upload",
        "source_config": component.source_config or {},
        "data": component.data or "",
        "file_size": component.file_size,
        "json_value": component.json_value or {},
        "source_dataset_pid": str(component.source_dataset.pid) if component.source_dataset_id else None,
        "url": component_address(component),
        "protocol": component.protocol or "",
        "adapter": component.adapter or "",
        "data_adapter": data_adapter,
        "adapter_version": component.adapter_version or "",
        "adapter_config": component.adapter_config or {},
        "preset": component.preset or "",
        "secret_key": component.secret_key or "",
        "has_secret": await secrets.component_key_set(component),
        "secret_headers": await secrets.secret_header_names(component),
        "roles": await component_roles.roles_of(component),
    }


def apply_preset(component: AIComponent, preset_id: str, fields: dict) -> None:
    """Fill a component from a preset's form. The key (``secret``) is handled by
    the caller, which owns the store."""
    form = get_preset(preset_id)
    if form is None:
        raise ValueError(f"unknown preset {preset_id!r}")
    component.component_type = form.kind
    component.preset = preset_id
    if form.protocol:
        component.protocol = form.protocol
    if form.adapter:
        component.adapter = form.adapter
    config = dict(component.adapter_config or {})
    for field in form.fields:
        if field.key not in fields:
            continue
        value = fields[field.key]
        if field.target == "url":
            component.url = str(value or "")
        elif field.target == "config":
            config[field.config_key or field.key] = value
        # target == "secret" is stored by the caller
    component.adapter_config = config


def read_preset(component: AIComponent) -> dict:
    """The values a preset's form shows when reopening the component. The key is
    never read back; only whether one is stored."""
    form = get_preset(component.preset) if component.preset else None
    if form is None:
        return {"preset": component.preset or "", "fields": {}}
    fields: dict[str, Any] = {}
    for field in form.fields:
        if field.target == "url":
            fields[field.key] = component.url or ""
        elif field.target == "config":
            fields[field.key] = (component.adapter_config or {}).get(field.config_key or field.key)
    return {"preset": form.id, "fields": fields}


async def try_component(
    component: AIComponent,
    *,
    input: Any = "ping",
    history: list | None = None,
    params: dict | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """One call through the component's adapter, as a test would make it.
    Never raises for an HTTP or network failure."""
    cls = builtin_adapter(component.adapter) if component.adapter else None
    if cls is None:
        return {
            "ok": False, "error": "test_runs_on_worker",
            "detail": "this adapter runs on the worker; test it from a run",
            "latency_ms": 0,
        }
    adapter = cls(component.adapter_config or None)
    secret = await resolve_secret(component)
    target = target_of(component)
    request = adapter.build_request(
        target, secret, turn=Turn(input=input, history=history or [], params=params or {})
    )
    start = time.monotonic()
    try:
        if client is not None:
            response = await _send(client, request)
        else:
            async with httpx.AsyncClient(timeout=60) as owned:
                response = await _send(owned, request)
    except httpx.HTTPError as exc:
        return {
            "ok": False, "error": "unreachable", "detail": str(exc),
            "latency_ms": round((time.monotonic() - start) * 1000),
        }
    latency_ms = round((time.monotonic() - start) * 1000)
    answer = adapter.parse_response(response.status_code, response.text, target)
    return {
        "ok": answer.ok,
        "answer": answer.answer,
        "refused": answer.refused,
        "refusal_reason": answer.refusal_reason,
        "error": answer.error,
        "detail": answer.detail,
        "capabilities": answer.capabilities,
        "latency_ms": latency_ms,
    }


async def _send(client: httpx.AsyncClient, request) -> httpx.Response:
    kwargs: dict[str, Any] = {"headers": request.headers}
    if request.json_body is not None:
        kwargs["json"] = request.json_body
    elif request.text_body is not None:
        kwargs["content"] = request.text_body
    return await client.request(request.method, request.url, **kwargs)
