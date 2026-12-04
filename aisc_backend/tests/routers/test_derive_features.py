from unittest.mock import patch

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models import AIComponent, AIComponentType
from aisc_backend.models.ai_system import AISystem
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.repositories import file_repository
from aisc_backend.repositories.project_repository import ProjectRepository
from aisc_backend.routers.project import derive_datashape
from aisc_backend.routers.project_config import router
from aisc_backend.services import celery_service
from aisc_backend.services import components as component_service
from aisc_plugin_interface.adapters import BUILTIN_ADAPTERS

import io

client = TestAsyncClient(router)
project_repository = ProjectRepository()


async def owned_project():
    project = await project_repository.create("p")
    await ProjectMember.objects.acreate(
        project=project, subject="development", role=MembershipRole.Owner
    )
    return project


class DeriveFeaturesRouterTestCase(TestCase):
    async def get_dataset(self, project, data="ds.csv"):
        system = await AISystem.objects.acreate(project=project, name="sys", description="")
        return await AIComponent.objects.acreate(
            name="ds", description="", data=data,
            component_type=AIComponentType.DATASET, system=system,
        )

    async def test_derive_features_requires_dataset_component(self):
        project = await owned_project()
        model = await AIComponent.objects.acreate(
            name="m", description="", component_type=AIComponentType.MODEL,
            system=await AISystem.objects.acreate(project=project, name="sys", description=""),
        )
        res = await client.post(
            f"/{project.pid}/derive-features?source_dataset_pid={str(model.pid)}",
        )
        self.assertEqual(res.status_code, 400, res.text)

    async def test_derive_features_rejects_missing_dataset(self):
        project = await owned_project()
        res = await client.post(
            f"/{project.pid}/derive-features?source_dataset_pid=00000000-0000-0000-0000-000000000000",
        )
        self.assertEqual(res.status_code, 400, res.text)

    async def test_derive_features_returns_extracted_features(self):
        project = await owned_project()
        dataset = await self.get_dataset(project)

        with patch("aisc_backend.routers.project_config.ai_component_repository.get") as mock_get, \
             patch("aisc_backend.routers.project_config.derive_datashape") as mock_derive:
            mock_get.return_value = dataset
            mock_derive.return_value = {
                "version": 1,
                "source_dataset_pid": str(dataset.pid),
                "source_format": "csv",
                "row_count": 2,
                "features": [
                    {"name": "a", "dtype": "int64", "semantic_type": "numeric", "role": "feature"},
                    {"name": "b", "dtype": "object", "semantic_type": "categorical", "role": "feature"},
                ],
            }
            res = await client.post(
                f"/{project.pid}/derive-features?source_dataset_pid={str(dataset.pid)}",
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.data["source_format"], "csv")
            self.assertEqual(len(res.data["features"]), 2)


class _FakeFormatAdapter:
    id = "arrow"
    reads = ("arrow",)
    produces = ("table", "records")

    def __init__(self, config=None):
        self.config = config or {}

    def load(self, source, produce):
        return []


class DeriveDatashapeAdapterTestCase(TestCase):
    """Derivation materialises the origin then runs the format adapter (ADR 0013):
    in-process for an uploaded builtin format, on the worker otherwise."""

    def _component(self, **fields):
        defaults = dict(name="ds", description="", data="")
        defaults.update(fields)
        return AIComponent(**defaults)

    async def test_a_local_builtin_format_runs_the_adapter_in_process(self):
        # `tsv` is a builtin format now supported (the old path was csv/parquet).
        component = self._component(
            component_type=AIComponentType.DATASET, format="tsv", data="ds.tsv",
        )
        content = b"a\tb\n1\tx\n2\ty\n"
        with patch.object(component_service, "installed_adapters", return_value=list(BUILTIN_ADAPTERS)), \
             patch.object(file_repository, "get_object", return_value={"Body": io.BytesIO(content)}):
            result = await derive_datashape(component)

        self.assertEqual(result["source_format"], "tsv")
        self.assertEqual([f["name"] for f in result["features"]], ["a", "b"])
        self.assertEqual(result["row_count"], 2)
        # Example values per feature (ADR 0013).
        self.assertEqual(result["features"][0]["samples"], [1, 2])
        self.assertEqual(result["features"][1]["samples"], ["x", "y"])

    async def test_a_http_source_derives_on_the_worker(self):
        component = self._component(
            component_type=AIComponentType.DATASET, source="http", format="csv",
            source_config={"url": "https://example.test/d.csv"},
        )
        expected = {
            "version": 1,
            "source_dataset_pid": "pid",
            "source_format": "csv",
            "row_count": 1,
            "features": [
                {"name": "x", "dtype": "int64", "semantic_type": "numeric", "role": "feature"}
            ],
        }
        with patch.object(component_service, "installed_adapters", return_value=list(BUILTIN_ADAPTERS)), \
             patch("aisc_backend.routers.project.model_listing.encrypted_secret_for", return_value=None), \
             patch.object(celery_service, "derive_datashape", return_value={"datashape": expected}) as worker:
            result = await derive_datashape(component)

        self.assertEqual(result, expected)
        worker.assert_called_once()
        spec = worker.call_args.args[0]
        self.assertEqual(spec["source"], "http")
        self.assertEqual(spec["source_config"], {"url": "https://example.test/d.csv"})
        self.assertEqual(spec["adapter"], "csv")
        self.assertEqual(spec["source_format"], "csv")

    async def test_a_plugin_shipped_format_derives_on_the_worker(self):
        component = self._component(
            component_type=AIComponentType.DATASET, source="upload", format="arrow", data="ds.arrow",
        )
        expected = {"version": 1, "source_dataset_pid": "pid", "source_format": "arrow",
                    "row_count": 0, "features": []}
        with patch.object(component_service, "resolve_data_adapter", return_value=_FakeFormatAdapter), \
             patch.object(component_service, "adapter_install_target", return_value={
                 "package": "aisc-plugin-example", "version": "0.3.1",
                 "module": "m", "class_name": "ArrowDataAdapter",
             }), \
             patch.object(file_repository, "get_object", return_value={"Body": io.BytesIO(b"x")}), \
             patch.object(celery_service, "derive_datashape", return_value={"datashape": expected}) as worker:
            result = await derive_datashape(component)

        self.assertEqual(result, expected)
        spec = worker.call_args.args[0]
        self.assertEqual(spec["source"], "upload")
        self.assertTrue(spec["source_b64"])
