from django.test import TestCase
from ninja.testing import TestAsyncClient
from unittest.mock import AsyncMock, patch

from aisc_backend.models import AIComponent, AIComponentType, Project, ProjectConfig, ProjectConfigCategory
from aisc_evaluation.models import Artifact, Evaluation, EvaluationInput, EvaluationPlugin, EvaluationStatus
from aisc_plugins.models import Plugin, PluginConfig
from aisc_backend.models import AllowedHost
from aisc_backend.models.system import System, SystemVersion
from aisc_qualification.models import Qualification, Questionnaire
from aisc_control_objectives.models import (
    ControlObjective, ObjectiveProfile, Risk, RiskObjectiveMapping,
)
from aisc_controls.models import (
    ControlQuestion, ControlSource, ControlTemplate, ProjectChecklist,
    Submission, SubmissionAnswer,
)
from aisc_report.models import Report, ReportLayout, ProjectReportSettings
from aisc_backend.models.ai_system import AISystem
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.routers.project import router as project_router
from aisc_backend.routers.project import merge_datashape_edits
from aisc_backend.repositories.project_repository import ProjectRepository
from aisc_backend.schemas.project import ProjectInSchema, ProjectOutSchema
from aisc_plugin_interface.adapters import EndpointAdapter
from aisc_plugin_interface.adapters.base import EmptyConfig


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


project_repository = ProjectRepository()


async def owned_project():
    project = await project_repository.create("p")
    await ProjectMember.objects.acreate(
        project=project, subject="development", role=MembershipRole.Owner
    )
    return project
client = TestAsyncClient(project_router)

class ProjectRouterTestCase(TestCase):

    async def test_get_projects(self):
        # A project list is membership-scoped; give the (dev-bypass) caller a
        # membership so the project is visible.
        project = await project_repository.create("test")
        project.description = "a demo project"
        await project.asave()
        await ProjectMember.objects.acreate(
            project=project, subject="development", role=MembershipRole.Owner
        )

        response = await client.get('')

        self.assertEqual(200, response.status_code)
        self.assertEqual(len(response.data), 1)
        item = response.data[0]
        self.assertEqual(item["description"], "a demo project")
        self.assertIsNotNone(item["created_at"])
        # The additive schema fields parse as a datetime and are stable.
        parsed = ProjectOutSchema.model_validate(item)
        self.assertEqual(parsed.description, "a demo project")
        self.assertIsNotNone(parsed.created_at)

    async def test_create_project_makes_caller_owner(self):
        data = ProjectInSchema()
        data.name = "test"

        response = await client.post('', json=data.dict())
        self.assertEqual(200, response.status_code)
        self.assertIsNotNone(response.data)

        project = ProjectOutSchema.model_validate(response.data)
        self.assertIsNotNone(project.pid)
        self.assertEqual(project.name, data.name)
        # The person who starts a project owns it.
        owner = await ProjectMember.objects.filter(
            project__pid=project.pid, role=MembershipRole.Owner
        ).afirst()
        self.assertIsNotNone(owner)

    async def test_owner_write_failure_rolls_back_project(self):
        import unittest.mock as mock

        data = ProjectInSchema()
        data.name = "atomic"
        with mock.patch(
            "aisc_backend.routers.project.ProjectMember.objects"
        ) as member_objects:
            member_objects.create.side_effect = RuntimeError("boom")
            # the test client re-raises view exceptions; the DB write is what matters
            with self.assertRaises(RuntimeError):
                await client.post('', json=data.dict())
        # the project must not be left behind ownerless
        self.assertEqual(await Project.objects.filter(name="atomic").acount(), 0)


