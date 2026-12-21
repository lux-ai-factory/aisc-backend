import base64
import json
import uuid
from typing import Any

import httpx

from aisc_backend.repositories import file_repository
from aisc_backend.services.feature_derivation import derive_features
from aisc_backend.utils.encryption import decrypt_value
from aisc_plugin_interface import ModelListingError, list_openai_models
from aisc_plugin_interface.adapters import Secret, SourceContext
from config.settings import DATASHAPE_WORKER_TIMEOUT, MODEL_LISTING_SSL_VERIFY

from asgiref.sync import sync_to_async
from django.db import transaction
from ninja import Router, Schema, Query
from ninja.errors import HttpError
from pydantic import Field

from aisc_backend.audit.clerk import clerk
from aisc_backend.audit.log import log_action
from aisc_backend.services import celery_service

from aisc_backend.auth.access import (
    caller_of,
    owner_or_403,
    refuse_losing_last_owner,
    role_or_404,
)
from aisc_backend.auth.membership import InvalidMembership, validate_role
from aisc_backend.repositories.membership_repository import MembershipRepository

from aisc_evaluation.models import EvaluationStatus
from aisc_backend.models import AIComponent, AIComponentSource, AIComponentType, Project, ProjectStatus
from aisc_backend.models.common import StorageContainer
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.repositories.ai_component_repository import AISystemRepository, AIComponentRepository
from aisc_backend.services import component_secrets as component_secrets
from aisc_backend.services import components as component_service
from aisc_backend.services import model_listing
from django.http import JsonResponse
from aisc_evaluation.repositories.evaluation_repository import EvaluationRepository
from aisc_backend.repositories.project_repository import ProjectRepository
from aisc_evaluation.repositories.measurement_repository import MeasurementRepository
from aisc_backend.repositories.project_config_repository import ProjectConfigRepository
from aisc_backend.schemas.ai_system import (
    AISystemDetailOutSchema,
    AIComponentOutSchema,
    AIComponentInSchema,
)
from aisc_evaluation.schemas.evaluation import EvaluationDetailOutSchema
from aisc_evaluation.schemas.measure import MeasurementAggregationResponse, MeasurementAggregationRequest, \
    DimensionKeysResponse, DimensionValuesResponse
from aisc_backend.schemas.project import (
    ProjectOutSchema,
    ProjectInSchema,
    ProjectDetailsOutSchema,
)


router = Router(tags=["project"])

project_repository = ProjectRepository()
ai_system_repository = AISystemRepository()
ai_component_repository = AIComponentRepository()
project_config_repository = ProjectConfigRepository()
evaluation_repository = EvaluationRepository()
measurement_repository = MeasurementRepository()
membership_repository = MembershipRepository()


class EvaluationInputTemplateEntrySchema(Schema):
    component_pid: uuid.UUID
    value: dict = Field(default_factory=dict)


@router.post("", response=ProjectOutSchema)
async def create_project(request, data: ProjectInSchema):
    # The person who starts a project owns it — project never exists unowned.
    caller = caller_of(request)
    project = await sync_to_async(_create_project_with_owner)(
        data.name, caller.subject, caller.email
    )
    # AUDIT: who created which project (best-effort; never breaks the create)
    await sync_to_async(log_action)(
        request, action="create", resource_type="project",
        resource_id=str(project.pid), metadata={"projectPid": str(project.pid), "name": project.name})
    return project


def _create_project_with_owner(name: str, subject: str, email: str | None) -> Project:
    """Create the project and its first owner in one transaction.

    Sync ORM on purpose: Django's Atomic has no async context manager, so the
    two inserts must share one connection, which the async path cannot give.
    """
    with transaction.atomic():
        project = Project(name=name, status=ProjectStatus.Created)
        project.save()
        ProjectMember.objects.create(
            project=project, subject=subject, email=email or "",
            role=MembershipRole.Owner,
        )
    return project


