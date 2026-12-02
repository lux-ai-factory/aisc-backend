"""Worker-delegated model listing: cache, refresh, fallback, delegation.

The backend cannot run a browser-backed adapter, so ``model_listing`` dispatches
to the eval worker and caches the result. These tests use the service directly
with the worker call mocked — no worker, no Redis.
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

    async def test_worker_listing_is_cached_and_reused(self):
        project = await self._project()
        key = model_listing.cache_key(project.pid, "dev-targets-chat", "1", "website", "http://x", {})
        model_listing.set_cached(key, ["cached-model"])

        with mock.patch.object(
            model_listing.celery_service, "list_models", new=mock.AsyncMock()
        ) as worker:
            models, error = await model_listing.list_for_endpoint(
                project=project,
                adapter_id="dev-targets-chat",
                adapter_version="1",
                protocol="website",
                url="http://x",
                adapter_config={},
                encrypted_secret=None,
                encrypted_headers=None,
                refresh=False,
                fallback_models=["website"],
            )
        assert models == ["cached-model"] and error is None
        worker.assert_not_called()

    async def test_refresh_bypasses_the_cache(self):
        project = await self._project()
        key = model_listing.cache_key(project.pid, "dev-targets-chat", "1", "website", "http://x", {})
        model_listing.set_cached(key, ["stale"])

        with mock.patch.object(
            model_listing.celery_service, "list_models",
            new=mock.AsyncMock(return_value={"models": ["fresh"], "error": None}),
        ) as worker:
            models, error = await model_listing.list_for_endpoint(
                project=project,
                adapter_id="dev-targets-chat",
                adapter_version="1",
                protocol="website",
                url="http://x",
                adapter_config={},
                encrypted_secret=None,
                encrypted_headers=None,
                refresh=True,
                fallback_models=["website"],
            )
        assert models == ["fresh"] and error is None
        worker.assert_awaited_once()
        # The fresh list replaces the cached one for the next (non-refresh) call.
        assert model_listing.get_cached(key) == ["fresh"]

    async def test_worker_error_falls_back_to_declared_models(self):
        project = await self._project()
        with mock.patch.object(
            model_listing.celery_service, "list_models",
            new=mock.AsyncMock(return_value={"models": [], "error": "no browser"}),
        ):
            models, error = await model_listing.list_for_endpoint(
                project=project,
                adapter_id="dev-targets-chat",
                adapter_version="1",
                protocol="website",
                url="http://y",
                adapter_config={},
                encrypted_secret=None,
                encrypted_headers=None,
                refresh=False,
                fallback_models=["website"],
            )
        assert models == ["website"]
        assert error == "no browser"

    async def test_worker_timeout_falls_back_and_is_non_fatal(self):
        project = await self._project()
        with mock.patch.object(
            model_listing.celery_service, "list_models",
            new=mock.AsyncMock(side_effect=TimeoutError("too slow")),
        ):
            models, error = await model_listing.list_for_endpoint(
                project=project,
                adapter_id="dev-targets-chat",
                adapter_version="1",
                protocol="website",
                url="http://z",
                adapter_config={},
                encrypted_secret=None,
                encrypted_headers=None,
                refresh=True,
                fallback_models=["website"],
            )
        assert models == ["website"]
        assert "unavailable" in error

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
