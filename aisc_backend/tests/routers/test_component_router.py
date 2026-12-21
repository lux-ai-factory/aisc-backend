from unittest import mock
from unittest.mock import patch

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models import AIComponent, AIComponentType, ProjectConfig, ProjectConfigCategory
from aisc_backend.models.ai_system import AISystem
from aisc_backend.models.project import Project, ProjectStatus
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.routers.component import router
from aisc_backend.services import component_secrets as secrets
from aisc_plugin_interface.adapters import EndpointAdapter
from aisc_plugin_interface.adapters.base import EmptyConfig


client = TestAsyncClient(router)


class StaticEndpointAdapter(EndpointAdapter):
    """A bespoke adapter that declares its models in code (ADR 0009)."""

    id = "static-test"
    label = "Static test"
    speaks = "static"
    serves = ("openai-chat",)
    Config = EmptyConfig
    models = ("alpha", "beta")


class WorkerEndpointAdapter(EndpointAdapter):
    """A bespoke adapter whose ``list_models`` does work (needs the worker)."""

    id = "worker-test"
    label = "Worker test"
    speaks = "worker"
    serves = ("openai-chat",)
    Config = EmptyConfig
    models = ("declared",)

    def list_models(self, target, secret, *, verify_ssl=True):
        return ["from-worker"]


