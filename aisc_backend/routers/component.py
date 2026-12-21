import uuid
from pathlib import Path

from asgiref.sync import sync_to_async
from django.http import JsonResponse, StreamingHttpResponse
from ninja import Router, File, Schema
from ninja.errors import HttpError
from ninja.files import UploadedFile

from aisc_backend.audit.log import log_action
from aisc_backend.auth.access import role_or_404
from aisc_backend.models import AIComponent, AIComponentType
from aisc_backend.models.common import StorageContainer
from aisc_backend.repositories import file_repository
from aisc_backend.repositories.ai_component_repository import AIComponentRepository
from aisc_backend.repositories.project_config_repository import ProjectConfigRepository
from aisc_backend.schemas.ai_system import AIComponentInSchema, AIComponentOutSchema, CloneLlmIn
from aisc_backend.services import component_secrets as secrets
from aisc_backend.services import components as component_service
from aisc_backend.services import model_listing
from aisc_backend.utils.encryption import decrypt_value
from aisc_plugin_interface import ModelListingError
from aisc_plugin_interface.adapters import Secret
from config.settings import MODEL_LISTING_SSL_VERIFY

router = Router(tags=["component"])


def _models_response(result: dict) -> JsonResponse:
    """202 while the worker warms a cold adapter, 200 once the listing is ready.

    A ``warming`` handle lets the UI poll instead of blocking (or silently
    falling back) while a first-time adapter build fetches deps + Chromium.
    """
    status = 202 if result.get("status") == "warming" else 200
    return JsonResponse(result, status=status)

ai_component_repository = AIComponentRepository()
project_config_repository = ProjectConfigRepository()


class UploadComponentFileResponse(Schema):
    file_name: str
    file_size: int


class ComponentTryIn(Schema):
    input: str | None = None
    history: list[dict] | None = None
    params: dict | None = None


class ComponentTryOut(Schema):
    ok: bool
    answer: object | None = None
    refused: bool = False
    refusal_reason: str | None = None
    error: str | None = None
    detail: str = ""
    capabilities: dict[str, bool] = {}
    latency_ms: int = 0


def storage_container_for(component: AIComponent) -> str:
    if component.component_type == AIComponentType.DATASET:
        return StorageContainer.Datasets
    return StorageContainer.Models


async def _authorized_component(
    request, component_pid: uuid.UUID, needed: str = "viewer"
) -> AIComponent:
    """A component, gated on the project that owns it: a caller who is not a
    member of that project is told nothing (404). Deny-by-default, as everywhere."""
    component = await ai_component_repository.get_with_project(component_pid)
    if not component:
        raise HttpError(404, f"Component {component_pid} not found")
    await role_or_404(request, component.project, needed=needed)
    return component


@router.get("/{component_pid}", response=AIComponentOutSchema)
async def get_component(request, component_pid: uuid.UUID):
    component = await _authorized_component(request, component_pid)
    return await component_service.component_row(component)


@router.patch("/{component_pid}", response=AIComponentOutSchema)
async def update_component(request, component_pid: uuid.UUID, data: AIComponentInSchema):
    component = await _authorized_component(request, component_pid)

    project_pid = str(component.project.pid)

    if data.name is not None:
        component.name = data.name
    if data.description is not None:
        component.description = data.description
    if data.json_value is not None:
        component.json_value = data.json_value
    if data.format is not None:
        component.format = data.format
    if data.source is not None:
        component.source = data.source
    if data.source_config is not None:
        component.source_config = data.source_config
    if data.source_dataset_pid:
        source = await ai_component_repository.get(data.source_dataset_pid)
        if source is None or source.component_type != AIComponentType.DATASET:
            raise HttpError(400, "source_dataset must be a dataset component")
        component.source_dataset = source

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
    if data.adapter_config is not None:
        try:
            component.adapter_config = component_service.validate_config(
                component.adapter, data.adapter_config
            )
        except Exception as exc:
            raise HttpError(400, f"adapter config is invalid: {exc}") from exc

    component = await ai_component_repository.save(component)
    if data.secret is not None:
        key_name = component.secret_key or secrets.component_key_name(component.pid)
        if data.secret == "":
            await secrets.clear_secret(component.project_id, key_name)
        else:
            await secrets.set_secret(component.project_id, key_name, data.secret)
            if component.secret_key != key_name:
                component.secret_key = key_name
                await component.asave(update_fields=["secret_key"])
    for header, value in (data.secret_headers or {}).items():
        if value == "":
            await secrets.remove_secret_header(component, header)
        else:
            await secrets.set_secret_header(component, header, value)

    await sync_to_async(log_action)(
        request, action="update", resource_type="component",
        resource_id=str(component_pid),
        metadata={"projectPid": project_pid, "name": component.name})
    return await component_service.component_row(component)