@router.patch("/{pid}", response=ProjectOutSchema)
async def update_project(request, pid: uuid.UUID, data: ProjectInSchema):
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    updated = await project_repository.patch(project, data)
    # AUDIT: who renamed which project, and to what
    await sync_to_async(log_action)(
        request, action="update", resource_type="project",
        resource_id=str(pid), metadata={"projectPid": str(pid), "name": data.name})
    return updated


@router.delete("/{pid}", response={204: None})
async def delete_project(request, pid: uuid.UUID):
    """Delete a project and its project-owned rows (owners and admins only)."""
    project = await project_repository.get(pid)
    await owner_or_403(request, project)
    name = project.name
    await project_repository.delete(project)
    await sync_to_async(log_action)(
        request, action="delete", resource_type="project",
        resource_id=str(pid), metadata={"projectPid": str(pid), "name": name})
    return 204, None


@router.get("", response=list[ProjectOutSchema])
async def get_projects(request):
    caller = caller_of(request)
    if caller.has_role("admin"):
        return await project_repository.get_all()
    return await membership_repository.projects_for(caller.subject)


@router.get("/by-name/{name}", response=ProjectOutSchema)
async def get_project_by_name(request, name):
    project = await project_repository.get_one(name=name)
    await role_or_404(request, project)
    return project


@router.get("/{pid}", response=ProjectDetailsOutSchema)
async def get_project_details(request, pid: uuid.UUID):
    project = await project_repository.get(pid, True)
    await role_or_404(request, project)
    return project


class MemberIn(Schema):
    subject: str
    email: str | None = None
    role: str = "viewer"


class MemberRoleIn(Schema):
    role: str


class MemberOut(Schema):
    subject: str
    email: str
    role: str


@router.get("/{pid}/members", response=list[MemberOut])
async def project_members(request, pid: uuid.UUID):
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    return await membership_repository.members(project)


@router.post("/{pid}/members", response=MemberOut)
async def add_project_member(request, pid: uuid.UUID, data: MemberIn):
    project = await project_repository.get(pid)
    await owner_or_403(request, project)
    try:
        role = validate_role(data.role)
    except InvalidMembership as exc:
        raise HttpError(422, str(exc))
    member = await membership_repository.add_member(
        project, data.subject, data.email, role
    )
    await sync_to_async(log_action)(
        request, action="member_added", resource_type="project_member",
        resource_id=data.subject, metadata={"projectPid": str(pid), "role": member["role"]})
    return MemberOut(**member)


@router.put("/{pid}/members/{subject}", response=MemberOut)
async def set_project_member_role(request, pid: uuid.UUID, subject: str, data: MemberRoleIn):
    project = await project_repository.get(pid)
    await owner_or_403(request, project)
    try:
        wanted = validate_role(data.role)
    except InvalidMembership as exc:
        raise HttpError(422, str(exc))
    if wanted != "owner":
        await refuse_losing_last_owner(project, subject)
    member = await membership_repository.add_member(project, subject, None, wanted)
    await sync_to_async(log_action)(
        request, action="member_role_changed", resource_type="project_member",
        resource_id=subject, metadata={"projectPid": str(pid), "role": member["role"]})
    return MemberOut(**member)


@router.delete("/{pid}/members/{subject}", response={204: None})
async def remove_project_member(request, pid: uuid.UUID, subject: str):
    project = await project_repository.get(pid)
    await owner_or_403(request, project)
    await refuse_losing_last_owner(project, subject)
    if not await membership_repository.remove_member(project, subject):
        raise HttpError(404, f"{subject!r} is not in this project")
    await sync_to_async(log_action)(
        request, action="member_removed", resource_type="project_member",
        resource_id=subject, metadata={"projectPid": str(pid)})
    return 204, None


@router.get("/{pid}/logs", response=dict)
async def get_project_logs(request, pid: uuid.UUID):
    """The project's ledger events, for any member of it. Same door as
    /audit/project/{pid}, under the project route for the webapp."""
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    return {"events": clerk.list_events(limit=1000, project_id=str(pid))}


