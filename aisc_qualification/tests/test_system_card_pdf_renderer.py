"""The pilot's AI-card PDF payload helpers and renderer, ported in-process."""
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase as UnitTestCase

from weasyprint.urls import URLFetcherResponse

from aisc_qualification.services.system_card_payload import (
    card_file_name,
    card_place,
    card_version_short,
    file_slug,
    is_vair_term,
    release_label,
    system_card_payload,
    vair_label,
    version_label,
)
from aisc_qualification.system_card_renderer import (
    SystemCard,
    SystemCardRenderer,
    TemplateEngine,
    restricted_url_fetcher,
)

TEMPLATES = (
    Path(__file__).resolve().parents[1] / "system_card_renderer" / "templates"
)
RENDERER = SystemCardRenderer(TemplateEngine(TEMPLATES))

NODE = {"id": "system", "label": "Noa", "cls": "AISystem"}


def facts() -> dict:
    return {
        "id": "q-noa",
        "systemName": "Noa",
        "systemVersion": "v0.1.0",
        "company": "Luxembourg Institute of Science and Technology (LIST)",
        "description": "A conversational assistant on a web page.",
        "targetUseCase": "Referral to social services.",
        "targetUsers": "Residents of Luxembourg.",
        "targetSystemTags": [
            "NaturalLanguageGeneration",
            "QuestionAnswering",
            "NotARealCapability",
        ],
        "sectorTags": ["PublicService", "NotADomain"],
    }


def ontology() -> dict:
    return {
        "system": NODE,
        "rows": [
            {
                "property": "hasPurpose",
                "label": "Purpose",
                "citation": "Art 3(12); Annex IV 1(a)",
                "nodes": [
                    {
                        "id": "purpose",
                        "label": "Referral to social services",
                        "cls": "Purpose",
                        "vair": "ProducingRecommendation",
                        "provenance": "form",
                        "termExpected": True,
                    }
                ],
            }
        ],
        "chains": [
            {
                "citation": "Art 9(2); Annex IV 5",
                "risk": {
                    "id": "risk0",
                    "label": "Wrong service recommended",
                    "cls": "Risk",
                    "termExpected": False,
                },
                "source": {
                    "id": "risk0_source",
                    "label": "The model misreads the need",
                    "cls": "RiskSource",
                    "vair": "ErroneousInputData",
                },
                "consequence": {
                    "id": "risk0_consequence",
                    "label": "Person does not get help",
                    "cls": "Consequence",
                    "vair": "DegradedAccuracy",
                },
                "stakeholder": {
                    "id": "subject",
                    "label": "Vulnerable person",
                    "cls": "AISubject",
                    "vair": "VulnerablePerson",
                },
                "areas": [
                    {
                        "id": "area_right",
                        "label": "Right To Non-discrimination",
                        "cls": "AreaOfImpact",
                        "vair": "RightToNondiscrimination",
                    }
                ],
            }
        ],
        "counts": {"nodes": 41, "triples": 314, "risks": 4},
        "coverage": {
            "annex": {"covered": 14, "total": 14, "points": []},
            "forms": [],
            "summary": "Annex IV coverage: 14 of 14 points.",
        },
        "additionalDocumentation": [],
    }


def render_html(payload: dict) -> str:
    return RENDERER.render_html(SystemCard(**payload))