@router.post("/{component_pid}/clone-llm", response=AIComponentOutSchema)
async def clone_llm_component(request, component_pid: uuid.UUID, data: CloneLlmIn):
    """Copy an assessed/project-level LLM connection into a project-level LLM.

    The assessed AI system and the configurator/test-tool pool stay separate:
    the new row is system-NULL and copies the connection (including secrets
    server-side, never exposed/returned) so the assessed link stays intact.
    """
    scope = (data.scope or "").strip()
    if scope not in ("configurator", "test_tool"):
        raise HttpError(400, "scope must be 'configurator' or 'test_tool'")
    source = await _authorized_component(request, component_pid, needed="editor")
    if (
        source.component_type != AIComponentType.ENDPOINT
        or source.adapter != "openai"
        or source.protocol != "openai-chat"
    ):
        raise HttpError(
            400,
            "only OpenAI-compatible LLM endpoints (adapter 'openai', protocol 'openai-chat') can be cloned",
        )
    source_config = dict(source.source_config or {})
    url = (source.url or str(source_config.get("url") or "")).strip()
    if not url:
        raise HttpError(400, "An LLM endpoint needs a URL")
    name = (data.name or "").strip() or source.name
    cloned = AIComponent(
        name=name,
        description=source.description,
        component_type=AIComponentType.ENDPOINT,
        source=source.source or "url",
        source_config=source_config,
        json_value=dict(source.json_value or {}),
        url=url,
        protocol=source.protocol,
        adapter=source.adapter,
        adapter_version=source.adapter_version or "",
        adapter_config=dict(source.adapter_config or {}),
        preset=source.preset or "llm",
        project=source.project,
        system=None,
    )
    saved = await ai_component_repository.save(cloned)

    # Copy the key/secret headers server-side under the new component's own key
    # names; the values are never logged, returned or exposed.
    source_key_name = source.secret_key or secrets.component_key_name(source.pid)
    source_secret = await secrets.get_secret(source.project_id, source_key_name)
    if source_secret is not None:
        new_key_name = secrets.component_key_name(saved.pid)
        await secrets.set_secret(saved.project_id, new_key_name, source_secret)
        saved.secret_key = new_key_name
        await saved.asave(update_fields=["secret_key"])
    for header in await secrets.secret_header_names(source):
        value = await secrets.get_secret(
            source.project_id, secrets.component_header_name(source.pid, header)
        )
        if value is not None:
            await secrets.set_secret_header(saved, header, value)

    await sync_to_async(log_action)(
        request, action="create", resource_type="component",
        resource_id=str(saved.pid),
        metadata={
            "projectPid": str(source.project.pid),
            "name": saved.name,
            "component_type": saved.component_type,
            "scope": scope,
            "clonedFrom": str(source.pid),
        },
    )
    return await component_service.component_row(saved)


@router.delete("/{component_pid}", response={204: None})
async def delete_component(request, component_pid: uuid.UUID):
    component = await _authorized_component(request, component_pid)
    project_pid = str(component.project.pid)
    # every secret it stored goes with it
    for header in await secrets.secret_header_names(component):
        await secrets.remove_secret_header(component, header)
    if component.secret_key:
        await secrets.clear_secret(component.project_id, component.secret_key)
    await ai_component_repository.delete(component)
    await sync_to_async(log_action)(
        request, action="delete", resource_type="component",
        resource_id=str(component_pid),
        metadata={"projectPid": project_pid, "name": component.name,
                  "component_type": component.component_type})
    return 204, None


@router.put("/{component_pid}/data", response=UploadComponentFileResponse)
async def upload_component_file(request, component_pid: uuid.UUID, file: File[UploadedFile]):
    if not file or not file.name:
        raise HttpError(500, "Invalid file")

    component = await _authorized_component(request, component_pid)
    if not component.is_file_backed:
        raise HttpError(400, "Only dataset/model/file components accept an uploaded file")

    project_pid = str(component.project.pid)

    suffix = Path(file.name).suffix.lower()
    file.name = f"{str(uuid.uuid4())}{suffix}"

    container = storage_container_for(component)
    result = file_repository.upload_file(file, container)

    if not result:
        raise HttpError(500, "Failed to upload file")

    component.data = file.name
    component.file_size = file.size
    component.storage_container = container
    component.format = suffix.removeprefix(".")
    await ai_component_repository.save(component)

    await sync_to_async(log_action)(
        request, action="upload", resource_type="component",
        resource_id=str(component_pid),
        metadata={"projectPid": project_pid, "filename": file.name, "filesize": file.size,
                  "component_type": component.component_type})
    return UploadComponentFileResponse(file_name=file.name, file_size=file.size)