@router.get("/{pid}/tasks", response=dict)
async def get_project_tasks(request, pid: uuid.UUID):
    """The celery tasks of this project's evaluations only. A member sees its
    own project's tasks and nothing else."""
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    evaluations = await evaluation_repository.failed_or_active_for_project(project)
    tasks = []
    for evaluation in evaluations:
        task_id = getattr(evaluation, "task", None)
        state = await celery_service.get_evaluation_task_state(task_id)
        if task_id is not None:
            tasks.append({
                "evaluation_pid": str(evaluation.pid),
                "task_id": str(task_id),
                "state": state,
            })
    return {"tasks": tasks}


async def derive_datashape(source_dataset: AIComponent) -> dict:
    """Best-effort derivation of a full data shape from a dataset component.

    The resolved data adapter produces the table (ADR 0013): an uploaded/builtin
    format runs in-process (csv/tsv/parquet); a ``url`` origin or a plugin-shipped
    adapter runs on the eval worker (which downloads the URL and has the deps).
    """
    try:
        cls = component_service.resolve_data_adapter(
            source_dataset.format or "",
            source_dataset.adapter or None,
            accepts={"table", "records"},
        )
        if cls is None:
            return {}
        install_target = component_service.adapter_install_target(getattr(cls, "id", ""))
        source_id = source_dataset.source or "upload"
        is_upload = source_id == "upload"
        if is_upload and install_target is None and source_dataset.data:
            # An uploaded builtin format (csv/tsv/parquet): run it in-process.
            content = _dataset_source_bytes(source_dataset)
            table = cls(source_dataset.adapter_config or {}).load(content, "table")
            return derive_features(table, str(source_dataset.pid), source_dataset.format or "")
        # A non-upload source or a plugin-shipped reader: the worker runs it.
        source_target = component_service.adapter_install_target(source_id)
        spec = {
            "source": source_id,
            "source_config": source_dataset.source_config or {},
            "component_type": source_dataset.component_type,
            "source_module": (source_target or {}).get("module", ""),
            "source_class": (source_target or {}).get("class_name", ""),
            "secret_encrypted_value": await model_listing.encrypted_secret_for(source_dataset),
            "adapter": getattr(cls, "id", "") or "",
            "module": (install_target or {}).get("module", ""),
            "class": (install_target or {}).get("class_name", ""),
            "config": source_dataset.adapter_config or {},
            "install_target": install_target,
            "source_b64": (
                base64.b64encode(_dataset_source_bytes(source_dataset)).decode("ascii")
                if is_upload
                else ""
            ),
            "source_format": source_dataset.format or "",
            "source_dataset_pid": str(source_dataset.pid),
            "timeout_s": DATASHAPE_WORKER_TIMEOUT,
        }
        result = await celery_service.derive_datashape(spec, DATASHAPE_WORKER_TIMEOUT)
        return (result or {}).get("datashape") or {}
    except Exception:
        return {}


def _dataset_source_bytes(source_dataset: AIComponent) -> bytes:
    """The stored artifact's bytes for an uploaded data component."""
    response = file_repository.get_object(
        bucket_name=StorageContainer.Datasets, object_name=source_dataset.data
    )
    return response["Body"].read()


#: Feature fields a user may edit on a derived data shape; the rest (name, dtype,
#: min/max/mean/std, counts) comes from the derivation.
_DATASHAPE_EDITABLE_FIELDS = ("semantic_type", "role", "category_mapping", "categories")


def merge_datashape_edits(derived: dict, incoming: dict) -> dict:
    """Overlay the client's feature edits onto a derived DataShape document.

    The client sends only ``features`` (its own list); the envelope
    (``source_dataset_pid``, ``source_format``, ``derived_at``, ``row_count``,
    ``version``) must come from the derivation so the stored document validates
    as a ``DataShape``.
    """
    incoming_features = (incoming or {}).get("features")
    if not isinstance(incoming_features, list) or not incoming_features:
        return derived
    edits = {
        feature.get("name"): feature
        for feature in incoming_features
        if isinstance(feature, dict) and feature.get("name")
    }
    merged = []
    for feature in derived.get("features", []):
        edit = edits.get(feature.get("name"), {})
        merged.append({
            **feature,
            **{key: edit[key] for key in _DATASHAPE_EDITABLE_FIELDS if key in edit},
        })
    result = dict(derived)
    result["features"] = merged or derived.get("features", [])
    return result