class ComponentRouterTestCase(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="proj", status=ProjectStatus.Ready)
        ProjectMember.objects.create(
            project=self.project, subject="development", role=MembershipRole.Owner
        )
        self.system = AISystem.objects.create(project=self.project, name="sys", description="")

    async def _component(self, component_type, **kw):
        defaults = dict(name=component_type, description="", data="")
        defaults.update(kw)
        return await AIComponent.objects.acreate(
            component_type=component_type, system=self.system, **defaults
        )

    async def test_get_component_roundtrip(self):
        comp = await self._component(AIComponentType.DATASET)
        res = await client.get(f"/{comp.pid}")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["pid"], str(comp.pid))
        self.assertEqual(body["component_type"], "dataset")

    async def test_get_missing_component_404(self):
        res = await client.get("/00000000-0000-0000-0000-000000000000")
        self.assertEqual(res.status_code, 404)

    async def test_update_component_typed_json_value(self):
        comp = await self._component(AIComponentType.DATASHAPE)
        res = await client.patch(
            f"/{comp.pid}",
            json={"name": "renamed", "json_value": {"reference": "urn:thing"}},
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["name"], "renamed")
        self.assertEqual(body["json_value"], {"reference": "urn:thing"})

    async def test_update_source_dataset_must_be_dataset(self):
        ds = await self._component(AIComponentType.DATASET)
        model = await self._component(AIComponentType.MODEL)
        shape = await self._component(AIComponentType.DATASHAPE)

        res = await client.patch(f"/{shape.pid}", json={"source_dataset_pid": str(model.pid)})
        self.assertEqual(res.status_code, 400)

        res = await client.patch(f"/{shape.pid}", json={"source_dataset_pid": str(ds.pid)})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["source_dataset_pid"], str(ds.pid))

    async def test_models_requires_an_openai_endpoint(self):
        comp = await self._component(AIComponentType.MODEL)
        res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 400)

    async def test_models_without_endpoint_configured(self):
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="openai-chat", adapter="openai",
        )
        res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 400)

    async def test_models_without_secret_configured(self):
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="openai-chat", adapter="openai",
            url="http://example.com",
        )
        res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 400)

    async def test_models_lists_models(self):
        await ProjectConfig.objects.acreate(
            project=self.project, name="Key", key="k",
            category=ProjectConfigCategory.SECRETS, encrypted_value="cipher",
        )
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="openai-chat", adapter="openai",
            url="http://example.com", secret_key="k",
        )
        with (
            patch(
                "aisc_plugin_interface.model_listing.list_openai_models",
                return_value=["gpt-4o"],
            ),
            patch("aisc_backend.routers.component.decrypt_value", return_value="sk-test"),
        ):
            res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["models"], ["gpt-4o"])

    async def test_models_from_a_static_adapter_needs_no_secret(self):
        # A custom adapter declares its models in code: the endpoint lists them
        # without a key and without calling out (ADR 0009).
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="static", adapter="static-test",
            url="http://example.com",
        )
        with patch(
            "aisc_backend.services.components.installed_adapters",
            return_value=[StaticEndpointAdapter],
        ):
            res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["models"], ["alpha", "beta"])
        self.assertIsNone(res.json()["error"])

    async def test_models_delegates_a_worker_adapter(self):
        # A bespoke adapter whose list_models does work is listed on the worker.
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="worker", adapter="worker-test",
            url="http://host.docker.internal:8090",
        )
        with (
            patch(
                "aisc_backend.services.components.installed_adapters",
                return_value=[WorkerEndpointAdapter],
            ),
            patch(
                "aisc_backend.services.model_listing.start_listing",
                new=mock.AsyncMock(return_value={"status": "ready", "models": ["dom-a"], "error": None, "job_id": None}),
            ) as worker,
        ):
            res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["models"], ["dom-a"])
        worker.assert_awaited_once()

    async def test_models_cold_returns_a_warming_handle(self):
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="worker", adapter="worker-test",
            url="http://host.docker.internal:8090",
        )
        with (
            patch(
                "aisc_backend.services.components.installed_adapters",
                return_value=[WorkerEndpointAdapter],
            ),
            patch(
                "aisc_backend.services.model_listing.start_listing",
                new=mock.AsyncMock(return_value={"status": "warming", "models": [], "error": None, "job_id": "j1"}),
            ),
        ):
            res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 202, res.content)
        self.assertEqual(res.json()["status"], "warming")

    async def test_models_status_route(self):
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="worker", adapter="worker-test",
            url="http://host.docker.internal:8090",
        )
        with patch(
            "aisc_backend.services.model_listing.listing_status",
            new=mock.AsyncMock(return_value={"status": "ready", "models": ["x"], "error": None, "job_id": "j"}),
        ):
            res = await client.get(f"/{comp.pid}/models/status?job_id=j")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["models"], ["x"])

    async def test_models_refresh_query_bypasses_the_cache(self):
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="worker", adapter="worker-test",
            url="http://host.docker.internal:8090",
        )
        with (
            patch(
                "aisc_backend.services.components.installed_adapters",
                return_value=[WorkerEndpointAdapter],
            ),
            patch(
                "aisc_backend.services.model_listing.start_listing",
                new=mock.AsyncMock(return_value={"status": "ready", "models": ["fresh"], "error": None, "job_id": None}),
            ) as worker,
        ):
            await client.get(f"/{comp.pid}/models?refresh=true")
        self.assertTrue(worker.await_args.kwargs["refresh"])

    async def test_models_falls_back_to_the_protocol_default_adapter(self):
        # No explicit adapter: the protocol's adapter is resolved (openai-chat ->
        # openai), so an old component still lists models.
        await ProjectConfig.objects.acreate(
            project=self.project, name="Key", key="k",
            category=ProjectConfigCategory.SECRETS, encrypted_value="cipher",
        )
        comp = await self._component(
            AIComponentType.ENDPOINT, protocol="openai-chat", adapter="",
            url="http://example.com", secret_key="k",
        )
        with (
            patch(
                "aisc_plugin_interface.model_listing.list_openai_models",
                return_value=["gpt-4o"],
            ),
            patch("aisc_backend.routers.component.decrypt_value", return_value="sk-test"),
        ):
            res = await client.get(f"/{comp.pid}/models")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["models"], ["gpt-4o"])

    async def test_clone_assessed_llm_copies_fields_and_secrets(self):
        source = await self._component(
            AIComponentType.ENDPOINT,
            name="Gemma model",
            url="https://litellm.example/v1",
            protocol="openai-chat",
            adapter="openai",
            adapter_version="2024-01-01",
            adapter_config={"model": "gemma-4", "headers": {"X-Mode": "fast"}},
            preset="llm",
            source="url",
            source_config={"url": "https://litellm.example/v1"},
            json_value={"note": "keep"},
        )
        await secrets.set_secret(
            self.project.pk, secrets.component_key_name(source.pid), "sk-source-secret"
        )
        await secrets.set_secret_header(source, "X-Tenant", "tenant-secret")

        with mock.patch(
            "aisc_backend.routers.component.log_action", new=mock.Mock()
        ) as audit:
            res = await client.post(
                f"/{source.pid}/clone-llm", json={"scope": "configurator"}
            )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["name"], "Gemma model")
        self.assertEqual(body["component_type"], "endpoint")
        self.assertEqual(body["url"], "https://litellm.example/v1")
        self.assertEqual(body["protocol"], "openai-chat")
        self.assertEqual(body["adapter"], "openai")
        self.assertEqual(body["adapter_version"], "2024-01-01")
        self.assertEqual(body["adapter_config"], {"model": "gemma-4", "headers": {"X-Mode": "fast"}})
        self.assertEqual(body["preset"], "llm")
        self.assertEqual(body["source"], "url")
        self.assertEqual(body["source_config"], {"url": "https://litellm.example/v1"})
        self.assertTrue(body["has_secret"])
        self.assertEqual(body["secret_headers"], ["X-Tenant"])
        # Secret values never appear in the response/log metadata.
        self.assertNotIn("sk-source-secret", res.content.decode())
        self.assertNotIn("tenant-secret", res.content.decode())
        metadata = audit.call_args.kwargs["metadata"]
        self.assertEqual(metadata["scope"], "configurator")
        self.assertEqual(metadata["clonedFrom"], str(source.pid))
        self.assertEqual(metadata["component_type"], "endpoint")
        self.assertNotIn("sk-source-secret", str(metadata))

        cloned = await AIComponent.objects.select_related("system").aget(pid=body["pid"])
        self.assertIsNone(cloned.system_id)
        self.assertEqual(cloned.project_id, self.project.pk)
        self.assertEqual(cloned.json_value, {"note": "keep"})
        self.assertNotEqual(cloned.secret_key, source.secret_key)
        self.assertEqual(cloned.secret_key, secrets.component_key_name(cloned.pid))
        self.assertEqual(
            await secrets.get_secret(self.project.pk, cloned.secret_key), "sk-source-secret"
        )
        self.assertEqual(
            await secrets.get_secret(
                self.project.pk, secrets.component_header_name(cloned.pid, "X-Tenant")
            ),
            "tenant-secret",
        )
        # Source assessed component is untouched.
        source_after = await AIComponent.objects.aget(pid=source.pid)
        self.assertEqual(source_after.system_id, self.system.pk)
        self.assertEqual(
            await secrets.get_secret(
                self.project.pk, secrets.component_key_name(source.pid)
            ),
            "sk-source-secret",
        )

    async def test_clone_project_level_llm_into_test_tool_with_custom_name(self):
        source = await AIComponent.objects.acreate(
            project=self.project, system=None,
            name="Judge source", description="", data="",
            component_type=AIComponentType.ENDPOINT,
            url="https://judge.example/v1", protocol="openai-chat", adapter="openai",
            preset="llm", adapter_config={"model": "judge"},
            source="url", source_config={"url": "https://judge.example/v1"},
        )
        res = await client.post(
            f"/{source.pid}/clone-llm",
            json={"scope": "test_tool", "name": "Judge copy"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["name"], "Judge copy")
        cloned = await AIComponent.objects.aget(pid=body["pid"])
        self.assertIsNone(cloned.system_id)
        self.assertEqual(cloned.project_id, self.project.pk)
        self.assertEqual(cloned.preset, "llm")

    async def test_clone_rejects_non_llm_bad_scope_and_viewer(self):
        dataset = await self._component(AIComponentType.DATASET)
        model = await self._component(AIComponentType.MODEL)
        rest = await self._component(
            AIComponentType.ENDPOINT, url="https://rest.example",
            protocol="rest", adapter="rest",
        )
        wrong_protocol = await self._component(
            AIComponentType.ENDPOINT, url="https://agent.example",
            protocol="agent", adapter="openai",
        )
        no_url = await self._component(
            AIComponentType.ENDPOINT, url="", protocol="openai-chat", adapter="openai",
        )
        for comp in (dataset, model, rest, wrong_protocol, no_url):
            res = await client.post(
                f"/{comp.pid}/clone-llm", json={"scope": "configurator"}
            )
            self.assertEqual(res.status_code, 400, f"{comp.component_type}: {res.text}")

        valid = await self._component(
            AIComponentType.ENDPOINT, url="https://ok.example",
            protocol="openai-chat", adapter="openai",
        )
        res = await client.post(f"/{valid.pid}/clone-llm", json={"scope": "assessed"})
        self.assertEqual(res.status_code, 400)

        # A viewer may read but not clone (needs editor).
        viewer_project = await Project.objects.acreate(
            name="viewer-proj", status=ProjectStatus.Ready
        )
        await ProjectMember.objects.acreate(
            project=viewer_project, subject="development", role=MembershipRole.Viewer
        )
        viewer_system = await AISystem.objects.acreate(project=viewer_project)
        viewer_llm = await AIComponent.objects.acreate(
            project=viewer_project, system=viewer_system,
            name="Viewer LLM", description="", data="",
            component_type=AIComponentType.ENDPOINT,
            url="https://viewer.example/v1", protocol="openai-chat", adapter="openai",
        )
        res = await client.post(
            f"/{viewer_llm.pid}/clone-llm", json={"scope": "configurator"}
        )
        self.assertEqual(res.status_code, 403, res.text)

    async def test_delete_component(self):
        comp = await self._component(AIComponentType.MODEL)
        with mock.patch(
            "aisc_backend.routers.component.log_action",
            new=mock.Mock(),
        ) as audit:
            res = await client.delete(f"/{comp.pid}")
        self.assertEqual(res.status_code, 204)
        audit.assert_called_once()
        kwargs = audit.call_args.kwargs
        self.assertEqual(kwargs["action"], "delete")
        self.assertEqual(kwargs["resource_type"], "component")
        self.assertEqual(kwargs["resource_id"], str(comp.pid))
        self.assertEqual(kwargs["metadata"]["projectPid"], str(self.project.pid))

    async def test_delete_missing_component_404(self):
        res = await client.delete("/00000000-0000-0000-0000-000000000000")
        self.assertEqual(res.status_code, 404)


class ComponentIsolationTestCase(TestCase):
    """Deny-by-default: another project's component is never found (ADR 0009)."""

    def setUp(self):
        self.mine = Project.objects.create(name="mine", status=ProjectStatus.Ready)
        ProjectMember.objects.create(
            project=self.mine, subject="development", role=MembershipRole.Owner
        )
        self.theirs = Project.objects.create(name="theirs", status=ProjectStatus.Ready)
        self.their_component = AIComponent.objects.create(
            name="secret", description="", data="",
            component_type=AIComponentType.ENDPOINT, project=self.theirs,
            url="https://models.example/v1", protocol="openai-chat", adapter="openai",
        )

    async def test_a_stranger_gets_404_on_every_route(self):
        pid = self.their_component.pid
        for path in (f"/{pid}", f"/{pid}/models", f"/{pid}/data"):
            res = await client.get(path)
            self.assertEqual(res.status_code, 404, f"GET {path}: {res.text}")

        res = await client.patch(f"/{pid}", json={"name": "hijacked"})
        self.assertEqual(res.status_code, 404)
        res = await client.post(f"/{pid}/clone-llm", json={"scope": "configurator"})
        self.assertEqual(res.status_code, 404)
        res = await client.delete(f"/{pid}")
        self.assertEqual(res.status_code, 404)
        # and it is untouched
        unchanged = await AIComponent.objects.aget(pid=pid)
        self.assertEqual(unchanged.name, "secret")
