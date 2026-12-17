"""The qualification AI-card service: the ontology builder, in-process.

The card is built deterministically in the backend from our saved qualification
answers and questionnaire definition using the ported AIRO/VAIR builder
(`aisc_qualification.ontology`). No network service, tokens or model are
involved for card building or vocabularies; the optional headless service is
still consulted for the builtin default questionnaire when configured.

A builder failure is reported in the returned fallback summary card rather than
pretending a graph exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
from aisc_backend.utils.upstream import UpstreamServiceError
from config.settings import QUALIFICATION_SERVICE_URL, SERVICE_TOKEN_FOR_APPS

from aisc_qualification.ontology import (
    MODEL_TERMS,
    apply_patch,
    build_graph,
    build_view,
    graph_digest,
    is_term_for,
    validate,
    vocabularies as vair_vocabularies,
)
from aisc_qualification.ontology.airo_min.annex_points import ANNEX_POINTS

logger = logging.getLogger(__name__)

#: The builtin default questionnaire. User questionnaires live in the backend
#: (versioned there); the Annex IV default ships with the headless service.
DEFAULT_QUESTIONNAIRE_ID = "annex-iv-default"

#: Our own component kinds (the ones VAIR has no AIComponent term for).
_OWN_COMPONENT_KINDS = frozenset(
    {
        "llm",
        "rule_engine",
        "training_data",
        "validation_data",
        "other_data",
        "pipeline",
        "interface",
        "other",
    }
)

_ANNEX_POINT_IDS = frozenset(point["id"] for point in ANNEX_POINTS)
_SEEDED_TOOL_IDS = frozenset({"annex-1", "annex-2"})


class QualificationServiceError(UpstreamServiceError):
    """The upstream questionnaire service refused to answer."""


def _service_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if SERVICE_TOKEN_FOR_APPS:
        headers["X-AISC-Service-Token"] = SERVICE_TOKEN_FOR_APPS
    return headers


def _summary_card(answers: dict, error: str = "") -> dict:
    """A deterministic summary card when the ontology builder fails."""
    card = {
        "format": "airo-min",
        "provider": "backend-fallback",
        "nodes": 0,
        "triples": 0,
        "card": {
            "summary": {
                "label": "qualification summary (ontology builder failed)",
            },
        },
    }
    if error:
        card["error"] = error
    return card


def _valid_term(cls: str, value: Any) -> str | None:
    """A VAIR term of `cls`, or None when left open / not a term of that class."""
    if not isinstance(value, str):
        return None
    term = value.strip()
    if term and is_term_for(cls, term):
        return term
    return None


def _valid_terms(cls: str, values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for value in values:
        term = _valid_term(cls, value)
        if term and term not in out:
            out.append(term)
    return out


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_question_field(field: str) -> tuple[str, str]:
    """`q:annex-1:1a` -> ("annex-1", "1a"). A field without a tool scope is
    kept under the form's own key so no answer is silently dropped."""
    raw = str(field or "").strip()
    if raw.startswith("q:"):
        raw = raw[2:]
    if ":" in raw:
        tool, question = raw.split(":", 1)
        if tool and question:
            return tool, question
    return "form", raw


def _question_form(questionnaire: dict, questionnaire_name: str = "") -> dict | None:
    """Our questionnaire definition as the ontology's `form` shape, when it has
    questions the builder can report coverage against."""
    raw_questions = (questionnaire or {}).get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        return None
    name = (
        _text(questionnaire.get("name"))
        or _text(questionnaire_name)
        or "Annex IV default"
    )
    questions = []
    for question in raw_questions:
        if not isinstance(question, dict):
            continue
        field = _text(question.get("field") or question.get("name") or question.get("key"))
        if not field:
            continue
        tool_id, question_id = _parse_question_field(field)
        point = question.get("annexPoint")
        annex_point = point if point in _ANNEX_POINT_IDS else None
        required = question.get("required")
        if not isinstance(required, bool):
            required = not bool(question.get("optional"))
        builtin = tool_id in _SEEDED_TOOL_IDS
        owner_set = "Annex IV" if builtin else name
        owner_set_id = "annex-iv" if builtin else tool_id
        questions.append(
            {
                "key": f"{tool_id}:{question_id}",
                "text": _text(question.get("text") or question.get("label"))
                or field,
                "citation": _text(question.get("citation")),
                "required": required,
                "annexPoint": annex_point,
                "ownerSet": owner_set,
                "ownerSetId": owner_set_id,
                "ownerBuiltin": builtin,
            }
        )
    if not questions:
        return None
    version = questionnaire.get("version")
    return {
        "name": name,
        "version": version if isinstance(version, int) and version > 0 else 1,
        "questions": questions,
    }