def _apply_endpoint_payload(component: AIComponent, data: AIComponentInSchema) -> None:
    """Fill an endpoint component from a preset form or the advanced payload
    (ADR 0009). A field left out keeps the component's current value."""
    if data.preset:
        try:
            component_service.apply_preset(component, data.preset, data.fields or {})
        except ValueError as exc:
            raise HttpError(400, str(exc)) from exc
    if data.component_type is not None:
        component.component_type = data.component_type
    if data.protocol is not None:
        component.protocol = data.protocol
    if data.url is not None:
        component.url = data.url
    if data.adapter is not None:
        component.adapter = data.adapter
    if data.adapter_version is not None:
        component.adapter_version = data.adapter_version
    if data.secret_key is not None:
        component.secret_key = data.secret_key
    if data.adapter_config is not None:
        try:
            component.adapter_config = component_service.validate_config(
                component.adapter, data.adapter_config
            )
        except Exception as exc:
            raise HttpError(400, f"adapter config is invalid: {exc}") from exc
    elif data.preset:
        # A preset's config is validated too (it fills adapter_config).
        try:
            component.adapter_config = component_service.validate_config(
                component.adapter, component.adapter_config
            )
        except Exception as exc:
            raise HttpError(400, f"adapter config is invalid: {exc}") from exc


async def _store_component_secret(component: AIComponent, data: AIComponentInSchema) -> None:
    """Store the component's key and secret headers in the project's secret store.

    The key is kept under ``component:<pid>:key`` and the component records that
    name; a component may instead reference an existing project secret by key.
    """
    if data.secret is not None:
        key_name = component.secret_key or component_secrets.component_key_name(component.pid)
        if data.secret == "":
            await component_secrets.clear_secret(component.project_id, key_name)
        else:
            await component_secrets.set_secret(component.project_id, key_name, data.secret)
            if component.secret_key != key_name:
                component.secret_key = key_name
                await component.asave(update_fields=["secret_key"])
    for header, value in (data.secret_headers or {}).items():
        if value == "":
            await component_secrets.remove_secret_header(component, header)
        else:
            await component_secrets.set_secret_header(component, header, value)


@router.get("/{pid}/aisystem", response=AISystemDetailOutSchema)
async def get_project_aisystem(request, pid: uuid.UUID):
    project = await project_repository.get(pid, True)
    await role_or_404(request, project)
    system = await ai_system_repository.get_with_components(project)
    if system is None:
        await ai_system_repository.get_or_create_for_project(project)
        system = await ai_system_repository.get_with_components(project)
    return {
        "pid": system.pid,
        "name": system.name,
        "description": system.description,
        "components": [
            await component_service.component_row(component)
            for component in system.get_components()
        ],
    }


class ValidateSourceIn(Schema):
    #: The source-adapter id and its descriptor (ADR 0014).
    source: str
    source_config: dict = Field(default_factory=dict)
    #: The component's Type, context the source may need (e.g. HF model vs dataset).
    component_type: str = ""
    #: A typed token or a stored project secret's key (never both required).
    secret: str | None = None
    secret_key: str | None = None


class ValidateSourceOut(Schema):
    exists: bool = False
    status: int | None = None
    #: The format derived from the source URL path, if any (a **file** signal).
    format: str | None = None
    #: What the address looks like (ADR 0019): ``"file"`` | ``"endpoint"`` |
    #: ``"unknown"``. Lets the UI reason about a URL without guessing.
    kind: str = "unknown"
    #: The target's ``Content-Type`` from the HEAD, when it answered.
    content_type: str | None = None
    error: str | None = None


