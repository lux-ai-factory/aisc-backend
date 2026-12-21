"""Which model an assistant talks to, and which endpoints it may not.

The assistants (risk mapper, card agent) all resolve their model through
`services.ai_assistant.resolve_chat`: the project's own project-level LLM
component first, the stack setting second, and an out-and-out refusal when neither
is set up. The component is the project's own endpoint, so it goes through the same
allowed-hosts door as a component test — read before the call, never after.
"""
from django.test import TestCase, override_settings

from aisc_backend.models.ai_system import AIComponent, AIComponentRole, AIComponentType
from aisc_backend.models.connection import AllowedHost
from aisc_backend.models.project import Project
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.services import ai_assistant, component_secrets


async def _project(name="assistant", role=MembershipRole.Owner):
    project = await Project.objects.acreate(name=name, description="", status="Ready")
    if role is not None:
        await ProjectMember.objects.acreate(
            project=project, subject="development", role=role,
        )
    return project


async def _model_endpoint(project, name, url, *, model="", key=None, roles=("tool",)):
    """An OpenAI-compatible endpoint component with tool-family role(s) (ADR 0024)."""
    component = await AIComponent.objects.acreate(
        project=project, name=name, description="",
        component_type=AIComponentType.ENDPOINT, url=url,
        protocol="openai-chat", adapter="openai",
        adapter_config=({"model": model} if model else {}),
    )
    for role in roles:
        await AIComponentRole.objects.acreate(
            component=component, role=role, name=role, description="",
        )
    if key is not None:
        key_name = component_secrets.component_key_name(component.pid)
        await component_secrets.set_secret(project.pk, key_name, key)
        component.secret_key = key_name
        await component.asave(update_fields=["secret_key"])
    return component