def _ontology_answers(
    answers: dict, form: dict | None
) -> list[dict[str, Any]]:
    """Question answers in the ontology export shape, in form order with stray
    `q:` answers after them. Profile/tag/components/risks travel separately."""
    form_questions = form["questions"] if form else []
    by_key_meta = {q["key"]: q for q in form_questions}
    # Normalise each stored question answer to its tool:question key. Metadata
    # answers (systemName, company...) are not questions and stay out here.
    candidates: dict[str, str] = {}
    for key, value in (answers or {}).items():
        key_text = str(key)
        if key_text.startswith("__"):
            continue
        if not isinstance(value, (str, int, float)):
            continue
        text = str(value).strip()
        if not text:
            continue
        if form is not None and key_text in by_key_meta:
            candidates[key_text] = str(value)
        elif key_text.startswith("q:"):
            tool_id, question_id = _parse_question_field(key_text)
            norm_key = f"{tool_id}:{question_id}"
            if form is None or norm_key in by_key_meta:
                candidates.setdefault(norm_key, str(value))
        elif form is not None:
            tool_id, question_id = _parse_question_field(key_text)
            norm_key = f"{tool_id}:{question_id}"
            if norm_key in by_key_meta:
                candidates.setdefault(norm_key, str(value))

    out: list[dict[str, Any]] = []
    ordered_keys = [q["key"] for q in form_questions] if form else []
    ordered_keys += sorted(k for k in candidates if k not in set(ordered_keys))
    for norm_key in ordered_keys:
        if norm_key not in candidates:
            continue
        tool_id, question_id = norm_key.split(":", 1)
        answer: dict[str, Any] = {
            "toolId": tool_id,
            "questionId": question_id,
            "answer": candidates[norm_key],
        }
        meta = by_key_meta.get(norm_key)
        if meta is not None:
            answer["citation"] = meta.get("citation") or ""
            answer["annexPoint"] = meta.get("annexPoint")
        out.append(answer)
    return out


def _map_components(rows: Any) -> list[dict]:
    """Our Components block rows (`{key,name,role,type,provider,providerName}`)
    to the ontology's `systemComponents` rows (`kind` + VAIR `vairType`)."""
    source = rows if isinstance(rows, list) else []
    out: list[dict] = []
    for index, row in enumerate(source):
        if not isinstance(row, dict):
            continue
        name = _text(row.get("name"))
        if not name:
            continue
        key = _text(row.get("key")) or f"component-{index}"
        raw_type = _text(row.get("type") or row.get("component_type"))
        if raw_type in _OWN_COMPONENT_KINDS:
            kind, vair_type = raw_type, None
        elif raw_type and is_term_for("AIComponent", raw_type):
            kind = "model" if raw_type in MODEL_TERMS else "other"
            vair_type = raw_type
        else:
            kind, vair_type = "other", None
        out.append(
            {
                "key": key,
                "name": name,
                "role": _text(row.get("role")) or None,
                "kind": kind,
                "vairType": vair_type,
                "provider": _text(row.get("provider")) or "in_house",
                "providerName": _text(row.get("providerName")) or None,
            }
        )
    return out


