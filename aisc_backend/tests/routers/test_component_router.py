from unittest import mock
from unittest.mock import patch

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models import AIComponent, AIComponentType, ProjectConfig, ProjectConfigCategory
from aisc_backend.models.ai_system import AIComponentRole, AISystem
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
        component = await AIComponent.objects.acreate(
            component_type=component_type, project=self.project, **defaults
        )
        await AIComponentRole.objects.acreate(
            component=component, role="assessed", name="assessed", description="",
        )
        return component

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

    async def test_update_component_roles_are_multi_valued_and_validated(self):
        dataset = await self._component(AIComponentType.DATASET)
        res = await client.patch(
            f"/{dataset.pid}", json={"roles": ["reviewer", "assessed", "reviewer"]},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["roles"], ["assessed", "reviewer"])

        llm = await self._component(
            AIComponentType.ENDPOINT, url="https://llm.example/v1",
            protocol="openai-chat", adapter="openai",
        )
        res = await client.patch(
            f"/{llm.pid}", json={"roles": ["tool", "generator"]},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["roles"], ["generator", "tool"])

        # A helper role is accepted on an OpenAI-compatible LLM endpoint and is
        # stored exactly as submitted (not expanded with generic `tool`).
        res = await client.patch(f"/{llm.pid}", json={"roles": ["judge"]})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["roles"], ["judge"])

        # The whole tool family only fits an OpenAI-compatible LLM endpoint.
        for role in ("tool", "judge", "attacker", "grader", "embedder", "generator"):
            res = await client.patch(f"/{dataset.pid}", json={"roles": [role]})
            self.assertEqual(res.status_code, 400, role)
            self.assertIn(role, res.text)
        no_url = await self._component(
            AIComponentType.ENDPOINT, url="", protocol="openai-chat", adapter="openai",
        )
        res = await client.patch(f"/{no_url.pid}", json={"roles": ["judge"]})
        self.assertEqual(res.status_code, 400)
        self.assertIn("judge", res.text)
        # invalid slugs are refused and leave existing roles untouched
        before = (await client.get(f"/{dataset.pid}")).json()["roles"]
        res = await client.patch(f"/{dataset.pid}", json={"roles": ["not a slug"]})
        self.assertEqual(res.status_code, 400)
        self.assertEqual((await client.get(f"/{dataset.pid}")).json()["roles"], before)

    async def test_get_component_does_not_expose_removed_clone_route(self):
        comp = await self._component(AIComponentType.MODEL)
        with self.assertRaises(Exception):
            await client.post(f"/{comp.pid}/clone-llm", json={"scope": "configurator"})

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
        res = await client.delete(f"/{pid}")
        self.assertEqual(res.status_code, 404)
        # and it is untouched
        unchanged = await AIComponent.objects.aget(pid=pid)
        self.assertEqual(unchanged.name, "secret")
