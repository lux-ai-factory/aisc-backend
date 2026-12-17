"""The remaining outbound qualification-service contract: the builtin default
questionnaire. Card building and vocabularies run in-process in the backend
(ADR 0022), so they make no HTTP requests.
"""

from unittest import IsolatedAsyncioTestCase, mock

import httpx

from aisc_qualification.services import qualification_service as qualification


class ServiceClientTest(IsolatedAsyncioTestCase):
    def client(self, module, handler):
        real_client = httpx.AsyncClient
        return mock.patch.object(
            module.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: real_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
        )

    async def test_default_questionnaire_contract(self):
        requests = []

        def handler(request):
            requests.append(request)
            self.assertEqual(request.headers["X-AISC-Service-Token"], "secret")
            return httpx.Response(200, json={"name": "Annex IV default", "questions": []})

        with (
            mock.patch.object(
                qualification, "QUALIFICATION_SERVICE_URL", "http://qualification:8000/"
            ),
            mock.patch.object(qualification, "SERVICE_TOKEN_FOR_APPS", "secret"),
            self.client(qualification, handler),
        ):
            self.assertEqual(
                (await qualification.get_default_questionnaire())["name"],
                "Annex IV default",
            )
        self.assertEqual(
            [(r.method, r.url.path) for r in requests],
            [("GET", "/api/default-questionnaire")],
        )

    async def test_configured_failures_are_not_successful_fallbacks(self):
        for status in (401, 503):
            with (
                mock.patch.object(qualification, "QUALIFICATION_SERVICE_URL", "http://service"),
                self.client(qualification, lambda r: httpx.Response(status)),
            ):
                with self.assertRaises(qualification.QualificationServiceError):
                    await qualification.get_default_questionnaire()

        def offline(request):
            raise httpx.ConnectError("offline")

        with (
            mock.patch.object(qualification, "QUALIFICATION_SERVICE_URL", "http://service"),
            self.client(qualification, offline),
        ):
            with self.assertRaises(qualification.QualificationServiceError):
                await qualification.get_default_questionnaire()

    async def test_invalid_json(self):
        with (
            mock.patch.object(qualification, "QUALIFICATION_SERVICE_URL", "http://qualification"),
            self.client(qualification, lambda r: httpx.Response(200, text="not JSON")),
        ):
            with self.assertRaises(qualification.QualificationServiceError):
                await qualification.get_default_questionnaire()
