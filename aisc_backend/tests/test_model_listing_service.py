"""Worker-delegated model listing: cache, warming handle, poll, fallback.

The backend cannot run a browser-backed adapter, so ``model_listing`` dispatches
to the eval worker and returns a ``warming`` handle; the UI polls ``listing_status``.
These tests use the service directly with the worker call mocked — no worker, no Redis.
"""
from __future__ import annotations

from unittest import mock

from django.test import TestCase, override_settings

from aisc_backend.models.project import Project
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.services import model_listing

_LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "model-listing-tests",
    }
}


@override_settings(CACHES=_LOCMEM, MODEL_LISTING_CACHE_TTL=600)
class ModelListingServiceTest(TestCase):
    async def _project(self) -> Project:
        project = await Project.objects.acreate(name="listing-project", description="", status="Ready")
        await ProjectMember.objects.acreate(
            project=project, subject="development", role=MembershipRole.Owner
        )
        return project

    def test_cache_key_changes_with_config_and_url(self):
        a = model_listing.cache_key("p", "dev-targets-chat", "1", "website", "http://x", {"model": "a"})
        b = model_listing.cache_key("p", "dev-targets-chat", "1", "website", "http://x", {"model": "b"})
        c = model_listing.cache_key("p", "dev-targets-chat", "1", "website", "http://y", {"model": "a"})
        assert a != b and a != c

    async def _start(self, project, *, refresh=False, url="http://x"):
        return await model_listing.start_listing(
            project=project,
            adapter_id="dev-targets-chat",
            adapter_version="1",
            protocol="website",
            url=url,
            adapter_config={},
            encrypted_secret=None,
            encrypted_headers=None,
            refresh=refresh,
            fallback_models=["website"],
        )

    async def test_cache_hit_is_a_single_ready_response(self):
        project = await self._project()
        key = model_listing.cache_key(project.pid, "dev-targets-chat", "1", "website", "http://x", {})
        model_listing.set_cached(key, ["cached-model"])

        with mock.patch.object(
            model_listing.celery_service, "start_list_models", new=mock.AsyncMock()
        ) as worker:
            result = await self._start(project)
        assert result == {"status": "ready", "models": ["cached-model"], "error": None, "job_id": None}
        worker.assert_not_called()

    async def test_a_cold_listing_returns_a_warming_handle(self):
        project = await self._project()
        with mock.patch.object(
            model_listing.celery_service, "start_list_models",
            new=mock.AsyncMock(return_value="job-123"),
        ) as worker:
            result = await self._start(project)
        assert result["status"] == "warming"
        assert result["job_id"] == "job-123"
        assert result["models"] == []
        worker.assert_awaited_once()

    async def test_poll_transitions_to_ready_and_caches(self):
        project = await self._project()
        with mock.patch.object(
            model_listing.celery_service, "start_list_models",
            new=mock.AsyncMock(return_value="job-abc"),
        ):
            await self._start(project)
        with (
            mock.patch.object(
                model_listing.celery_service, "get_list_models_state",
                new=mock.AsyncMock(return_value="PENDING"),
            ),
            mock.patch.object(
                model_listing.celery_service, "get_list_models_result",
                new=mock.AsyncMock(return_value=None),
            ),
        ):
            assert (await model_listing.listing_status("job-abc"))["status"] == "warming"
        with (
            mock.patch.object(
                model_listing.celery_service, "get_list_models_state",
                new=mock.AsyncMock(return_value="SUCCESS"),
            ),
            mock.patch.object(
                model_listing.celery_service, "get_list_models_result",
                new=mock.AsyncMock(return_value={"models": ["dom-a", "dom-b"], "error": None}),
            ),
        ):
            result = await model_listing.listing_status("job-abc")
        assert result["status"] == "ready"
        assert result["models"] == ["dom-a", "dom-b"]
        # The ready result is cached for the next (non-refresh) call.
        key = model_listing.cache_key(project.pid, "dev-targets-chat", "1", "website", "http://x", {})
        assert model_listing.get_cached(key) == ["dom-a", "dom-b"]

    async def test_poll_error_returns_the_declared_fallback(self):
        project = await self._project()
        with mock.patch.object(
            model_listing.celery_service, "start_list_models",
            new=mock.AsyncMock(return_value="job-err"),
        ):
            await self._start(project, url="http://err")
        with (
            mock.patch.object(
                model_listing.celery_service, "get_list_models_state",
                new=mock.AsyncMock(return_value="SUCCESS"),
            ),
            mock.patch.object(
                model_listing.celery_service, "get_list_models_result",
                new=mock.AsyncMock(return_value={"models": [], "error": "no browser"}),
            ),
        ):
            result = await model_listing.listing_status("job-err")
        assert result["status"] == "error"
        assert result["models"] == ["website"]
        assert result["error"] == "no browser"

    async def test_build_spec_carries_the_allowlist_and_install_target(self):
        project = await self._project()
        target = {
            "package": "aisc-plugin-example",
            "version": "0.3.1",
            "source": "local",
            "module": "aisc_plugin_example",
            "class_name": "DevTargetsChatAdapter",
        }
        with mock.patch.object(
            model_listing.component_service, "adapter_install_target", return_value=target
        ):
            spec = await model_listing.build_spec(
                project=project,
                adapter_id="dev-targets-chat",
                adapter_version="1",
                protocol="website",
                url="http://host.docker.internal:8090",
                adapter_config={"timeout_ms": 15000},
                encrypted_secret="cipher",
                encrypted_headers={"X-Api-Key": "cipher2"},
            )
        assert spec["secret_encrypted_value"] == "cipher"
        assert spec["secret_headers"] == {"X-Api-Key": "cipher2"}
        assert spec["install_target"] == target
        assert spec["module"] == "aisc_plugin_example"
        assert spec["class"] == "DevTargetsChatAdapter"
        assert set(spec) >= {"allowed", "floor", "stack", "timeout_s"}
