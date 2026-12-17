"""The ported AIRO/VAIR ontology builder wired into card building (ADR 0022)."""
import hashlib
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase as UnitTestCase, mock

from rdflib import Graph, RDF, RDFS, OWL, URIRef

from aisc_qualification.ontology import (
    AIRO,
    MODEL_TERMS,
    QUAL,
    build_graph,
    build_view,
    graph_digest,
    is_term_for,
    validate,
    vocabularies,
)
from aisc_qualification.ontology.airo_min.schema import CLASSES, PROPERTIES, SUBCLASS_EDGES
from aisc_qualification.services import qualification_service

ONTOLOGY_DIR = Path(__file__).resolve().parents[1] / "ontology"
VAIR = "https://w3id.org/vair#"


def _a(name: str) -> URIRef:
    return URIRef(AIRO + name)


def saved_answers() -> dict:
    return {
        "systemName": "ShelfScan Vision",
        "systemVersion": "2.4.0",
        "company": "Acme Retail Technologies",
        "systemType": "NarrowAI",
        "purpose": "ProducingRecommendation",
        "providerTerm": "",
        "deployerTerm": "",
        "q:annex-1:1a": "First release of the shelf-checking system.",
        "q:annex-2:2a": "Uses a hosted language model for explanations.",
        "__blocks": {
            "profile": {
                "description": "Checks shelf stock from photos.",
                "targetUseCase": "Retail shelf monitoring.",
                "targetUsers": "Store staff.",
                "intendedDeployers": "Retail chains in the EU.",
            },
            "tags": {
                "targetSystem": ["NaturalLanguageGeneration", "QuestionAnswering"],
                "sector": ["PrivateService"],
                "marketForm": ["Software", "Service"],
                "locality": ["Workplace"],
            },
            "components": [
                {
                    "key": "c-model",
                    "name": "Scoring model",
                    "role": "Scores shelf photos.",
                    "type": "DecisionTree",
                    "provider": "in_house",
                    "providerName": "",
                },
                {
                    "key": "c-llm",
                    "name": "Hosted LLM",
                    "role": "Explains a result.",
                    "type": "llm",
                    "provider": "third_party",
                    "providerName": "OpenAI",
                },
                {
                    "key": "c-data",
                    "name": "Training data",
                    "role": "Past shelf outcomes.",
                    "type": "training_data",
                    "provider": "in_house",
                    "providerName": "",
                },
            ],
            "risks": [
                {
                    "risk": "A missing item is not detected",
                    "source": "The shelf photo is blurry",
                    "sourceTerm": "ErroneousInputData",
                    "vulnerability": "No blur check before scoring",
                    "consequence": "Stock is not replenished",
                    "consequenceTerm": "DegradedAccuracy",
                    "impactTerm": "UnfavourableTreatment",
                    "affected": "VulnerablePerson",
                    "impactAreas": ["RightToNondiscrimination", "Safety"],
                }
            ],
        },
    }


def questionnaire_definition() -> dict:
    return {
        "blocks": ["description"],
        "questions": [
            {
                "field": "q:annex-1:1a",
                "text": "What changed in this version?",
                "citation": "Annex IV(1)(a)",
                "annexPoint": "1a",
                "required": True,
            },
            {
                "field": "q:annex-2:2a",
                "text": "How was the system built?",
                "citation": "Annex IV(2)(a)",
                "annexPoint": "2a",
                "required": True,
            },
        ],
    }