def _format_from_url(url: str) -> str | None:
    """The file extension of a URL's **path** (lowercased), if it looks like a format.

    Only the path is considered, so a bare host (``https://example.com``) is not
    mistaken for a ``.com`` file.
    """
    from urllib.parse import urlsplit

    try:
        path = urlsplit(url).path
    except ValueError:
        path = url
    path = path.rstrip("/")
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return None
    ext = name.rsplit(".", 1)[-1].lower()
    return ext if ext.isalnum() and 1 <= len(ext) <= 32 else None


#: Content types that plainly say "file", not "service" (json/html are left out:
#: an API returns them). Used only as a secondary signal.
_FILE_CONTENT_TYPES = frozenset({
    "text/csv",
    "text/tab-separated-values",
    "application/pdf",
    "application/zip",
    "application/x-tar",
    "application/octet-stream",
    "application/vnd.ms-excel",
})


def _looks_like_file_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    base = content_type.split(";", 1)[0].strip().lower()
    return base in _FILE_CONTENT_TYPES or base.startswith(("image/", "audio/", "video/"))


@router.post("/{pid}/sources/validate", response=ValidateSourceOut)
async def validate_source(request, pid: uuid.UUID, data: ValidateSourceIn):
    """Check a source descriptor's target is reachable (a UI affordance, ADR 0014/0019).

    Resolves the source adapter (builtin, then plugin-shipped), asks it for the
    direct URL (``url_for``) and does an HTTP HEAD with the bearer token decrypted
    only here. The token is never logged, returned, or echoed (I7). The result is a
    neutral **reachability** answer plus a derived ``kind`` (``file``/``endpoint``/
    ``unknown``) so the UI can tell a file address from a live service; a source
    with no URL (e.g. ``upload``) is reported as reachable with no signal.
    """
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    cls = component_service.source_adapter_class(data.source)
    if cls is None:
        raise HttpError(400, f"Unknown source {data.source!r}")
    source = cls(data.source_config or {})
    # The component kind is context (never a source field): a source that maps to a
    # namespaced location builds the right URL from it (e.g. HF model vs dataset).
    context = SourceContext(component_type=data.component_type or "")
    url = source.url_for(data.source_config or {}, context=context)
    fmt = _format_from_url(url) if url else None
    if not url:
        if data.source == "upload":
            return ValidateSourceOut(exists=True, status=None, format=None, kind="unknown", error=None)
        return ValidateSourceOut(
            exists=False, status=None, format=None, kind="unknown", error="Enter a URL",
        )

    token = data.secret or ""
    if not token and data.secret_key:
        stored = await project_config_repository.get_secret_by_key(project.pid, data.secret_key)
        if stored is not None and stored.encrypted_value:
            token = decrypt_value(stored.encrypted_value)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        try:
            response = httpx.head(
                url, headers=headers, timeout=10.0, follow_redirects=True,
                verify=MODEL_LISTING_SSL_VERIFY,
            )
            status_code = response.status_code
            raw_content_type = (getattr(response, "headers", {}) or {}).get("content-type")
        except Exception:
            # Some servers/endpoints reject or close HEAD connections. Fall back
            # to a streaming GET (status headers only; never read the body).
            with httpx.stream(
                "GET", url, headers=headers, timeout=10.0,
                follow_redirects=True, verify=MODEL_LISTING_SSL_VERIFY,
            ) as response:
                status_code = response.status_code
                raw_content_type = (getattr(response, "headers", {}) or {}).get("content-type")
        content_type = str(raw_content_type) if raw_content_type else None
        # A file signal is the path's format, or a plainly-filey content type.
        is_file = bool(fmt) or _looks_like_file_content_type(content_type)
        if is_file:
            # File addresses must answer with a usable success/HEAD-allowed code.
            exists = 200 <= status_code < 400 or status_code in (405, 501)
            kind = "file" if exists else "unknown"
        else:
            # A pathless/endpoint URL answers HTTP at all => the service is
            # reachable, even if HEAD gets 401/403/404 (models can still work).
            exists = True
            kind = "endpoint"
        return ValidateSourceOut(
            exists=exists,
            status=status_code,
            format=fmt,
            kind=kind,
            content_type=content_type,
            error=None if exists else f"HTTP {status_code}",
        )
    except Exception:  # noqa: BLE001 - an unreachable URL is a result, not a crash
        return ValidateSourceOut(
            exists=False, status=None, format=fmt, kind="unknown",
            error="Could not reach the URL",
        )