def _map_risks(rows: Any) -> list[dict]:
    """Our Risk block rows to the ontology's risk rows (position + text + VAIR
    terms; our own measure fields are ignored by the builder)."""
    source = rows if isinstance(rows, list) else []
    out: list[dict] = []
    for index, row in enumerate(source):
        if not isinstance(row, dict):
            continue
        risk = _text(row.get("risk"))
        source_text = _text(row.get("source"))
        consequence = _text(row.get("consequence"))
        affected = _text(row.get("affected"))
        if not any((risk, source_text, consequence, affected)):
            continue
        out.append(
            {
                "position": index,
                "risk": risk,
                "source": source_text,
                "sourceTerm": _valid_term("RiskSource", row.get("sourceTerm")),
                "vulnerability": _text(row.get("vulnerability")) or None,
                "consequence": consequence,
                "consequenceTerm": _valid_term("Consequence", row.get("consequenceTerm")),
                "impactTerm": _valid_term("Impact", row.get("impactTerm")),
                "affected": affected,
                "impactAreas": _valid_terms("AreaOfImpact", row.get("impactAreas")),
            }
        )
    return out


def _ontology_qualification(
    project_pid: str,
    questionnaire_id: str,
    questionnaire: dict,
    answers: dict,
    system: dict | None,
    questionnaire_name: str = "",
) -> dict[str, Any]:
    """Our saved answers + questionnaire definition -> the ontology export shape."""
    answers = answers or {}
    system = system or {}
    blocks = answers.get("__blocks") if isinstance(answers.get("__blocks"), dict) else {}
    profile = blocks.get("profile") if isinstance(blocks.get("profile"), dict) else {}
    tags = blocks.get("tags") if isinstance(blocks.get("tags"), dict) else {}

    def pick(*values: Any) -> str:
        for value in values:
            text = _text(value)
            if text:
                return text
        return ""

    description = pick(profile.get("description"), answers.get("description"))
    target_use_case = pick(profile.get("targetUseCase"), answers.get("targetUseCase"))
    target_users = pick(profile.get("targetUsers"), answers.get("targetUsers"))
    intended_deployers = pick(
        profile.get("intendedDeployers"), answers.get("intendedDeployers")
    ) or None
    system_name = pick(answers.get("systemName"), system.get("name"))
    system_version = pick(answers.get("systemVersion"), system.get("version"))
    company = pick(answers.get("company"), system.get("company"))

    form = _question_form(questionnaire or {}, questionnaire_name)
    ontology_answers = _ontology_answers(answers, form)
    engine_rows = blocks.get("engineComponents")
    engine_components = (
        [row for row in engine_rows if isinstance(row, dict)]
        if isinstance(engine_rows, list)
        else []
    )

    qualification: dict[str, Any] = {
        "id": str(project_pid or "unsaved"),
        "systemName": system_name,
        "systemVersion": system_version,
        "company": company,
        "description": description,
        "targetUseCase": target_use_case,
        "targetUsers": target_users,
        "intendedDeployers": intended_deployers,
        "systemType": _valid_term("AISystem", answers.get("systemType")),
        "purpose": _valid_term("Purpose", answers.get("purpose")),
        "providerTerm": _valid_term("AIOperator", answers.get("providerTerm")),
        "deployerTerm": _valid_term("AIOperator", answers.get("deployerTerm")),
        "targetSystemTags": _valid_terms("AICapability", tags.get("targetSystem")),
        "sectorTags": _valid_terms("Domain", tags.get("sector")),
        "marketFormTags": _valid_terms("Modality", tags.get("marketForm")),
        "localityTags": _valid_terms("LocalityOfUse", tags.get("locality")),
        "answers": ontology_answers,
        "risks": _map_risks(blocks.get("risks")),
        "systemComponents": _map_components(blocks.get("components")),
    }
    if form is not None:
        qualification["form"] = form
    if engine_components:
        qualification["engineComponents"] = engine_components
    return qualification


def _patch_from_answers(answers: dict) -> dict:
    patch = (answers or {}).get("__patch")
    return dict(patch) if isinstance(patch, dict) else {}