class VendoredOntologyTest(UnitTestCase):
    """The port keeps the vendored definitions and the schema exact."""

    def test_the_vendored_files_are_unmodified(self):
        for name, digest in (
            ("airo.ttl", "6274d2d8711e046cf38f1b5b2980188094d4aa87b5af79804005a06468fd8469"),
            ("vair.ttl", "6b42323726e7a82a5c4782a6d9398fc44db21bd4e0ca9fd4807558190c173605"),
        ):
            self.assertEqual(
                hashlib.sha256((ONTOLOGY_DIR / "airo" / name).read_bytes()).hexdigest(),
                digest,
            )

    def test_the_schema_is_the_airo_figure_3_subset(self):
        self.assertEqual(len(CLASSES), 21)
        self.assertEqual(len(PROPERTIES), 22)
        self.assertEqual(len(SUBCLASS_EDGES), 9)
        self.assertNotIn("RiskControl", CLASSES)
        self.assertNotIn("AIProvider", CLASSES)
        graph = Graph().parse(ONTOLOGY_DIR / "airo" / "airo.ttl", format="turtle")
        for cls in CLASSES:
            self.assertIn((_a(cls), RDF.type, OWL.Class), graph, cls)
        for child, parent in SUBCLASS_EDGES:
            self.assertIn((_a(child), RDFS.subClassOf, _a(parent)), graph)

    def test_vocabularies_are_read_from_vair(self):
        vocab = vocabularies()
        self.assertEqual(set(vocab), set(CLASSES))
        self.assertEqual(len(vocab["AISubject"]), 19)
        self.assertEqual(len(vocab["AIOperator"]), 17)
        self.assertIn("AssessingCreditworthiness", vocab["Purpose"])
        self.assertIn("DecisionTree", vocab["AIComponent"])
        self.assertTrue(is_term_for("AISubject", "VulnerablePerson"))
        self.assertFalse(is_term_for("Purpose", "Police"))
        self.assertEqual(
            MODEL_TERMS,
            frozenset(
                {"Model", "BayesianNetwork", "DecisionTree", "MachineLearningModel", "TrainedModel"}
            ),
        )

    def test_the_builder_produces_a_valid_airo_graph(self):
        qualification = {
            "id": "q1",
            "systemName": "ShelfScan",
            "systemVersion": "1.0",
            "company": "Acme",
            "targetUseCase": "Shelf checks",
            "targetSystemTags": ["QuestionAnswering"],
            "sectorTags": ["PrivateService"],
            "answers": [{"toolId": "annex-1", "questionId": "1a", "answer": "First release."}],
            "risks": [
                {
                    "position": 0,
                    "risk": "A missed item",
                    "source": "Blurry photo",
                    "consequence": "Stock not replenished",
                    "affected": "user",
                    "impactAreas": ["Safety"],
                }
            ],
        }
        graph = build_graph(qualification)
        self.assertEqual(validate(graph), [])
        view = build_view(graph)
        self.assertEqual(len(view["chains"]), 1)
        self.assertEqual(view["system"]["label"], "ShelfScan 1.0")
        first, second = build_graph(qualification), build_graph(qualification)
        self.assertEqual(graph_digest(first), graph_digest(second))