@override_settings(CONTROL_OBJECTIVES_LLM_BASE_URL="", CARD_AGENT_LLM_BASE_URL="")
class ResolveChatTest(TestCase):

    async def test_no_model_anywhere_says_what_to_configure(self):
        project = await _project()
        with self.assertRaises(ai_assistant.NoModelConfigured) as caught:
            await ai_assistant.resolve_chat(
                project,
                purpose="the risk mapper",
                base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
                model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
                api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
            )
        self.assertIn("CONTROL_OBJECTIVES_LLM_BASE_URL", str(caught.exception))

    @override_settings(CONTROL_OBJECTIVES_LLM_BASE_URL="https://models.example/v1")
    async def test_the_stack_setting_is_the_fallback(self):
        project = await _project()
        chat = await ai_assistant.resolve_chat(
            project,
            purpose="the risk mapper",
            base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
            model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
            api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
        )
        self.assertTrue(callable(chat))

    @override_settings(CONTROL_OBJECTIVES_LLM_BASE_URL="")
    async def test_a_public_project_model_wins_over_the_stack_setting(self):
        project = await _project()
        await _model_endpoint(
            project, "judge", "https://models.example/v1", model="gpt-4o-mini"
        )
        chat = await ai_assistant.resolve_chat(
            project,
            purpose="the risk mapper",
            base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
            model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
            api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
        )
        self.assertTrue(callable(chat))

    async def test_a_helper_role_endpoint_is_selected_without_generic_tool(self):
        project = await _project()
        helper = await _model_endpoint(
            project, "judge", "https://models.example/v1", model="m", roles=("judge",)
        )
        chat = await ai_assistant.resolve_chat(
            project,
            purpose="the risk mapper",
            base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
            model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
            api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
        )
        self.assertTrue(callable(chat))
        from aisc_backend.models.project_config import ProjectConfig, ProjectConfigCategory

        await ProjectConfig.objects.acreate(
            project=project, name="ai_assistant", description="",
            key="ai_assistant", category=ProjectConfigCategory.VARIABLES,
            json_value={"type": "string", "value": str(helper.pid)},
        )
        self.assertEqual((await ai_assistant._chosen_component(project)).pk, helper.pk)

    async def test_an_assessed_only_endpoint_is_not_selected_as_assistant_model(self):
        project = await _project()
        await _model_endpoint(
            project, "assessed llm", "https://models.example/v1",
            model="m", roles=("assessed",),
        )
        with self.assertRaises(ai_assistant.NoModelConfigured):
            await ai_assistant.resolve_chat(
                project,
                purpose="the risk mapper",
                base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
                model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
                api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
            )

    async def test_a_model_at_an_internal_address_is_refused_before_the_call(self):
        project = await _project()
        await _model_endpoint(project, "judge", "http://169.254.169.254/latest")
        with self.assertRaises(ai_assistant.DestinationRefused) as caught:
            await ai_assistant.resolve_chat(
                project,
                purpose="the risk mapper",
                base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
                model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
                api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
            )
        self.assertIn("judge", str(caught.exception))

    async def test_a_model_on_the_private_network_is_refused_unless_listed(self):
        project = await _project()
        await _model_endpoint(project, "judge", "http://10.0.0.5:11434/v1")
        with self.assertRaises(ai_assistant.DestinationRefused):
            await ai_assistant.resolve_chat(
                project,
                purpose="the risk mapper",
                base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
                model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
                api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
            )

        # listing it in the project's allowed hosts opens the door for the next call
        await AllowedHost.objects.acreate(project=project, host="10.0.0.5:11434")
        chat = await ai_assistant.resolve_chat(
            project,
            purpose="the risk mapper",
            base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
            model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
            api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
        )
        self.assertTrue(callable(chat))

    async def test_the_named_assistant_component_wins(self):
        project = await _project()
        # two project-level endpoints; the named one wins even though it sorts later
        await _model_endpoint(project, "aaa", "https://a.example/v1", model="m")
        chosen = await _model_endpoint(
            project, "zzz", "https://z.example/v1", model="m", key="sk"
        )
        from aisc_backend.models.project_config import ProjectConfig, ProjectConfigCategory

        await ProjectConfig.objects.acreate(
            project=project, name="ai_assistant", description="",
            key="ai_assistant", category=ProjectConfigCategory.VARIABLES,
            json_value={"type": "string", "value": str(chosen.pid)},
        )
        captured: dict = {}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                captured["url"] = url

                class Response:
                    status_code = 200

                    def json(self):
                        return {"choices": [{"message": {"content": "ok"}}]}

                return Response()

        import httpx

        original = httpx.AsyncClient
        httpx.AsyncClient = lambda **kwargs: FakeClient()  # type: ignore[assignment]
        try:
            chat = await ai_assistant.resolve_chat(
                project,
                purpose="the risk mapper",
                base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
                model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
                api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
            )
            await chat([{"role": "user", "content": "hi"}])
        finally:
            httpx.AsyncClient = original  # type: ignore[assignment]
        self.assertEqual(captured["url"], "https://z.example/v1/chat/completions")

    async def test_a_model_is_asked_with_its_stored_key(self):
        project = await _project()
        await _model_endpoint(
            project, "judge", "https://models.example/v1", model="my-model", key="sk-secret"
        )
        captured: dict = {}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                captured["url"] = url
                captured["json"] = json
                captured["headers"] = headers

                class Response:
                    status_code = 200

                    def json(self):
                        return {"choices": [{"message": {"content": "hello"}}]}

                return Response()

        import httpx

        original = httpx.AsyncClient
        httpx.AsyncClient = lambda **kwargs: FakeClient()  # type: ignore[assignment]
        try:
            chat = await ai_assistant.resolve_chat(
                project,
                purpose="the risk mapper",
                base_url_setting="CONTROL_OBJECTIVES_LLM_BASE_URL",
                model_setting="CONTROL_OBJECTIVES_LLM_MODEL",
                api_key_setting="CONTROL_OBJECTIVES_LLM_API_KEY",
            )
            answer = await chat([{"role": "user", "content": "hi"}])
        finally:
            httpx.AsyncClient = original  # type: ignore[assignment]

        self.assertEqual(answer, "hello")
        self.assertEqual(captured["url"], "https://models.example/v1/chat/completions")
        self.assertEqual(captured["json"]["model"], "my-model")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer sk-secret")
