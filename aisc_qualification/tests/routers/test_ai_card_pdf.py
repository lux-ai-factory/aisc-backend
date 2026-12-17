"""The AI-card PDF endpoint: the saved card rendered by the ported pilot renderer."""
import io

from django.test import TestCase
from ninja.testing import TestAsyncClient
from pypdf import PdfReader

from aisc_backend.models.project import Project
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_qualification.models import Questionnaire
from aisc_qualification.routers.qualification import router as qualification_router

client = TestAsyncClient(qualification_router)

ANSWERS = {
    "systemName": "ShelfScan Vision",
    "systemVersion": "v2.4.0",
    "company": "Acme Retail Technologies",
    "systemType": "NarrowAI",
    "purpose": "ProducingRecommendation",
    "q:annex-1:1a": "A vision system that checks shelves.",
    "__blocks": {
        "profile": {
            "description": "Checks shelf stock from photos.",
            "targetUseCase": "Retail shelf monitoring.",
            "targetUsers": "Store staff.",
            "intendedDeployers": "Retail chains in the EU.",
        },
        "tags": {
            "targetSystem": ["QuestionAnswering"],
            "sector": ["PrivateService"],
        },
        "components": [
            {
                "key": "c1",
                "name": "Vision model",
                "type": "llm",
                "provider": "third_party",
                "providerName": "Acme Vision",
                "role": "Classifies shelf photos.",
            },
            {
                "key": "c2",
                "name": "Policy guardrails",
                "type": "other",
                "provider": "in_house",
                "providerName": "",
                "role": "Checks outputs.",
            },
        ],
        "risks": [
            {
                "risk": "A missing item is not detected",
                "source": "The photo is blurry",
                "sourceTerm": "ErroneousInputData",
                "vulnerability": "No blur check before scoring",
                "consequence": "Stock is not replenished",
                "consequenceTerm": "DegradedAccuracy",
                "impactTerm": "UnfavourableTreatment",
                "affected": "VulnerablePerson",
                "impactAreas": ["RightToNondiscrimination"],
            }
        ],
    },
}


async def _project(name="pdf-project"):
    project = await Project.objects.acreate(name=name, description="", status="Ready")
    await ProjectMember.objects.acreate(project=project, subject="development", role=MembershipRole.Owner)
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
                    "annexPoint": "1a",
                    "required": True,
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
    completed = await client.post(
        f"/{project.pid}/qualification/{draft.json()['pid']}/complete"
    )
    assert completed.status_code == 200, completed.text
    return questionnaire, completed.json()


def _pdf_text(content: bytes) -> str:
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


class AiCardPdfTest(TestCase):

    async def test_a_saved_card_renders_the_pilot_pdf_with_the_pilot_filename(self):
        project = await _project("pdf-download")
        _questionnaire, qualification = await _completed(project)
        self.assertEqual(qualification["system_card"]["provider"], "backend-ontology")
        self.assertIn("view", qualification["system_card"])

        resp = await client.get(
            f"/{project.pid}/qualification/{qualification['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertEqual(
            resp["Content-Disposition"],
            'inline; filename="shelfscan_vision_v2.4.0_v1_ai_card.pdf"',
        )
        self.assertEqual(resp["Cache-Control"], "no-store")
        content = resp.content
        self.assertTrue(content.startswith(b"%PDF-"))
        self.assertGreater(len(content), 1000)

        text = _pdf_text(content)
        for expected in (
            "AI CARD · VERSION 1",
            "ShelfScan Vision",
            "Acme Retail Technologies",
            "System release 2.4.0",
            "PROVIDER",
            "SYSTEM RELEASE",
            "CAPABILITIES",
            "APPLICATION",
            "DOMAINS",
            "1 · Overview",
            "DESCRIPTION",
            "TARGET USE CASE",
            "TARGET USERS",
            "AI card",
            "Annex IV coverage: 1 of 14 points.",
            "This card holds",
            "Identification and use",
            "Risk identification",
            "RISK 1 OF 1",
            "A missing item is not detected",
            "2 · Open issues / gaps",
            "No open issues recorded by the evaluator.",
            "Qualification ID:",
            "Page 1 of",
        ):
            self.assertIn(expected, text)
        compact = "".join(text.split())
        self.assertIn(str(qualification["pid"]), compact)

    async def test_a_correction_uses_the_revision_in_the_filename_and_card(self):
        project = await _project("pdf-correction")
        _questionnaire, qualification = await _completed(project)
        draft = await client.post(
            f"/{project.pid}/qualification",
            json={"questionnaire_id": qualification["questionnaire_id"], "answers": ANSWERS},
        )
        corrected = await client.post(
            f"/{project.pid}/qualification/{draft.json()['pid']}/complete?change=correction"
        )
        self.assertEqual(corrected.status_code, 200, corrected.text)
        resp = await client.get(
            f"/{project.pid}/qualification/{corrected.json()['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp["Content-Disposition"],
            'inline; filename="shelfscan_vision_v2.4.0_v1.2_ai_card.pdf"',
        )
        text = _pdf_text(resp.content)
        self.assertIn("VERSION 1, REVISION 2", text.upper())

    async def test_a_card_without_a_view_returns_the_pilot_error(self):
        import unittest.mock as mock

        project = await _project("pdf-fallback")
        questionnaire = await Questionnaire.objects.acreate(
            project=project, name="Annex IV default", definition={"questions": []}
        )
        draft = await client.post(
            f"/{project.pid}/qualification",
            json={"questionnaire_id": str(questionnaire.pid), "answers": ANSWERS},
        )
        with mock.patch(
            "aisc_qualification.services.qualification_service.build_card",
            new=mock.AsyncMock(
                return_value={"provider": "backend-fallback", "nodes": 0, "triples": 0}
            ),
        ):
            completed = await client.post(
                f"/{project.pid}/qualification/{draft.json()['pid']}/complete"
            )
        self.assertEqual(completed.status_code, 200, completed.text)
        resp = await client.get(
            f"/{project.pid}/qualification/{completed.json()['pid']}/ai-card.pdf"
        )
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["detail"], "The ontology service is not available.")

    async def test_a_viewer_can_read_the_pdf_and_a_stranger_gets_404(self):
        project = await _project("pdf-viewer")
        _questionnaire, qualification = await _completed(project)
        await ProjectMember.objects.filter(
            project=project, subject="development"
        ).aupdate(role=MembershipRole.Viewer)
        resp = await client.get(
            f"/{project.pid}/qualification/{qualification['pid']}/ai-card.pdf"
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
