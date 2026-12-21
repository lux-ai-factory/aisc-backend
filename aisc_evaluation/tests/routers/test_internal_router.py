"""
Regression tests for the internal router.

`upload_evaluation_artifact` derives the stored object's extension with
`Path(file.name).suffix`, which requires `pathlib.Path`. Importing ninja's
`Path` (the path-parameter helper) into this module shadows it and makes every
artifact upload fail with `'Path' object has no attribute 'suffix'`. The eval
worker does not check the response status, so such a failure is silent and the
artifact is lost while the evaluation still reports success.
"""
import os
import pathlib
import uuid
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_evaluation.models import EvaluationPlugin, EvaluationInput
from aisc_plugins.models import Plugin, PluginConfig
from aisc_backend.models import AIComponent, AIComponentType, ProjectConfig, ProjectConfigCategory
from aisc_evaluation.models import Artifact
from aisc_backend.models.ai_system import AISystem
from aisc_evaluation.models import Evaluation, EvaluationStatus
from aisc_backend.models.project import Project, ProjectStatus
from aisc_evaluation.routers import internal
from aisc_evaluation.routers.internal import router as internal_router

client = TestAsyncClient(internal_router)

# The internal router is gated by InternalSharedKeyAuth, which reads this at
# request time; callers must present it as X-Internal-Secret.
INTERNAL_SECRET = "test-internal-secret"


class InternalRouterPathImportTestCase(TestCase):
    def test_path_is_pathlib_not_ninja(self):
        """ninja's `Path` has no `.suffix`; only pathlib's does."""
        self.assertIs(internal.Path, pathlib.Path)


class UploadEvaluationArtifactTestCase(TestCase):
    def setUp(self):
        project = Project.objects.create(name="p", status=ProjectStatus.Ready)
        self.evaluation = Evaluation.objects.create(
            status=EvaluationStatus.Pending, project=project
        )
        plugin = Plugin.objects.create(
            name="DemoPlugin",
            display_name="Demo",
            package_name="demo-pkg",
            version="0.1.0",
            project=project,
        )
        plugin_config = PluginConfig.objects.create(plugin=plugin, config={})
        self.evaluation_plugin = EvaluationPlugin.objects.create(
            evaluation=self.evaluation, plugin_config=plugin_config
        )

    async def test_upload_artifact_stores_file_with_original_suffix(self):
        upload = SimpleUploadedFile(
            "plugin_execution.log", b"log body", content_type="text/plain"
        )

        with (
            patch.dict(os.environ, {"INTERNAL_API_KEY": INTERNAL_SECRET}),
            patch.object(internal.file_repository, "upload_file", return_value=True),
        ):
            response = await client.post(
                f"/evaluations/{self.evaluation.pid}/artifacts",
                data={"evaluation_plugin_uuid": str(self.evaluation_plugin.pid)},
                FILES={"file": upload},
                headers={"X-Internal-Secret": INTERNAL_SECRET},
            )

        self.assertEqual(200, response.status_code)

        # Stored under a fresh UUID that keeps the original extension.
        stored_name = response.data["file_name"]
        self.assertTrue(stored_name.endswith(".log"))
        uuid.UUID(stored_name.removesuffix(".log"))

        # And the Artifact row keeps the human-readable original name.
        artifact = await Artifact.objects.aget(data=stored_name)
        self.assertEqual("plugin_execution.log", artifact.name)


class InternalProjectConfigsTestCase(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="proj", status=ProjectStatus.Ready)

    async def test_get_project_configs_typed(self):
        await ProjectConfig.objects.acreate(
            project=self.project,
            name="Max tokens",
            key="max_tokens",
            category=ProjectConfigCategory.VARIABLES,
            json_value={"type": "number", "value": 42},
        )
        with patch.dict(os.environ, {"INTERNAL_API_KEY": INTERNAL_SECRET}):
            response = await client.get(
                f"/projects/settings/{self.project.pid}",
                headers={"X-Internal-Secret": INTERNAL_SECRET},
            )
        self.assertEqual(200, response.status_code)
        body = response.data
        self.assertEqual(len(body), 1)
        self.assertIn("encrypted_value", body[0])
        self.assertEqual(body[0]["json_value"], {"type": "number", "value": 42})


