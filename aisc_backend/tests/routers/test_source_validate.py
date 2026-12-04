"""The source-descriptor validation endpoint (ADR 0014)."""
from unittest.mock import patch

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.repositories.project_repository import ProjectRepository
from aisc_backend.routers.project import router

client = TestAsyncClient(router)


async def owned_project():
    project = await ProjectRepository().create("p")
    await ProjectMember.objects.acreate(
        project=project, subject="development", role=MembershipRole.Owner
    )
    return project


class _Response:
    def __init__(self, status_code: int):
        self.status_code = status_code


class ValidateSourceTestCase(TestCase):
    async def test_existing_file_reports_exists_and_derived_format(self):
        project = await owned_project()
        with patch("aisc_backend.routers.project.httpx.head", return_value=_Response(200)) as head:
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "http", "source_config": {"url": "https://x/y.onnx"}, "secret": "tok"},
            )
        self.assertEqual(res.status_code, 200, res.data)
        body = res.json()
        self.assertTrue(body["exists"])
        self.assertEqual(body["status"], 200)
        self.assertEqual(body["format"], "onnx")
        # The token is sent as a bearer header and never returned (I7).
        _, kwargs = head.call_args
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer tok"})
        self.assertNotIn("tok", res.content.decode())

    async def test_missing_file_reports_not_exists(self):
        project = await owned_project()
        with patch("aisc_backend.routers.project.httpx.head", return_value=_Response(404)):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "http", "source_config": {"url": "https://x/y.csv"}},
            )
        body = res.json()
        self.assertFalse(body["exists"])
        self.assertEqual(body["status"], 404)
        self.assertEqual(body["format"], "csv")
        self.assertIn("404", body["error"])

    async def test_an_unreachable_url_is_a_result_not_a_crash(self):
        project = await owned_project()
        with patch("aisc_backend.routers.project.httpx.head", side_effect=OSError("boom")):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "http", "source_config": {"url": "https://x/y.csv"}},
            )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["exists"])
        self.assertEqual(res.json()["error"], "Could not reach the URL")

    async def test_upload_source_skips_the_check(self):
        project = await owned_project()
        res = await client.post(
            f"/{project.pid}/sources/validate",
            json={"source": "upload", "source_config": {}},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["exists"])
        self.assertIsNone(res.json()["status"])

    async def test_unknown_source_is_rejected(self):
        project = await owned_project()
        res = await client.post(
            f"/{project.pid}/sources/validate",
            json={"source": "nope", "source_config": {}},
        )
        self.assertEqual(res.status_code, 400)

    async def test_the_component_kind_is_passed_to_url_for_as_context(self):
        # The component Type is context to the source (never a source field): a
        # source that maps to a namespaced location builds the right URL from it.
        from aisc_plugin_interface.adapters import SourceAdapter

        seen = {}

        class _Typed(SourceAdapter):
            id = "typed"

            def url_for(self, descriptor, *, context=None):
                seen["context"] = context
                return "https://x/y.csv"

            def fetch(self, descriptor, secret, *, context=None):
                return b""

        project = await owned_project()
        with patch(
            "aisc_backend.routers.project.component_service.source_adapter_class",
            return_value=_Typed,
        ), patch("aisc_backend.routers.project.httpx.head", return_value=_Response(200)):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "typed", "source_config": {}, "component_type": "dataset"},
            )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(seen["context"].component_type, "dataset")