class OntologyCardBuildTest(IsolatedAsyncioTestCase):
    async def test_build_card_from_saved_answers_has_a_real_graph(self):
        card = await qualification_service.build_card(
            "p1",
            "annex-iv-default",
            questionnaire_definition(),
            saved_answers(),
            {"name": "ShelfScan Vision", "version": "", "company": ""},
            questionnaire_name="Annex IV default",
        )
        self.assertEqual(card["format"], "airo-min")
        self.assertEqual(card["provider"], "backend-ontology")
        self.assertGreater(card["nodes"], 5)
        self.assertGreater(card["triples"], 20)
        self.assertEqual(card["problems"], [])
        self.assertEqual(len(card["digest"]), 64)
        self.assertEqual(qualification_service.card_jsonld(card), card["jsonld"])
        self.assertEqual(card["card"]["summary"]["label"], "ShelfScan Vision 2.4.0")

        view = card["view"]
        self.assertEqual(view["system"]["label"], "ShelfScan Vision 2.4.0")
        self.assertEqual(view["system"]["vair"], "NarrowAI")
        self.assertEqual(view["form"], {"name": "Annex IV default", "version": 1})
        self.assertIn("Annex IV coverage: 2 of 14 points", view["coverage"]["summary"])
        self.assertEqual(len(view["chains"]), 1)
        chain = view["chains"][0]
        self.assertEqual(chain["risk"]["label"], "A missing item is not detected")
        self.assertEqual(chain["stakeholder"]["cls"], "AISubject")
        self.assertEqual(chain["stakeholder"]["vair"], "VulnerablePerson")

        graph = Graph().parse(data=card["turtle"], format="turtle")
        system = next(graph.subjects(RDF.type, _a("AISystem")))
        model_labels = {
            str(graph.value(model, RDFS.label))
            for model in graph.objects(system, _a("hasModel"))
        }
        self.assertEqual(model_labels, {"Scoring model", "Hosted LLM"})
        data_labels = {
            str(graph.value(data, RDFS.label))
            for data in graph.objects(system, _a("hasTrainingData"))
        }
        self.assertEqual(data_labels, {"Training data"})
        texts = {str(o) for _s, o in graph.subject_objects(QUAL.text)}
        self.assertIn("First release of the shelf-checking system.", texts)
        self.assertIn("Uses a hosted language model for explanations.", texts)
        citations = {str(o) for _s, o in graph.subject_objects(QUAL.citation)}
        self.assertIn("Annex IV(1)(a)", citations)
        self.assertIn("Annex IV(2)(a)", citations)
        # Tags / profile map to their AIRO properties.
        self.assertTrue(list(graph.objects(system, _a("hasCapability"))))
        self.assertTrue(list(graph.objects(system, _a("isAppliedWithinDomain"))))
        self.assertTrue(list(graph.objects(system, _a("hasModality"))))
        self.assertTrue(list(graph.objects(system, _a("isUsedWithinLocality"))))
        self.assertTrue(list(graph.objects(system, _a("hasAIUser"))))
        self.assertIn("Checks shelf stock from photos.", str(graph.value(system, QUAL.description)))

        # JSON-LD parses back to the same number of triples.
        rebuilt = Graph().parse(data=card["jsonld"], format="json-ld")
        self.assertEqual(len(rebuilt), len(graph))

    async def test_our_own_component_kinds_and_bad_terms_are_mapped_safely(self):
        answers = saved_answers()
        answers["__blocks"]["components"].append(
            {
                "key": "c-pipe",
                "name": "Ingest pipeline",
                "role": "Loads photos",
                "type": "pipeline",
                "provider": "in_house",
                "providerName": "",
            }
        )
        answers["systemType"] = "NotARealTerm"
        answers["q:annex-1:1a"] = "Still builds."
        card = await qualification_service.build_card(
            "p2", "annex-iv-default", questionnaire_definition(), answers, {}
        )
        self.assertEqual(card["provider"], "backend-ontology")
        graph = Graph().parse(data=card["turtle"], format="turtle")
        system = next(graph.subjects(RDF.type, _a("AISystem")))
        labels = {str(graph.value(n, RDFS.label)) for n in graph.objects(system, _a("hasComponent"))}
        self.assertIn("Ingest pipeline", labels)
        # An invalid VAIR term is dropped rather than failing the card.
        self.assertIsNone(card["view"]["system"]["vair"])

    async def test_the_node_patch_is_applied_to_the_built_graph(self):
        answers = saved_answers()
        answers["__patch"] = {"purpose": {"label": "Shelf monitoring"}}
        card = await qualification_service.build_card(
            "p3", "annex-iv-default", questionnaire_definition(), answers, {}
        )
        purpose_row = next(r for r in card["view"]["rows"] if r["property"] == "hasPurpose")
        self.assertEqual(purpose_row["nodes"][0]["label"], "Shelf monitoring")
        self.assertEqual(purpose_row["nodes"][0]["provenance"], "reviewed")

    async def test_vocabularies_are_in_process(self):
        vocab = await qualification_service.get_vocabularies()
        self.assertIn("AISubject", vocab)
        self.assertIn("VulnerablePerson", vocab["AISubject"])
        self.assertIn("DecisionTree", vocab["AIComponent"])

    async def test_a_builder_failure_returns_the_reported_fallback(self):
        with mock.patch.object(
            qualification_service,
            "_build_card_sync",
            side_effect=RuntimeError("builder exploded"),
        ):
            card = await qualification_service.build_card(
                "p4", "q", {}, saved_answers(), {}
            )
        self.assertEqual(card["provider"], "backend-fallback")
        self.assertEqual(card["nodes"], 0)
        self.assertEqual(card["error"], "builder exploded")
        self.assertNotIn("view", card)


from django.test import TestCase  # noqa: E402
from ninja.testing import TestAsyncClient  # noqa: E402

from aisc_backend.models.project import Project  # noqa: E402
from aisc_backend.models.project_member import MembershipRole, ProjectMember  # noqa: E402
from aisc_qualification.routers.qualification import router as qualification_router  # noqa: E402

qualification_client = TestAsyncClient(qualification_router)


class QualificationVocabulariesRouteTest(TestCase):
    async def test_the_route_returns_the_vair_terms_in_process(self):
        project = await Project.objects.acreate(
            name="ontology-vocab", description="", status="Ready"
        )
        await ProjectMember.objects.acreate(
            project=project, subject="development", role=MembershipRole.Owner
        )
        resp = await qualification_client.get(
            f"/{project.pid}/qualification/vocabularies"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIn("VulnerablePerson", body["AISubject"])
        self.assertIn("DecisionTree", body["AIComponent"])
