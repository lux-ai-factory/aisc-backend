"""The source-descriptor validation endpoint (ADR 0014)."""
from unittest.mock import patch

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.repositories.project_repository import ProjectRepository
from aisc_backend.routers.project import router
from config.settings import MODEL_LISTING_SSL_VERIFY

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


class _StreamResponse(_Response):
    """Minimal streaming context manager: status/headers only, no body read."""

    def __init__(self, status_code: int, headers: dict | None = None):
        super().__init__(status_code)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class ValidateSourceTestCase(TestCase):
    async def test_existing_file_reports_exists_and_derived_format(self):
        project = await owned_project()
        with patch("aisc_backend.routers.project.httpx.head", return_value=_Response(200)) as head:
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://x/y.onnx"}, "secret": "tok"},
            )
        self.assertEqual(res.status_code, 200, res.data)
        body = res.json()
        self.assertTrue(body["exists"])
        self.assertEqual(body["status"], 200)
        self.assertEqual(body["format"], "onnx")
        # A path with a known extension is a **file** address (ADR 0019).
        self.assertEqual(body["kind"], "file")
        # The token is sent as a bearer header and never returned (I7).
        _, kwargs = head.call_args
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer tok"})
        self.assertEqual(kwargs["verify"], MODEL_LISTING_SSL_VERIFY)
        self.assertNotIn("tok", res.content.decode())

    async def test_a_reachable_pathless_url_is_an_endpoint(self):
        project = await owned_project()
        with patch("aisc_backend.routers.project.httpx.head", return_value=_Response(200)):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://api.test/v1"}},
            )
        body = res.json()
        self.assertTrue(body["exists"])
        self.assertIsNone(body["format"])
        # A reachable URL with no file signal is a live **endpoint** (ADR 0019).
        self.assertEqual(body["kind"], "endpoint")

    async def test_pathless_endpoint_answers_401_or_404_are_still_reachable(self):
        project = await owned_project()
        for status in (401, 403, 404, 405):
            with self.subTest(status=status), patch(
                "aisc_backend.routers.project.httpx.head", return_value=_Response(status)
            ):
                res = await client.post(
                    f"/{project.pid}/sources/validate",
                    json={"source": "url", "source_config": {"url": "https://api.test/v1"}},
                )
            body = res.json()
            self.assertTrue(body["exists"], body)
            self.assertEqual(body["status"], status)
            self.assertEqual(body["kind"], "endpoint")
            self.assertIsNone(body["format"])
            self.assertIsNone(body["error"])

    async def test_non_upload_source_without_a_url_reports_missing_url(self):
        project = await owned_project()
        res = await client.post(
            f"/{project.pid}/sources/validate",
            json={"source": "url", "source_config": {}},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["exists"])
        self.assertEqual(body["error"], "Enter a URL")
        self.assertEqual(body["kind"], "unknown")

    async def test_a_file_content_type_is_a_file_signal(self):
        project = await owned_project()

        class _Typed(_Response):
            def __init__(self, status_code: int, content_type: str):
                super().__init__(status_code)
                self.headers = {"content-type": content_type}

        with patch(
            "aisc_backend.routers.project.httpx.head",
            return_value=_Typed(200, "text/csv; charset=utf-8"),
        ):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://api.test/download"}},
            )
        body = res.json()
        self.assertEqual(body["kind"], "file")
        self.assertEqual(body["content_type"], "text/csv; charset=utf-8")

    async def test_missing_file_reports_not_exists(self):
        project = await owned_project()
        with patch("aisc_backend.routers.project.httpx.head", return_value=_Response(404)):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://x/y.csv"}},
            )
        body = res.json()
        self.assertFalse(body["exists"])
        self.assertEqual(body["status"], 404)
        self.assertEqual(body["format"], "csv")
        # An unreachable target has no reachability signal.
        self.assertEqual(body["kind"], "unknown")
        self.assertIn("404", body["error"])

    async def test_head_failure_falls_back_to_streaming_get_for_endpoint(self):
        project = await owned_project()
        with patch(
            "aisc_backend.routers.project.httpx.head", side_effect=OSError("no head")
        ), patch(
            "aisc_backend.routers.project.httpx.stream",
            return_value=_StreamResponse(404),
        ) as stream:
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://api.test/v1"}, "secret": "tok"},
            )
        self.assertEqual(res.status_code, 200, res.data)
        body = res.json()
        self.assertTrue(body["exists"])
        self.assertEqual(body["status"], 404)
        self.assertEqual(body["kind"], "endpoint")
        self.assertIsNone(body["error"])
        args, kwargs = stream.call_args
        self.assertEqual(args, ("GET", "https://api.test/v1"))
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer tok"})
        self.assertEqual(kwargs["verify"], MODEL_LISTING_SSL_VERIFY)

    async def test_head_failure_falls_back_to_streaming_get_for_file(self):
        project = await owned_project()
        with patch(
            "aisc_backend.routers.project.httpx.head", side_effect=OSError("no head")
        ), patch(
            "aisc_backend.routers.project.httpx.stream",
            return_value=_StreamResponse(200),
        ):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://x/y.onnx"}},
            )
        body = res.json()
        self.assertTrue(body["exists"])
        self.assertEqual(body["status"], 200)
        self.assertEqual(body["format"], "onnx")
        self.assertEqual(body["kind"], "file")

    async def test_an_unreachable_url_is_a_result_not_a_crash(self):
        project = await owned_project()
        with patch(
            "aisc_backend.routers.project.httpx.head", side_effect=OSError("boom")
        ), patch(
            "aisc_backend.routers.project.httpx.stream", side_effect=OSError("boom")
        ):
            res = await client.post(
                f"/{project.pid}/sources/validate",
                json={"source": "url", "source_config": {"url": "https://x/y.csv"}},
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
        self.assertEqual(res.json()["kind"], "unknown")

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

    def test_the_format_comes_from_the_path_not_the_host(self):
        from aisc_backend.routers.project import _format_from_url

        # A bare host is not a `.co`/`.com` file.
        self.assertIsNone(_format_from_url("https://huggingface.co"))
        self.assertIsNone(_format_from_url("https://huggingface.co/"))
        self.assertIsNone(_format_from_url("https://api.test/v1"))
        self.assertEqual(_format_from_url("https://x/a/b.csv?token=1"), "csv")