class ProjectDeleteRouterTestCase(TestCase):
    async def _project_with_related_rows(self, subject="development", role=MembershipRole.Owner):
        project = await project_repository.create("delete-me")
        await ProjectMember.objects.acreate(project=project, subject=subject, role=role)
        system = await AISystem.objects.acreate(project=project)
        component = await AIComponent.objects.acreate(
            name="Data", description="", data="s3://bucket/data.csv",
            component_type=AIComponentType.DATASET, project=project,
        )
        plugin = await Plugin.objects.acreate(
            name="DemoPlugin", display_name="Demo", description="",
            package_name="demo-pkg", version="0.1.0", project=project,
        )
        plugin_config = await PluginConfig.objects.acreate(plugin=plugin, config={})
        project_config = await ProjectConfig.objects.acreate(
            project=project, name="Key", key="k",
            category=ProjectConfigCategory.SECRETS, encrypted_value="cipher",
        )
        viewer = await ProjectMember.objects.acreate(
            project=project, subject="viewer-subject", role=MembershipRole.Viewer,
        )
        evaluation = await Evaluation.objects.acreate(
            status=EvaluationStatus.Pending, project=project,
        )
        evaluation_plugin = await EvaluationPlugin.objects.acreate(
            evaluation=evaluation, plugin_config=plugin_config,
        )
        evaluation_input = await EvaluationInput.objects.acreate(
            evaluation_plugin=evaluation_plugin, name="data", component=component, value={},
        )
        artifact = await Artifact.objects.acreate(
            evaluation_plugin=evaluation_plugin, name="out", description="",
            data="s3://bucket/out.json",
        )
        return project, {
            "system": system, "component": component, "plugin": plugin,
            "plugin_config": plugin_config, "project_config": project_config,
            "viewer": viewer, "evaluation": evaluation,
            "evaluation_plugin": evaluation_plugin,
            "evaluation_input": evaluation_input, "artifact": artifact,
        }

    async def test_owner_can_delete_project_and_related_rows_cascade(self):
        project, rows = await self._project_with_related_rows()
        pid = project.pid

        response = await client.delete(f"/{pid}")

        self.assertEqual(204, response.status_code)
        self.assertEqual(await Project.objects.filter(pid=pid).acount(), 0)
        for name, row in rows.items():
            model = type(row)
            self.assertEqual(
                await model.objects.filter(pk=row.pk).acount(), 0,
                f"{name} was not deleted with the project",
            )
        # It is gone from the list and by-name resolves nothing.
        listed = await client.get("")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data, [])

    async def test_delete_cascades_optional_domains_and_append_only_rows(self):
        project = await project_repository.create("delete-full")
        await ProjectMember.objects.acreate(
            project=project, subject="development", role=MembershipRole.Owner
        )
        await AllowedHost.objects.acreate(project=project, host="box.local", note="")

        system = await System.objects.acreate(project=project, name="sys", description="")
        version = await SystemVersion.objects.acreate(
            project=project, system=system, number=1, name="v1",
        )
        questionnaire = await Questionnaire.objects.acreate(
            project=project, name="q", description="", definition={},
        )
        qualification = await Qualification.objects.acreate(
            project=project, system_version=version, name="qual", description="",
            status="completed", answers={},
        )
        risk = await Risk.objects.acreate(project=project, name="r", description="")
        objective = await ControlObjective.objects.acreate(
            project=project, name="o", description="", objective_id="CX-1",
            macro_requirement="REQ1", text="Text", assessment_mode="Control",
        )
        mapping = await RiskObjectiveMapping.objects.acreate(
            project=project, name="m", description="", risk=risk, objective=objective,
        )
        profile = await ObjectiveProfile.objects.acreate(
            project=project, name="p", description="",
        )

        source = await ControlSource.objects.acreate(
            name="src", description="", slug="delete-test-source",
        )
        template = await ControlTemplate.objects.acreate(
            name="tpl", description="", catalogue_id="delete-test-checklist",
            source=source,
        )
        question = await ControlQuestion.objects.acreate(
            template=template, order=1, text="Q1",
        )
        checklist = await ProjectChecklist.objects.acreate(
            project=project, name="cl", description="", template=template,
        )
        submission = await Submission.objects.acreate(
            project=project, checklist=checklist,
        )
        answer = await SubmissionAnswer.objects.acreate(
            submission=submission, question=question, answer="yes",
        )

        layout = await ReportLayout.objects.acreate(
            project=project, name="layout",
        )
        report = await Report.objects.acreate(
            project=project, layout=layout, snapshot={},
        )
        report_settings = await ProjectReportSettings.objects.acreate(project=project)

        response = await client.delete(f"/{project.pid}")
        self.assertEqual(204, response.status_code, response.content)

        self.assertEqual(await Project.objects.filter(pid=project.pid).acount(), 0)
        for row in (
            system, version, questionnaire, qualification, risk, objective,
            mapping, profile, checklist, submission, answer, layout, report,
            report_settings,
        ):
            self.assertEqual(
                await type(row).objects.filter(pk=row.pk).acount(), 0,
                f"{type(row).__name__} was not deleted with the project",
            )
        # Shared catalogue rows survive a project teardown.
        self.assertEqual(await ControlTemplate.objects.filter(pk=template.pk).acount(), 1)

    async def test_non_member_cannot_delete_project(self):
        project = await project_repository.create("not-mine")
        response = await client.delete(f"/{project.pid}")
        self.assertEqual(404, response.status_code)
        self.assertEqual(await Project.objects.filter(pid=project.pid).acount(), 1)

    async def test_editor_cannot_delete_project(self):
        project, _ = await self._project_with_related_rows(
            subject="development", role=MembershipRole.Editor,
        )
        response = await client.delete(f"/{project.pid}")
        self.assertEqual(403, response.status_code)
        self.assertEqual(await Project.objects.filter(pid=project.pid).acount(), 1)