class SystemCardPayloadTest(UnitTestCase):

    def test_payload_matches_the_pilot_shape(self):
        now = datetime(2026, 12, 17, 14, 3, tzinfo=timezone.utc)
        place = card_place(
            type("V", (), {"number": 1, "revision": 1, "name": "Noa", "version": "v0.1.0"})(),
            latest_revision=1,
        )
        payload = system_card_payload(facts(), ontology(), now=now, place=place)
        self.assertEqual(payload["card_version"], 1)
        self.assertEqual(payload["card_revision"], 1)
        self.assertFalse(payload["superseded"])
        self.assertIsNone(payload["amend_reason"])
        self.assertIsNone(payload["amend_requested_by"])
        self.assertEqual(payload["system_name"], "Noa")
        self.assertEqual(payload["system_version"], "v0.1.0")
        self.assertEqual(
            payload["provider"],
            "Luxembourg Institute of Science and Technology (LIST)",
        )
        self.assertEqual(payload["description"], "A conversational assistant on a web page.")
        self.assertEqual(payload["target_use_case"], "Referral to social services.")
        self.assertEqual(payload["target_users"], "Residents of Luxembourg.")
        self.assertEqual(payload["generated_at"], "2026-12-17 14:03 UTC")
        self.assertEqual(payload["qualification_id"], "q-noa")
        self.assertEqual(
            payload["classification"],
            {
                "target_systems": [
                    {"subcategory": "Natural Language Generation"},
                    {"subcategory": "Question Answering"},
                ],
                "sectors": ["Public Service"],
            },
        )
        self.assertEqual(payload["ontology"], ontology())
        no_ont = system_card_payload(facts(), None, now=now)
        self.assertNotIn("ontology", no_ont)
        self.assertNotIn("card_version", no_ont)

    def test_superseded_revision_and_amendment_place(self):
        v = type("V", (), {"number": 2, "revision": 1, "name": "Noa", "version": ""})()
        self.assertTrue(card_place(v, latest_revision=2)["superseded"])
        payload = system_card_payload(
            facts(),
            ontology(),
            place={
                "version": 1,
                "revision": 2,
                "superseded": False,
                "amend_reason": "Provider name was wrong",
                "amend_requested_by": "Eindhoven",
            },
        )
        self.assertEqual(payload["card_version"], 1)
        self.assertEqual(payload["card_revision"], 2)

    def test_filename_helpers_match_the_pilot(self):
        self.assertEqual(
            card_file_name(facts(), "ai_card.pdf", {"version": 1, "revision": 1}),
            "noa_v0.1.0_v1_ai_card.pdf",
        )
        self.assertEqual(
            card_file_name(facts(), "ai_card.pdf", {"version": 1, "revision": 2}),
            "noa_v0.1.0_v1.2_ai_card.pdf",
        )
        self.assertEqual(
            card_file_name(facts(), "ai_card.pdf"),
            "noa_v0.1.0_ai_card.pdf",
        )
        self.assertEqual(
            card_file_name(
                {"systemName": "  My System! ", "systemVersion": "2.0"},
                "ai_card.pdf",
                {"version": 2, "revision": 1},
            ),
            "my_system_v2.0_v2_ai_card.pdf",
        )
        self.assertEqual(file_slug("  Acme Retail Technologies! "), "acme_retail_technologies")
        self.assertEqual(version_label("v1.2.0"), "v1.2.0")
        self.assertEqual(version_label("1.2.0"), "v1.2.0")
        self.assertEqual(release_label("v2.4.0"), "System release 2.4.0")
        self.assertEqual(card_version_short(1, 1), "v1")
        self.assertEqual(card_version_short(1, 2), "v1.2")
        self.assertTrue(is_vair_term("AICapability", "QuestionAnswering"))
        self.assertFalse(is_vair_term("Purpose", "Police"))
        self.assertEqual(vair_label("AICapability", "QuestionAnswering"), "Question Answering")
        self.assertEqual(vair_label("Purpose", "UnknownTerm"), "UnknownTerm")