_COMPONENT_SCOPES = ("assessed", "configurator", "test_tool")


@router.post("/{pid}/components", response=AIComponentOutSchema)
async def create_project_component(request, pid: uuid.UUID, data: AIComponentInSchema):
    if not data.name or not data.name.strip():
        raise HttpError(400, "Component name is required")
    scope = (data.scope or "").strip() or "assessed"
    if scope not in _COMPONENT_SCOPES:
        raise HttpError(400, "scope must be 'assessed', 'configurator' or 'test_tool'")
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    system = (
        await ai_system_repository.get_or_create_for_project(project)
        if scope == "assessed"
        else None
    )

    source_dataset = None
    json_value = data.json_value or {}
    if data.source_dataset_pid:
        source_dataset = await ai_component_repository.get(data.source_dataset_pid)
        if source_dataset is None or source_dataset.component_type != AIComponentType.DATASET:
            raise HttpError(400, "source_dataset must be a dataset component")
        if data.component_type == AIComponentType.DATASHAPE:
            # A datashape is stored as a complete DataShape document: derive the
            # envelope from the source dataset and overlay any edits the user made
            # to the features (the client sends just `features`). A partial
            # document fails the plugin's DataShape validation at run time.
            derived = await derive_datashape(source_dataset)
            if not derived:
                raise HttpError(400, "Could not derive a data shape from the source dataset")
            json_value = merge_datashape_edits(derived, json_value)

    if data.secret_key and not await project_config_repository.secret_exists(project.pid, data.secret_key):
        raise HttpError(400, "Configured API key secret does not exist in this project")

    component = AIComponent(
        name=data.name,
        description=data.description or "",
        component_type=data.component_type or AIComponentType.MODEL,
        source=data.source or AIComponentSource.UPLOAD,
        source_config=data.source_config or {},
        source_dataset=source_dataset,
        json_value=json_value,
        system=system,
        project=project,
        storage_container=(
            StorageContainer.Datasets
            if data.component_type == AIComponentType.DATASET
            else StorageContainer.Models
        ),
    )
    _apply_endpoint_payload(component, data)
    if data.format is not None:
        component.format = data.format
    if scope in ("configurator", "test_tool"):
        if (
            component.component_type != AIComponentType.ENDPOINT
            or component.adapter != "openai"
            or component.protocol != "openai-chat"
        ):
            raise HttpError(
                400,
                "configurator and test_tool scopes only accept OpenAI-compatible LLM "
                "endpoints (adapter 'openai', protocol 'openai-chat')",
            )
        if not (component.url or "").strip():
            raise HttpError(400, "an LLM endpoint needs a URL")
        component.preset = component.preset or "llm"
    saved = await ai_component_repository.save(component)
    await _store_component_secret(saved, data)
    await sync_to_async(log_action)(
        request, action="create", resource_type="component",
        resource_id=str(getattr(saved, "pid", "")),
        metadata={"projectPid": str(pid), "name": getattr(saved, "name", None),
                  "component_type": getattr(saved, "component_type", None),
                  "scope": scope})
    return await component_service.component_row(saved)


class ListModelsIn(Schema):
    url: str
    #: A key typed in the form (the component is not saved yet), or the name of a
    #: stored project secret to decrypt server-side. Never both required.
    secret: str | None = None
    secret_key: str | None = None
    #: An optional endpoint adapter (ADR 0009). When given, the adapter resolves
    #: the models; a static-model adapter needs no key.
    adapter: str | None = None
    adapter_config: dict | None = None
    #: Bypass the TTL cache and dispatch a fresh worker listing (the UI's
    #: "Refresh models"). Only meaningful for a worker-listed adapter.
    refresh: bool = False


class ListModelsOut(Schema):
    models: list[str] = Field(default_factory=list)
    error: str | None = None