class InternalEvaluationInputsTestCase(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="proj", status=ProjectStatus.Ready)
        self.system = AISystem.objects.create(project=self.project, name="sys", description="")
        self.endpoint = AIComponent.objects.create(
            name="llm", description="", data="",
            component_type=AIComponentType.ENDPOINT, project=self.project,
            url="http://example.com/v1", protocol="openai-chat",
            adapter="openai", adapter_config={"model": "gpt-4o"},
            secret_key="k",
        )
        ProjectConfig.objects.create(
            project=self.project, name="Key", key="k",
            category=ProjectConfigCategory.SECRETS, encrypted_value="cipher",
        )
        self.evaluation = Evaluation.objects.create(status=EvaluationStatus.Pending, project=self.project)
        self.plugin = Plugin.objects.create(
            name="DemoPlugin", display_name="Demo",
            package_name="demo-pkg", version="0.1.0", project=self.project,
        )
        self.plugin_config = PluginConfig.objects.create(plugin=self.plugin, config={})
        self.evaluation_plugin = EvaluationPlugin.objects.create(
            evaluation=self.evaluation, plugin_config=self.plugin_config
        )
        self.evaluation_input = EvaluationInput.objects.create(
            evaluation_plugin=self.evaluation_plugin, name="llm",
            component=self.endpoint, value={},
            adapter="openai", adapter_version="1", adapter_config={"model": "gpt-4o"},
            provenance={"url": "http://example.com/v1", "protocol": "openai-chat",
                        "adapter": "openai", "version": "1", "config_hash": "h",
                        "face": "openai-chat"},
        )

    async def test_get_evaluation_inputs_returns_typed_entries(self):
        with patch.dict(os.environ, {"INTERNAL_API_KEY": INTERNAL_SECRET}):
            response = await client.get(
                f"/evaluations/{self.evaluation.pid}/inputs",
                headers={"X-Internal-Secret": INTERNAL_SECRET},
            )
        self.assertEqual(200, response.status_code)
        body = response.data
        entry = body[str(self.evaluation_plugin.pid)][0]
        self.assertEqual(entry["name"], "llm")
        self.assertEqual(entry["component_type"], "endpoint")
        self.assertEqual(entry["url"], "http://example.com/v1")
        self.assertEqual(entry["protocol"], "openai-chat")
        self.assertEqual(entry["adapter"], "openai")
        self.assertEqual(entry["adapter_config"], {"model": "gpt-4o"})
        self.assertEqual(entry["face"], "openai-chat")
        # the key travels encrypted, and the standard adapter needs no install
        self.assertEqual(entry["secret_encrypted_value"], "cipher")
        self.assertIsNone(entry["install_target"])
        self.assertNotIn("endpoint_url", entry)
        self.assertNotIn("secret_key", entry)
        # the door's allowlist is resolved at dispatch, so the run is self-contained
        self.assertEqual(entry["allowed_hosts"], [])
        self.assertIn("postgres", entry["stack_hosts"])
        self.assertIn("config_hash", entry)

    async def test_a_reference_model_surfaces_format_and_json_value(self):
        model = await AIComponent.objects.acreate(
            name="onnx", description="", data="",
            component_type=AIComponentType.MODEL, project=self.project,
            format="hf", json_value={"repo_id": "acme/onnx", "filename": "m.onnx"},
        )
        await EvaluationInput.objects.acreate(
            evaluation_plugin=self.evaluation_plugin, name="model",
            component=model, value={},
            adapter="hf-onnx", adapter_version="1", adapter_config={},
        )
        with patch.dict(os.environ, {"INTERNAL_API_KEY": INTERNAL_SECRET}):
            response = await client.get(
                f"/evaluations/{self.evaluation.pid}/inputs",
                headers={"X-Internal-Secret": INTERNAL_SECRET},
            )
        self.assertEqual(200, response.status_code)
        entries = {e["name"]: e for e in response.data[str(self.evaluation_plugin.pid)]}
        entry = entries["model"]
        self.assertEqual(entry["component_type"], "model")
        self.assertEqual(entry["data"], "")
        self.assertEqual(entry["format"], "hf")
        self.assertEqual(entry["json_value"], {"repo_id": "acme/onnx", "filename": "m.onnx"})

    async def test_provenance_merges_into_the_input(self):
        with patch.dict(os.environ, {"INTERNAL_API_KEY": INTERNAL_SECRET}):
            response = await client.post(
                f"/evaluations/{self.evaluation.pid}/provenance",
                json={"provenance": {
                    str(self.evaluation_plugin.pid): {"llm": {"calls": 3, "errors": 1}},
                }},
                headers={"X-Internal-Secret": INTERNAL_SECRET},
            )
        self.assertEqual(200, response.status_code, response.text)
        inp = await EvaluationInput.objects.aget(pk=self.evaluation_input.pk)
        self.assertEqual(inp.provenance["calls"], 3)
        self.assertEqual(inp.provenance["errors"], 1)
        # the dispatch snapshot is kept, the door only adds counts
        self.assertEqual(inp.provenance["url"], "http://example.com/v1")