def _build_card_sync(
    project_pid: str,
    questionnaire_id: str,
    questionnaire: dict,
    answers: dict,
    system: dict | None,
    questionnaire_name: str = "",
) -> dict:
    """Build the graph + view + serialisations in-process (pure Python)."""
    qualification = _ontology_qualification(
        project_pid,
        questionnaire_id,
        questionnaire,
        answers,
        system,
        questionnaire_name,
    )
    form = qualification.get("form")
    graph = build_graph(qualification)
    patch = _patch_from_answers(answers)
    if patch:
        apply_patch(graph, patch)
    view = (
        build_view(graph, form=form, answers=qualification["answers"])
        if form is not None
        else build_view(graph)
    )
    turtle = graph.serialize(format="turtle")
    jsonld = graph.serialize(format="json-ld")
    problems = validate(graph)
    digest = graph_digest(graph)
    counts = view.get("counts") if isinstance(view.get("counts"), dict) else {}
    system_node = view.get("system") if isinstance(view.get("system"), dict) else {}
    label = str(system_node.get("label") or qualification.get("systemName") or "AI card")
    return {
        "format": "airo-min",
        "provider": "backend-ontology",
        "nodes": int(counts.get("nodes") or 0),
        "triples": len(graph),
        "view": view,
        "turtle": turtle,
        "jsonld": jsonld,
        "problems": problems,
        "digest": digest,
        "card": {"summary": {"label": label}},
    }


async def build_card(
    project_pid: str,
    questionnaire_id: str,
    questionnaire: dict,
    answers: dict,
    system: dict | None = None,
    questionnaire_name: str = "",
) -> dict:
    """Build the AI card in-process from our saved answers and questionnaire.

    The deterministic AIRO/VAIR builder runs in a worker thread and the result
    carries the same payload shape the UI and `card_jsonld` consume: `view`,
    `jsonld`, `turtle`, `problems`, `digest`, plus `format`, `provider` and
    graph counts. If the builder raises, a summary fallback is returned with
    the error reported (never a fake graph).
    """
    try:
        return await asyncio.to_thread(
            _build_card_sync,
            project_pid,
            questionnaire_id,
            questionnaire or {},
            answers or {},
            system or {},
            questionnaire_name,
        )
    except Exception as exc:  # noqa: BLE001 - report the failure as the fallback card
        logger.warning("ontology card build failed: %s", exc)
        return _summary_card(answers or {}, error=str(exc))


async def get_default_questionnaire() -> dict:
    """Fetch the builtin default questionnaire definition from the headless
    service when configured.

    Returns {} when unconfigured; raises when a configured service fails.
    """
    if not QUALIFICATION_SERVICE_URL:
        return {}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{QUALIFICATION_SERVICE_URL.rstrip('/')}/api/default-questionnaire",
                headers=_service_headers(),
            )
    except httpx.HTTPError as exc:
        logger.warning("qualification service unreachable: %s", exc)
        raise QualificationServiceError("qualification service unavailable") from exc
    if resp.status_code != 200:
        raise QualificationServiceError(f"qualification service answered {resp.status_code}")
    return _response_json(resp)


async def get_vocabularies() -> dict[str, list[str]]:
    """The VAIR terms per AIRO class, in-process from the vendored vair.ttl."""
    try:
        return await asyncio.to_thread(vair_vocabularies)
    except Exception as exc:  # noqa: BLE001 - a broken ontology must not break the form
        logger.warning("ontology vocabularies failed: %s", exc)
        return {}


def card_jsonld(card: dict | None) -> str | None:
    """The JSON-LD serialisation of a built card, if the builder produced one."""
    if not card:
        return None
    for key in ("jsonld", "ontology_jsonld"):
        value = card.get(key)
        if isinstance(value, str):
            return value
    try:
        return json.dumps(card.get("graph") or card)
    except TypeError:
        return None


def _response_json(response: httpx.Response) -> dict:
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        return data
    except ValueError as exc:
        raise QualificationServiceError("qualification service returned invalid JSON") from exc