class ProjectMembershipRouterTestCase(TestCase):

    async def _owned_project(self, subject="development"):
        project = await project_repository.create("owned-by-caller")
        await ProjectMember.objects.acreate(
            project=project, subject=subject, role=MembershipRole.Owner
        )
        return project

    async def test_owner_can_add_and_remove_members(self):
        project = await self._owned_project()
        resp = await client.post(f"/{project.pid}/members", json={
            "subject": "alice", "role": "viewer",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["role"], "viewer")
        resp = await client.get(f"/{project.pid}/members")
        self.assertEqual(resp.status_code, 200)
        subjects = {m["subject"] for m in resp.json()}
        self.assertIn("development", subjects)
        self.assertIn("alice", subjects)
        resp = await client.delete(f"/{project.pid}/members/alice")
        self.assertEqual(resp.status_code, 204)
        resp = await client.get(f"/{project.pid}/members")
        self.assertNotIn("alice", {m["subject"] for m in resp.json()})

    async def test_non_member_gets_404_for_project(self):
        project = await project_repository.create("stranger-project")
        resp = await client.get(f"/{project.pid}")
        self.assertEqual(resp.status_code, 404)
        resp = await client.get(f"/{project.pid}/members")
        self.assertEqual(resp.status_code, 404)

    async def test_last_owner_cannot_be_removed_or_demoted(self):
        project = await self._owned_project()
        await ProjectMember.objects.acreate(
            project=project, subject="alice", role=MembershipRole.Editor
        )
        resp = await client.delete(f"/{project.pid}/members/development")
        self.assertEqual(resp.status_code, 409)
        resp = await client.put(f"/{project.pid}/members/development", json={"role": "editor"})
        self.assertEqual(resp.status_code, 409)

    async def test_editor_cannot_manage_members(self):
        project = await project_repository.create("editor-project")
        await ProjectMember.objects.acreate(
            project=project, subject="development", role=MembershipRole.Editor
        )
        resp = await client.post(f"/{project.pid}/members", json={
            "subject": "bob", "role": "viewer",
        })
        self.assertEqual(resp.status_code, 403)

    async def test_invalid_role_is_422_not_500(self):
        project = await self._owned_project()
        resp = await client.post(f"/{project.pid}/members", json={
            "subject": "bob", "role": "superuser",
        })
        self.assertEqual(resp.status_code, 422)
        resp = await client.put(
            f"/{project.pid}/members/alice", json={"role": "superuser"}
        )
        self.assertEqual(resp.status_code, 422)

    async def test_memberless_projects_only_visible_to_admin(self):
        # A repository-created project with no members must not leak to another
        # user's list; the dev caller sees only their own projects.
        await project_repository.create("no-members")
        mine = await self._owned_project()
        resp = await client.get("")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual({p["pid"] for p in resp.json()}, {str(mine.pid)})


class ProjectComponentRouterTestCase(TestCase):
    async def test_get_aisystem_get_or_creates(self):
        project = await owned_project()
        response = await client.get(f"/{project.pid}/aisystem")
        self.assertEqual(200, response.status_code)
        body = response.data
        self.assertEqual(body["name"], f"{project.name} system")
        self.assertEqual(body["components"], [])

    async def test_create_endpoint_component_requires_existing_secret_reference(self):
        project = await owned_project()
        payload = {
            "name": "llm",
            "component_type": "endpoint",
            "protocol": "openai-chat",
            "adapter": "openai",
            "url": "http://example.com",
            "secret_key": "k",
        }
        response = await client.post(f"/{project.pid}/components", json=payload)
        self.assertEqual(400, response.status_code)

        await ProjectConfig.objects.acreate(
            project=project, name="Key", key="k",
            category=ProjectConfigCategory.SECRETS, encrypted_value="cipher",
        )
        response = await client.post(f"/{project.pid}/components", json=payload)
        self.assertEqual(200, response.status_code, response.text)
        body = response.data
        self.assertEqual(body["component_type"], "endpoint")
        self.assertEqual(body["secret_key"], "k")

    async def test_create_component_roles(self):
        from aisc_backend.models.ai_system import AIComponentRole
        project = await owned_project()

        # assessed (default) appears on the project's assessed AISystem
        payload = {
            "name": "assessed llm",
            "component_type": "endpoint",
            "protocol": "openai-chat",
            "adapter": "openai",
            "url": "https://assessed.example/v1",
        }
        resp = await client.post(f"/{project.pid}/components", json=payload)
        self.assertEqual(200, resp.status_code, resp.text)
        assessed = await AIComponent.objects.aget(pid=resp.json()["pid"])
        self.assertEqual(assessed.project_id, project.pk)
        self.assertEqual(resp.json()["roles"], ["assessed"])

        # tool-role endpoints (configurator/test tools/judges) are project-level
        for roles, name in ((["tool"], "cfg llm"), (["tool", "judge"], "judge llm")):
            resp = await client.post(
                f"/{project.pid}/components",
                json={
                    "name": name,
                    "roles": roles,
                    "preset": "llm",
                    "fields": {
                        "url": "https://llm.example/v1",
                        "model": "gpt-test",
                    },
                    "secret": "sk-secret",
                },
            )
            self.assertEqual(200, resp.status_code, resp.text)
            body = resp.json()
            self.assertEqual(body["component_type"], "endpoint")
            self.assertEqual(body["adapter"], "openai")
            self.assertEqual(body["protocol"], "openai-chat")
            self.assertEqual(body["preset"], "llm")
            self.assertEqual(body["url"], "https://llm.example/v1")
            self.assertEqual(body["adapter_config"]["model"], "gpt-test")
            self.assertTrue(body["has_secret"])
            self.assertEqual(body["roles"], sorted(roles))
            row = await AIComponent.objects.aget(pid=body["pid"])
            self.assertEqual(row.project_id, project.pk)
            self.assertIsNotNone(row.secret_key)
        # a component can carry both core roles and custom roles together
        stamp = await AIComponent.objects.aget(name="judge llm", project=project)
        await AIComponentRole.objects.acreate(
            component=assessed, role="generator", name="generator", description="",
        )
        self.assertEqual(
            sorted([r async for r in AIComponentRole.objects.filter(component=stamp).values_list("role", flat=True)]),
            ["judge", "tool"],
        )

        endpoints = (await client.get(f"/{project.pid}/endpoints")).json()
        # `assessed llm` also gained the helper role `generator` above, so it is
        # part of the tool family too (one component can be assessed and a tool).
        self.assertEqual(
            {e["name"] for e in endpoints}, {"assessed llm", "cfg llm", "judge llm"}
        )
        system_components = (await client.get(f"/{project.pid}/aisystem")).json()["components"]
        self.assertEqual([c["name"] for c in system_components], ["assessed llm"])

        # explicit openai payload (no preset) is accepted too
        resp = await client.post(
            f"/{project.pid}/components",
            json={
                "name": "explicit cfg",
                "roles": ["tool"],
                "component_type": "endpoint",
                "adapter": "openai",
                "protocol": "openai-chat",
                "url": "https://explicit.example/v1",
                "adapter_config": {"model": "m1"},
            },
        )
        self.assertEqual(200, resp.status_code, resp.text)
        self.assertEqual(resp.json()["preset"], "llm")

        # PATCH replaces the role set; custom roles are allowed
        from ninja.testing import TestAsyncClient
        from aisc_backend.routers.component import router as component_router
        component_client = TestAsyncClient(component_router)
        patched = await component_client.patch(
            f"/{assessed.pid}", json={"roles": ["assessed", "judge"]},
        )
        self.assertEqual(200, patched.status_code, patched.text)
        self.assertEqual(patched.json()["roles"], ["assessed", "judge"])
        cleared = await component_client.patch(f"/{assessed.pid}", json={"roles": []})
        self.assertEqual(200, cleared.status_code, cleared.text)
        self.assertEqual(cleared.json()["roles"], [])
        # restore so the aisystem assertion below stays meaningful
        await component_client.patch(f"/{assessed.pid}", json={"roles": ["assessed"]})

        # invalid role slugs and non-LLM endpoints with the tool role are refused
        before = await AIComponent.objects.filter(project=project).acount()
        bad_payloads = [
            {"name": "ds", "roles": ["tool"], "component_type": "dataset"},
            {
                "name": "wrong adapter",
                "roles": ["tool"],
                "component_type": "endpoint",
                "adapter": "rest",
                "protocol": "rest",
                "url": "https://x.example",
            },
            {
                "name": "wrong protocol",
                "roles": ["tool"],
                "component_type": "endpoint",
                "adapter": "openai",
                "protocol": "agent",
                "url": "https://x.example",
            },
            {
                "name": "no url",
                "roles": ["tool"],
                "component_type": "endpoint",
                "adapter": "openai",
                "protocol": "openai-chat",
                "url": "",
            },
            {"name": "bad role", "roles": [""], "component_type": "dataset"},
            {"name": "bad slug", "roles": ["Bad Role"], "component_type": "dataset"},
        ]
        for payload in bad_payloads:
            resp = await client.post(f"/{project.pid}/components", json=payload)
            self.assertEqual(resp.status_code, 400, payload)
        self.assertEqual(await AIComponent.objects.filter(project=project).acount(), before)

    async def test_helper_roles_form_the_tool_family(self):
        from aisc_backend.services import component_roles

        project = await owned_project()
        helper_roles = ("judge", "attacker", "grader", "embedder", "generator")
        for role in helper_roles:
            resp = await client.post(
                f"/{project.pid}/components",
                json={
                    "name": f"{role} llm",
                    "roles": [role],
                    "component_type": "endpoint",
                    "adapter": "openai",
                    "protocol": "openai-chat",
                    "url": "https://helper.example/v1",
                },
            )
            self.assertEqual(200, resp.status_code, f"{role}: {resp.text}")
            body = resp.json()
            self.assertEqual(body["roles"], [role])
            self.assertEqual(body["preset"], "llm")

        endpoints = (await client.get(f"/{project.pid}/endpoints")).json()
        self.assertEqual({e["name"] for e in endpoints}, {f"{r} llm" for r in helper_roles})
        for endpoint in endpoints:
            role = endpoint["name"].split()[0]
            self.assertEqual(endpoint["roles"], [role])

        # Helper-role components are still not part of the assessed system.
        system_components = (await client.get(f"/{project.pid}/aisystem")).json()["components"]
        self.assertEqual(system_components, [])

        # components_with_role(tool) includes the whole tool family.
        by_role = await component_roles.components_with_role(project, component_roles.ROLE_TOOL)
        self.assertEqual({c.name for c in by_role}, {f"{r} llm" for r in helper_roles})

        # Helper roles obey the same LLM-endpoint rule as generic `tool`.
        before = await AIComponent.objects.filter(project=project).acount()
        bad_payloads = [
            {"name": "ds", "roles": ["judge"], "component_type": "dataset"},
            {
                "name": "rest judge", "roles": ["attacker"],
                "component_type": "endpoint", "adapter": "rest",
                "protocol": "rest", "url": "https://x.example",
            },
            {
                "name": "no url", "roles": ["grader"],
                "component_type": "endpoint", "adapter": "openai",
                "protocol": "openai-chat", "url": "",
            },
        ]
        for payload in bad_payloads:
            resp = await client.post(f"/{project.pid}/components", json=payload)
            self.assertEqual(resp.status_code, 400, payload)
        self.assertEqual(await AIComponent.objects.filter(project=project).acount(), before)

    async def test_a_created_component_is_listed_in_the_aisystem(self):
        # Regression: the response schema aliased `components` to `get_components`
        # while the router returns a dict, so the list came back empty.
        project = await owned_project()
        await ProjectConfig.objects.acreate(
            project=project, name="Key", key="k",
            category=ProjectConfigCategory.SECRETS, encrypted_value="cipher",
        )
        payload = {
            "name": "litellm",
            "component_type": "endpoint",
            "protocol": "openai-chat",
            "adapter": "openai",
            "url": "http://example.com",
            "secret_key": "k",
        }
        created = await client.post(f"/{project.pid}/components", json=payload)
        self.assertEqual(200, created.status_code, created.text)

        response = await client.get(f"/{project.pid}/aisystem")
        self.assertEqual(200, response.status_code)
        names = [c["name"] for c in response.data["components"]]
        self.assertIn("litellm", names)

    async def test_list_models_from_a_url_and_key(self):
        project = await owned_project()
        with patch(
            "aisc_backend.routers.project.list_openai_models",
            return_value=["gpt-4o-mini", "gpt-4o"],
        ) as listing:
            response = await client.post(
                f"/{project.pid}/components/list-models",
                json={"url": "https://api.example.com/v1", "secret": "sk-x"},
            )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(response.data["models"], ["gpt-4o-mini", "gpt-4o"])
        self.assertIsNone(response.data["error"])
        listing.assert_called_once()

    async def test_list_models_without_a_key_reports_an_error(self):
        project = await owned_project()
        response = await client.post(
            f"/{project.pid}/components/list-models",
            json={"url": "https://api.example.com/v1"},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual(response.data["models"], [])
        self.assertIsNotNone(response.data["error"])

    async def test_list_models_from_a_static_adapter_needs_no_key(self):
        # A custom adapter declares its models in code; the form gets them back
        # with no key and no call out (ADR 0009).
        project = await owned_project()
        with patch(
            "aisc_backend.services.components.installed_adapters",
            return_value=[StaticEndpointAdapter],
        ):
            response = await client.post(
                f"/{project.pid}/components/list-models",
                json={"url": "https://bespoke.example.com", "adapter": "static-test"},
            )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(response.data["models"], ["alpha", "beta"])
        self.assertIsNone(response.data["error"])

    async def test_list_models_with_an_unknown_adapter_reports_an_error(self):
        project = await owned_project()
        with patch(
            "aisc_backend.services.components.installed_adapters",
            return_value=[],
        ):
            response = await client.post(
                f"/{project.pid}/components/list-models",
                json={"url": "https://bespoke.example.com", "adapter": "nope"},
            )
        self.assertEqual(200, response.status_code)
        self.assertEqual(response.data["models"], [])
        self.assertIsNotNone(response.data["error"])

    async def test_list_models_delegates_a_worker_adapter(self):
        # A bespoke adapter whose list_models does work is listed on the worker.
        project = await owned_project()
        with patch(
            "aisc_backend.services.components.installed_adapters",
            return_value=[WorkerEndpointAdapter],
        ), patch(
            "aisc_backend.services.model_listing.start_listing",
            new=AsyncMock(return_value={"status": "ready", "models": ["dom-a", "dom-b"], "error": None, "job_id": None}),
        ) as worker:
            response = await client.post(
                f"/{project.pid}/components/list-models",
                json={"url": "https://bespoke.example.com", "adapter": "worker-test"},
            )
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(response.json()["models"], ["dom-a", "dom-b"])
        self.assertIsNone(response.json()["error"])
        worker.assert_awaited_once()
        # The fallback is the adapter's declared models, used only on failure.
        self.assertEqual(worker.await_args.kwargs["fallback_models"], ["declared"])

    async def test_list_models_cold_returns_a_warming_handle(self):
        # A cold build returns immediately (202 + job id), not a blocked request.
        project = await owned_project()
        with patch(
            "aisc_backend.services.components.installed_adapters",
            return_value=[WorkerEndpointAdapter],
        ), patch(
            "aisc_backend.services.model_listing.start_listing",
            new=AsyncMock(return_value={"status": "warming", "models": [], "error": None, "job_id": "job-1"}),
        ):
            response = await client.post(
                f"/{project.pid}/components/list-models",
                json={"url": "https://bespoke.example.com", "adapter": "worker-test"},
            )
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual(response.json()["status"], "warming")
        self.assertEqual(response.json()["job_id"], "job-1")

    async def test_list_models_status_route(self):
        project = await owned_project()
        with patch(
            "aisc_backend.services.model_listing.listing_status",
            new=AsyncMock(return_value={"status": "ready", "models": ["a"], "error": None, "job_id": "j"}),
        ):
            response = await client.get(
                f"/{project.pid}/components/list-models/status?job_id=j"
            )
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(response.json()["models"], ["a"])

    async def test_list_models_passes_the_refresh_flag_through(self):
        project = await owned_project()
        with patch(
            "aisc_backend.services.components.installed_adapters",
            return_value=[WorkerEndpointAdapter],
        ), patch(
            "aisc_backend.services.model_listing.start_listing",
            new=AsyncMock(return_value={"status": "ready", "models": ["fresh"], "error": None, "job_id": None}),
        ) as worker:
            await client.post(
                f"/{project.pid}/components/list-models",
                json={"url": "https://bespoke.example.com", "adapter": "worker-test", "refresh": True},
            )
        self.assertTrue(worker.await_args.kwargs["refresh"])

    async def test_datashape_merge_overlays_feature_edits(self):
        derived = {
            "version": 1,
            "source_dataset_pid": "00000000-0000-0000-0000-000000000001",
            "source_format": "csv",
            "derived_at": "2026-01-01T00:00:00Z",
            "row_count": 5,
            "features": [
                {"name": "a", "dtype": "int64", "semantic_type": "numeric", "role": "feature", "null_count": 0, "unique_count": 3, "samples": [1, 2, 3]},
                {"name": "b", "dtype": "object", "semantic_type": "categorical", "role": "feature", "null_count": 0, "unique_count": 2},
            ],
        }
        merged = merge_datashape_edits(derived, {"features": [
            {"name": "a", "semantic_type": "categorical", "role": "target"},
        ]})
        self.assertEqual(merged["source_dataset_pid"], derived["source_dataset_pid"])
        self.assertEqual(merged["row_count"], 5)
        a = next(f for f in merged["features"] if f["name"] == "a")
        b = next(f for f in merged["features"] if f["name"] == "b")
        self.assertEqual(a["semantic_type"], "categorical")
        self.assertEqual(a["role"], "target")
        self.assertEqual(a["dtype"], "int64")  # a derived field the edit did not touch
        self.assertEqual(a["samples"], [1, 2, 3])  # a read-only sample, kept on edit
        self.assertEqual(b["semantic_type"], "categorical")  # unedited feature unchanged

    async def test_create_datashape_stores_a_complete_document(self):
        project = await owned_project()
        system = await AISystem.objects.acreate(project=project, name="sys", description="")
        dataset = await AIComponent.objects.acreate(
            name="ds", component_type=AIComponentType.DATASET, project=project,
        )
        full = {
            "version": 1,
            "source_dataset_pid": str(dataset.pid),
            "source_format": "csv",
            "derived_at": "2026-01-01T00:00:00Z",
            "row_count": 4,
            "features": [
                {"name": "a", "dtype": "int64", "semantic_type": "numeric", "role": "feature", "null_count": 0, "unique_count": 3},
            ],
        }
        with patch("aisc_backend.routers.project.derive_datashape", return_value=full):
            response = await client.post(f"/{project.pid}/components", json={
                "name": "shape",
                "component_type": "datashape",
                "source_dataset_pid": str(dataset.pid),
                "json_value": {"features": [{"name": "a", "semantic_type": "categorical"}]},
            })
        self.assertEqual(200, response.status_code, response.text)
        json_value = response.data["json_value"]
        for key in ("version", "source_dataset_pid", "source_format", "derived_at", "row_count", "features"):
            self.assertIn(key, json_value)
        self.assertEqual(json_value["features"][0]["semantic_type"], "categorical")

    async def test_create_endpoint_component_stores_a_typed_secret(self):
        project = await owned_project()
        payload = {
            "name": "llm",
            "component_type": "endpoint",
            "protocol": "openai-chat",
            "adapter": "openai",
            "url": "http://example.com",
            "secret": "sk-typed",
        }
        response = await client.post(f"/{project.pid}/components", json=payload)
        self.assertEqual(200, response.status_code, response.text)
        self.assertTrue(response.data["has_secret"])
        # the key value is never read back
        self.assertNotIn("sk-typed", response.text)

    async def test_evaluation_inputs_template_empty_and_prefilled(self):
        project = await owned_project()

        response = await client.get(f"/{project.pid}/evaluation-inputs-template")
        self.assertEqual(200, response.status_code)
        self.assertEqual(response.data, {})

        dataset = await AIComponent.objects.acreate(
            name="ds", description="", data="ds.csv",
            component_type=AIComponentType.DATASET, project=project,
        )
        plugin = await Plugin.objects.acreate(
            name="DemoPlugin", display_name="Demo", package_name="demo-pkg",
            version="0.1.0", project=project,
        )
        plugin_config = await PluginConfig.objects.acreate(plugin=plugin, config={})
        evaluation = await Evaluation.objects.acreate(status=EvaluationStatus.Pending, project=project, task=None)
        evaluation_plugin = await EvaluationPlugin.objects.acreate(evaluation=evaluation, plugin_config=plugin_config)
        await evaluation_plugin.evaluation_inputs.acreate(name="ds", component=dataset, value={})

        response = await client.get(f"/{project.pid}/evaluation-inputs-template")
        self.assertEqual(200, response.status_code, response.text)
        entries = response.data["DemoPlugin"]["ds"]
        self.assertEqual(entries["component_pid"], str(dataset.pid))