@router.post("/{pid}/components/list-models", response=ListModelsOut)
async def list_component_models(request, pid: uuid.UUID, data: ListModelsIn):
    """List an endpoint's models from a URL and a key, before (or without) saving
    a component — the LLM form's live "refresh models".

    The key is either typed in (``secret``) or named by a stored project secret
    (``secret_key``), which is decrypted here and never returned. With an
    ``adapter`` given (ADR 0009) the adapter resolves the models: a standard
    adapter discovers them from the target; a custom adapter declares them in
    code, so a static-model bespoke adapter needs no key. Without an adapter the
    OpenAI ``/v1/models`` listing is used. A blocked host or a listing failure
    comes back as ``error`` with an empty list, so the form can fall back to a
    free-text model field.
    """
    project = await project_repository.get(pid)
    await role_or_404(request, project)

    from aisc_backend.services import allowed_hosts as hosts

    refusal = await hosts.guard_url(project, data.url)
    if refusal is not None:
        return ListModelsOut(models=[], error=refusal.get("detail") or refusal.get("error"))

    api_key = (data.secret or "").strip()
    if not api_key and data.secret_key:
        stored = await project_config_repository.get_secret_by_key(project.pid, data.secret_key)
        if stored is not None and stored.encrypted_value:
            api_key = decrypt_value(stored.encrypted_value)

    if data.adapter:
        cls = component_service.resolve_endpoint_adapter(data.adapter)
        if cls is None:
            return ListModelsOut(models=[], error=f"Unknown adapter {data.adapter!r}")
        adapter = cls(data.adapter_config or None)
        if component_service.needs_worker(cls):
            # A plugin-shipped / browser-backed adapter: list it on the worker.
            result = await model_listing.start_listing(
                project=project,
                adapter_id=data.adapter,
                adapter_version=getattr(cls, "version", ""),
                protocol=getattr(cls, "speaks", ""),
                url=data.url,
                adapter_config=data.adapter_config or {},
                encrypted_secret=(
                    model_listing.encrypt_form_secret(api_key) if api_key else None
                ),
                encrypted_headers=None,
                refresh=data.refresh,
                fallback_models=list(adapter.models),
            )
            status = 202 if result.get("status") == "warming" else 200
            return JsonResponse(result, status=status)
        if not adapter.models and not api_key:
            return ListModelsOut(models=[], error="No API key provided")
        try:
            models = adapter.list_models(
                component_service.Target(data.url, getattr(cls, "speaks", "")),
                Secret(key=api_key or None),
                verify_ssl=MODEL_LISTING_SSL_VERIFY,
            )
            return ListModelsOut(models=models, error=None)
        except ModelListingError as exc:
            return ListModelsOut(models=[], error=str(exc))
        except Exception as exc:  # noqa: BLE001 - mirror the saved-component listing
            return ListModelsOut(models=[], error=str(exc))

    if not api_key:
        return ListModelsOut(models=[], error="No API key provided")

    try:
        models = list_openai_models(data.url, api_key, verify_ssl=MODEL_LISTING_SSL_VERIFY)
        return ListModelsOut(models=models, error=None)
    except ModelListingError as exc:
        return ListModelsOut(models=[], error=str(exc))
    except Exception as exc:  # noqa: BLE001 - mirror the saved-component listing
        return ListModelsOut(models=[], error=str(exc))


@router.get("/{pid}/components/list-models/status", response=dict)
async def list_component_models_status(request, pid: uuid.UUID, job_id: str):
    """Poll a dispatched worker listing (ADR 0009): ``warming``, ``ready`` or ``error``."""
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    return await model_listing.listing_status(job_id)


@router.post("/{pid}/datasets", response=AIComponentOutSchema)
async def create_project_dataset(request, pid: uuid.UUID, data: AIComponentInSchema):
    data.component_type = AIComponentType.DATASET
    return await create_project_component(request, pid, data)


