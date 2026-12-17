"""The saved AI card + answers as a PDF, drawn by the one report renderer."""
import unittest.mock as mock

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models.project import Project
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_qualification.models import Questionnaire
from aisc_qualification.routers import qualification as qualification_module
from aisc_qualification.routers.qualification import router as qualification_router

client = TestAsyncClient(qualification_router)

ANSWERS = {
    "systemName": "ShelfScan Vision",
    "systemVersion": "2.4.0",
    "company": "Acme Retail Technologies",
    "systemType": "NarrowAI",
    "purpose": "ProducingRecommendation",
    "q:annex-1:1a": "A vision system that checks shelves.",
    "__blocks": {
        "profile": {"description": "Checks shelf stock from photos."},
        "tags": {"targetSystem": ["ComputerVision"], "sector": ["Retail"]},
        "components": [
            {
                "key": "c1",
                "name": "Vision model",
                "type": "llm",
                "provider": "third_party",
                "providerName": "Acme Vision",
                "role": "Classifies shelf photos.",
            }
        ],
        "risks": [
            {
                "risk": "A missing item is not detected",
                "source": "The photo is blurry",
                "sourceTerm": "InaccurateRecommendation",
                "consequence": "Stock is not replenished",
                "consequenceTerm": "Bias",
                "impactTerm": "UnfavourableTreatment",
                "affected": "Consumer",
                "impactAreas": ["RightToNondiscrimination"],
            }
        ],
    },
}


async def _project(name="pdf-project", role=MembershipRole.Owner):
    project = await Project.objects.acreate(name=name, description="", status="Ready")
    await ProjectMember.objects.acreate(project=project, subject="development", role=role)
    return project


async def _completed(project, answers=ANSWERS):
    questionnaire = await Questionnaire.objects.acreate(
        project=project,
        name="Annex IV default",
        definition={
            "questions": [
                {
                    "field": "q:annex-1:1a",
                    "text": "What does the system do?",
                    "citation": "Annex IV(1)(a)",
                }
            ]
        },
    )
    draft = await client.post(
        f"/{project.pid}/qualification",
        json={
            "questionnaire_id": str(questionnaire.pid),
            "answers": answers,
            "questionnaire_version": 1,
        },
    )
    assert draft.status_code == 200, draft.text
    with mock.patch(
        "aisc_qualification.services.qualification_service.build_card",
        new=mock.AsyncMock(return_value={"provider": "test", "nodes": 2, "triples": 3}),
    ):
        completed = await client.post(
            f"/{project.pid}/qualification/{draft.json()['pid']}/complete"
        )
    assert completed.status_code == 200, completed.text
    return questionnaire, completed.json()


class AiCardPdfTest(TestCase):

    async def test_a_saved_card_renders_a_pdf_with_a_filename(self):
        project = await _project("pdf-download")
        _questionnaire, qualification = await _completed(project)

        resp = await client.get(
            f"/{project.pid}/qualification/{qualification['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertIn('filename="ai-card-v1.pdf"', resp["Content-Disposition"])
        content = resp.content
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertGreater(len(content), 1000)

    async def test_the_pdf_reuses_the_report_renderer_with_the_saved_answers(self):
        project = await _project("pdf-snapshot")
        _questionnaire, qualification = await _completed(project)

        with mock.patch.object(
            qualification_module.report_render,
            "render_document",
            new=mock.AsyncMock(return_value=(b"%PDF-mock", "application/pdf")),
        ) as render:
            resp = await client.get(
                f"/{project.pid}/qualification/{qualification['pid']}/ai-card.pdf"
            )
        self.assertEqual(resp.status_code, 200)
        render.assert_awaited_once()
        snapshot, fmt = render.await_args.args
        self.assertEqual(fmt, "pdf")
        self.assertEqual(snapshot["system"]["name"], "ShelfScan Vision")
        self.assertEqual(snapshot["system"]["version"]["number"], 1)
        self.assertEqual(snapshot["system"]["version"]["revision"], 1)
        blocks = snapshot["blocks"]
        details = next(b for b in blocks if b["instance_id"] == "details")
        answers = next(b for b in blocks if b["instance_id"] == "answers")
        self.assertIn("System: ShelfScan Vision", details["options"]["text"])
        self.assertIn("Questionnaire: Annex IV default v1", details["options"]["text"])
        text = answers["options"]["text"]
        self.assertIn("What does the system do?: A vision system that checks shelves.", text)
        self.assertIn("Description: Checks shelf stock from photos.", text)
        self.assertIn("Capabilities: ComputerVision", text)
        self.assertIn("Component 1: Vision model", text)
        self.assertIn("Risk 1:", text)
        self.assertIn("What could go wrong: A missing item is not detected", text)

    async def test_a_correction_uses_the_revision_in_the_pdf_filename(self):
        project = await _project("pdf-correction")
        _questionnaire, qualification = await _completed(project)
        draft = await client.post(
            f"/{project.pid}/qualification",
            json={"questionnaire_id": qualification["questionnaire_id"], "answers": ANSWERS},
        )
        with mock.patch(
            "aisc_qualification.services.qualification_service.build_card",
            new=mock.AsyncMock(return_value={"provider": "test"}),
        ):
            corrected = await client.post(
                f"/{project.pid}/qualification/{draft.json()['pid']}/complete"
                "?change=correction"
            )
        self.assertEqual(corrected.status_code, 200, corrected.text)
        resp = await client.get(
            f"/{project.pid}/qualification/{corrected.json()['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn('filename="ai-card-v1-r2.pdf"', resp["Content-Disposition"])

    async def test_a_viewer_can_read_the_pdf_and_a_stranger_gets_404(self):
        viewer_project = await _project("pdf-viewer")
        _questionnaire, qualification = await _completed(viewer_project)
        await ProjectMember.objects.filter(
            project=viewer_project, subject="development"
        ).aupdate(role=MembershipRole.Viewer)
        resp = await client.get(
            f"/{viewer_project.pid}/qualification/{qualification['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 200)

        stranger = await Project.objects.acreate(
            name="pdf-stranger", description="", status="Ready"
        )
        resp = await client.get(
            f"/{stranger.pid}/qualification/{qualification['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 404)

    async def test_an_unknown_qualification_gets_404(self):
        project = await _project("pdf-missing")
        resp = await client.get(
            f"/{project.pid}/qualification/00000000-0000-0000-0000-000000000000/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 404)
