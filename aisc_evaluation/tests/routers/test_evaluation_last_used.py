"""
Evaluation create records which plugin config the run used.

The plugin loader and the celery dispatch are mocked, so this exercises the
router + ORM path only: the resolved ``PluginConfig`` gets ``last_used_at``
stamped, and an unused config keeps ``last_used_at`` null.
"""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models.project import Project, ProjectStatus
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_evaluation.routers.evaluation import router
from aisc_plugins.models import Plugin, PluginConfig


client = TestAsyncClient(router)


class EvaluationLastUsedTestCase(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="p", status=ProjectStatus.Ready)
        ProjectMember.objects.create(
            project=self.project, subject="development", role=MembershipRole.Owner
        )

    async def _plugin_with_configs(self):
        plugin = await Plugin.objects.acreate(
            name="DemoPlugin", display_name="Demo", package_name="demo-pkg",
            version="0.1.0", project=self.project,
        )
        current = await PluginConfig.objects.acreate(
            plugin=plugin, config={"which": "current"}, name="current"
        )
        other = await PluginConfig.objects.acreate(
            plugin=plugin, config={"which": "other"}, name="other"
        )
        plugin.current_config = current
        await plugin.asave()
        return plugin, current, other

    def _mock(self):
        return (
            patch(
                "aisc_plugins.routers.plugin.plugin_loader.load_plugin",
                return_value=SimpleNamespace(
                    input_definitions=[], project_config_definitions=[]
                ),
            ),
            patch(
                "aisc_backend.services.celery_service.run_evaluation",
                new=AsyncMock(return_value=SimpleNamespace(task_id=str(uuid.uuid4()))),
            ),
        )

    async def _create(self, *, config_id=None):
        payload = {
            "project_pid": str(self.project.pid),
            "plugins_to_run": [{"name": "DemoPlugin"}],
        }
        if config_id is not None:
            payload["plugins_to_run"][0]["config_id"] = config_id
        load_patch, run_patch = self._mock()
        with load_patch, run_patch:
            return await client.post("/task", json=payload)

    async def test_creating_an_evaluation_stamps_the_chosen_config(self):
        _, current, other = await self._plugin_with_configs()
        response = await self._create()
        self.assertEqual(200, response.status_code, response.text)

        await current.arefresh_from_db()
        await other.arefresh_from_db()
        self.assertIsNotNone(current.last_used_at)
        self.assertIsNone(other.last_used_at)

    async def test_an_explicit_config_id_is_the_one_stamped(self):
        _, current, other = await self._plugin_with_configs()
        response = await self._create(config_id=other.id)
        self.assertEqual(200, response.status_code, response.text)

        await current.arefresh_from_db()
        await other.arefresh_from_db()
        self.assertIsNone(current.last_used_at)
        self.assertIsNotNone(other.last_used_at)