@router.post("/{pid}/models", response=AIComponentOutSchema)
async def create_project_model(request, pid: uuid.UUID, data: AIComponentInSchema):
    data.component_type = AIComponentType.MODEL
    return await create_project_component(request, pid, data)


@router.get("/{pid}/endpoints", response=list[AIComponentOutSchema])
async def list_project_endpoints(request, pid: uuid.UUID):
    """The project-level endpoints (judges, the AI assistant's model): components
    not attached to the assessed system (ADR 0009)."""
    project = await project_repository.get(pid, True)
    await role_or_404(request, project)
    rows = [
        component
        async for component in AIComponent.objects.filter(
            project=project,
            system__isnull=True,
            component_type=AIComponentType.ENDPOINT,
        ).order_by("name")
    ]
    return [await component_service.component_row(component) for component in rows]


@router.get("/{pid}/evaluations", response=list[EvaluationDetailOutSchema])
async def get_project_evaluations(
    request,
    pid: uuid.UUID,
    status: EvaluationStatus | None = None,
    exclude_status: list[EvaluationStatus] = Query([]),
):
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    filter: dict[str, Any] = {"project": project}
    exclude = None
    if status is not None:
        filter["status"] = status
    if exclude_status:
        exclude = {"status__in": exclude_status}
    evaluations = await evaluation_repository.filter_with_related(filter, exclude)
    return evaluations


@router.get("/{pid}/evaluation-inputs-template", response=dict[str, dict[str, EvaluationInputTemplateEntrySchema]])
async def get_project_evaluation_inputs_template(request, pid: uuid.UUID):
    """Return the most recent evaluation's input selections per plugin, so the
    evaluation form can prefill inputs from a previous run."""
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    latest = await evaluation_repository.latest_for_project(project)
    if latest is None:
        return {}

    template: dict[str, dict[str, EvaluationInputTemplateEntrySchema]] = {}
    for evaluation_plugin in list(latest.evaluation_plugins.all()):
        plugin_config = evaluation_plugin.plugin_config
        if plugin_config is None or plugin_config.plugin_id is None:
            continue
        plugin_name = plugin_config.plugin.name
        entries = template.setdefault(plugin_name, {})
        for inp in list(evaluation_plugin.evaluation_inputs.all()):
            entries[inp.name] = EvaluationInputTemplateEntrySchema(
                component_pid=inp.component.pid,
                value=inp.value,
            )
    return template


@router.get("/{pid}/plugins/{plugin_name}/config", response=dict | None)
async def get_project_plugin_config(request, pid: uuid.UUID, plugin_name: str):
    project = await project_repository.get(pid, True)
    await role_or_404(request, project)
    plugin = next(
        (p for p in project.get_enabled_plugins() if p.name == plugin_name), None
    )
    if not plugin:
        raise HttpError(404, f"Project {pid} has no plugin {plugin_name}")
    return plugin.config


@router.post("/{pid}/measurements/aggregate", response=MeasurementAggregationResponse)
async def aggregate_project_measurements(
    request,
    pid: uuid.UUID,
    data: MeasurementAggregationRequest
):
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    queryset = await measurement_repository.filter_queryset(observation__evaluation__project=project)
    results = await measurement_repository.aggregate_measurements(
        queryset, data.group_by, data.filters, data.aggregations
    )
    return {"results": results}


@router.get("/{pid}/measurements/dimension-keys", response=DimensionKeysResponse)
async def get_project_dimension_keys(request, pid: uuid.UUID):
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    queryset = await measurement_repository.filter_queryset(
        observation__evaluation__project=project
    )
    keys = await measurement_repository.get_unique_dimension_keys(queryset)
    return {"keys": keys}


@router.get("/{pid}/measurements/dimension-values/{key}", response=DimensionValuesResponse)
async def get_project_dimension_values(request, pid: uuid.UUID, key: str):
    project = await project_repository.get(pid)
    await role_or_404(request, project)
    queryset = await measurement_repository.filter_queryset(
        observation__evaluation__project=project
    )
    values = await measurement_repository.get_unique_dimension_values(queryset, key)
    return {"key": key, "values": values}