@router.get("/{component_pid}/models", response=dict)
async def get_component_models(request, component_pid: uuid.UUID, refresh: bool = False):
    """List the models the component's endpoint adapter exposes.

    A **builtin** adapter is listed in-process (ADR 0009): a standard one
    discovers them from the target; a custom one declares them in code (its static
    ``models``), so a bespoke endpoint lists without a call out and without a key.
    A **plugin-shipped / browser-backed** adapter is listed on the eval worker
    (which has its deps and Chromium) via ``model_listing``, with a short TTL
    cache; ``?refresh=true`` bypasses the cache. On failure the adapter's declared
    models are returned with a non-fatal error, so the UI can fall back to a
    free-text model input. When a key is needed it is decrypted server-side (never
    sent to the client) for a builtin, or passed encrypted to the worker.
    """
    component = await _authorized_component(request, component_pid)
    if not component.is_endpoint:
        raise HttpError(400, "Model listing is only available for endpoint components")
    if not component.url:
        raise HttpError(400, "The component has no endpoint URL configured")

    cls = component_service.resolve_endpoint_adapter(component.adapter, component.protocol)
    if cls is None:
        raise HttpError(400, "No adapter is available for this component")
    adapter = cls(component.adapter_config or None)

    if component_service.needs_worker(cls):
        # A plugin-shipped adapter: the backend cannot run it, the worker can.
        result = await model_listing.start_listing(
            project=component.project,
            adapter_id=component.adapter or getattr(cls, "id", ""),
            adapter_version=component.adapter_version or getattr(cls, "version", ""),
            protocol=component.protocol or "",
            url=component.url,
            adapter_config=component.adapter_config or {},
            encrypted_secret=await model_listing.encrypted_secret_for(component),
            encrypted_headers=await model_listing.encrypted_headers_for(component),
            refresh=refresh,
            fallback_models=list(adapter.models),
        )
        return _models_response(result)

    secret = Secret()
    if component.secret_key:
        stored = await project_config_repository.get_secret_by_key(
            component.project.pid, component.secret_key
        )
        if stored is not None and stored.encrypted_value:
            secret = Secret(key=decrypt_value(stored.encrypted_value))
    # A static-model adapter needs no key; one that discovers models does.
    if not adapter.models and not secret.key:
        raise HttpError(400, "The component has no API key secret configured")

    try:
        models = adapter.list_models(
            component_service.target_of(component),
            secret,
            verify_ssl=MODEL_LISTING_SSL_VERIFY,
        )
        return {"models": models, "error": None}
    except ModelListingError as exc:
        return {"models": [], "error": str(exc)}
    except Exception as exc:  # pragma: no cover - defensive
        return {"models": [], "error": str(exc)}


@router.get("/{component_pid}/models/status", response=dict)
async def get_component_models_status(request, component_pid: uuid.UUID, job_id: str):
    """Poll a dispatched worker listing (ADR 0009): ``warming``, ``ready`` or ``error``."""
    await _authorized_component(request, component_pid)
    return await model_listing.listing_status(job_id)


@router.post("/{component_pid}/test", response=ComponentTryOut)
async def test_component(
    request, component_pid: uuid.UUID, data: ComponentTryIn | None = None
):
    """One call through the component's adapter, as a test would make it. The
    allowlist is read immediately before the call out, so a change to it applies
    to the next call with no restart."""
    component = await _authorized_component(request, component_pid)
    if not component.is_endpoint:
        raise HttpError(400, "only an endpoint component can be tested")

    from aisc_backend.services import allowed_hosts as hosts

    refusal = await hosts.guard_url(component.project, component.url)
    if refusal is not None:
        return refusal

    return await component_service.try_component(
        component,
        input=(data.input if data else "ping"),
        history=(data.history if data else None),
        params=(data.params if data else None),
    )


@router.get("/{component_pid}/data")
async def get_component_file(request, component_pid: uuid.UUID):
    component = await _authorized_component(request, component_pid)
    try:
        container = component.storage_container or storage_container_for(component)

        bucket_exists = file_repository.bucket_exists(container)
        if not bucket_exists:
            raise HttpError(500, f"Bucket {container} not found")

        response = file_repository.get_object(bucket_name=container,
                                              object_name=component.data)
        file_stream = response["Body"]

        content_type = response.get("ContentType", "application/octet-stream")

        return StreamingHttpResponse(
            file_stream,
            headers={"Content-Disposition": f"attachment; filename={component.data}"},
            content_type=content_type,
        )
    except Exception as e:
        raise HttpError(500, f"Error fetching component file: {str(e)}")