class SystemCardRendererTest(UnitTestCase):

    def test_template_renders_the_pilot_sections(self):
        payload = system_card_payload(
            facts(),
            ontology(),
            now=datetime(2026, 12, 17, 14, 3, tzinfo=timezone.utc),
            place={"version": 1, "revision": 1, "superseded": False},
        )
        html = render_html(payload)
        for text in (
            "AI Card",
            "Version 1",
            "Noa",
            "Luxembourg Institute of Science and Technology (LIST)",
            "System release 0.1.0",
            "generated 2026-12-17 14:03 UTC",
            "<th>Provider</th>",
            "<th>System release</th>",
            "<th>Capabilities</th>",
            "<th>Application domains</th>",
            "Natural Language Generation",
            "Public Service",
            "1 · Overview",
            "<dt>Description</dt>",
            "<dt>Target use case</dt>",
            "<dt>Target users</dt>",
            "<h2>AI card</h2>",
            "Annex IV coverage: 14 of 14 points.",
            "This card holds 41 items and",
            "4 risks.",
            "Identification and use",
            "Risk identification",
            "Risk 1 of 1",
            "Right To Non-discrimination",
            "2 · Open issues / gaps",
            "No open issues recorded by the evaluator.",
            "Qualification ID:",
            "q-noa",
        ):
            self.assertIn(text, html)
        # The release drops the provider's leading v; AI card version keeps its own format.
        self.assertNotIn("System release v0.1.0", html)
        self.assertNotIn("triples", html.lower())

    def test_version_revision_superseded_and_ai_draft_marks(self):
        payload = system_card_payload(
            facts(),
            ontology(),
            place={
                "version": 1,
                "revision": 2,
                "superseded": False,
                "amend_reason": "Provider name was wrong",
                "amend_requested_by": "Eindhoven",
            },
        )
        html = render_html(payload)
        self.assertIn("Version 1, revision 2", html)
        self.assertIn("Corrected: Provider name was wrong. Requested by Eindhoven.", html)
        payload["superseded"] = True
        self.assertIn("Superseded:", render_html(payload))

        payload = system_card_payload(facts(), ontology())
        payload["ontology"]["rows"].append(
            {
                "property": "usesTechnique",
                "label": "Techniques",
                "citation": "Annex IV(2)(a)",
                "nodes": [
                    {
                        "id": "technique0",
                        "label": "Quantum annealing solver",
                        "cls": "AITechnique",
                        "provenance": "extracted",
                        "derivedFrom": "Annex IV(2)(a)",
                        "flags": ["ungrounded"],
                        "flagNotes": [
                            {"why": "The answer names no such solver.", "quote": "gradient-boosted tree"}
                        ],
                    }
                ],
            }
        )
        payload["ontology"]["counts"]["flagged"] = 1
        html = render_html(payload)
        self.assertIn("AI draft", html)
        self.assertIn("Annex IV(2)(a)", html)
        self.assertIn("ungrounded", html)
        self.assertIn("The answer names no such solver.", html)
        self.assertIn("1 item(s) flagged", html)

    def test_template_escapes_card_text_and_restricts_fetching(self):
        payload = system_card_payload(facts(), ontology())
        payload["description"] = '<img src="http://169.254.169.254/latest/meta-data/">'
        payload["ontology"]["additionalDocumentation"] = [
            {
                "form": "Policy <b>bold</b>",
                "entries": [
                    {
                        "key": "q1",
                        "question": "Q <script>alert(1)</script>?",
                        "citation": '<a rel="attachment" href="file:///etc/passwd">x</a>',
                        "answer": "Yes.",
                    }
                ],
            }
        ]
        html = render_html(payload)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("Policy &lt;b&gt;bold&lt;/b&gt;", html)
        self.assertIn('<link rel="stylesheet" href="styles.css" />', html)

        fetch = restricted_url_fetcher(TEMPLATES)
        with self.assertRaises(ValueError):
            fetch("file:///etc/passwd")
        with self.assertRaises(ValueError):
            fetch("https://example.com/x.css")
        result = fetch((TEMPLATES / "styles.css").as_uri())
        try:
            body = result.read()
        finally:
            result.close()
        self.assertEqual(body, (TEMPLATES / "styles.css").read_bytes())
        result = fetch("data:text/plain;base64,aGk=")
        try:
            self.assertEqual(result.read(), b"hi")
        finally:
            result.close()

    def test_renderer_produces_pdf_bytes(self):
        payload = system_card_payload(facts(), ontology())
        pdf = RENDERER.render_pdf(SystemCard(**payload))
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertGreater(len(pdf), 1000)
