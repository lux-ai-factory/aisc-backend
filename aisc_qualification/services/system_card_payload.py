"""The AI-card PDF payload and file name, ported from the pilot's SystemCard domain.

Mirrors the pilot's `systemCardPayload`, `cardFileName`, `versionLabel`,
`cardVersionShort`, `fileSlug`, `releaseLabel`, `isVairTerm` and `vairLabel`,
using the backend's vendored VAIR data rather than the browser vocabulary file.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from aisc_qualification.ontology import is_term_for, label_of


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def file_slug(system_name: str) -> str:
    """Slug for a filename (pilot `fileSlug`): non alphanumeric/hyphen runs -> `_`."""
    slug = re.sub(r"[^a-zA-Z0-9-]+", "_", system_name or "")
    return slug.strip("_").lower()


def version_label(version: str) -> str:
    """A release with exactly one leading `v` (pilot `versionLabel`)."""
    v = (version or "").strip()
    return v if v.lower().startswith("v") else f"v{v}"


def release_label(version: str) -> str:
    """The system's software number without a `v` (pilot `releaseLabel`)."""
    return f"System release {re.sub(r'^v', '', (version or '').strip(), flags=re.IGNORECASE)}"


def card_version_short(version: int, revision: int = 1) -> str:
    """Short AI-card version: `v1`, or `v1.2` for revision 2 (pilot `cardVersionShort`)."""
    return f"v{version}.{revision}" if revision > 1 else f"v{version}"


def is_vair_term(cls: str, term: str) -> bool:
    """Whether VAIR defines `term` under `cls` (pilot `isVairTerm`)."""
    return isinstance(term, str) and bool(term) and is_term_for(cls, term)


def vair_label(cls: str, term: str) -> str:
    """The term's VAIR label, or the id itself when not defined under `cls`."""
    if not isinstance(term, str) or not term:
        return ""
    if not is_vair_term(cls, term):
        return term
    try:
        return label_of(term)
    except Exception:  # noqa: BLE001 - fall back to the id, never lose the value
        return term


def card_file_name(
    facts: dict[str, Any],
    suffix: str,
    place: dict[str, Any] | None = None,
) -> str:
    """`<slug(systemName)>_<versionLabel(systemVersion)>_[<vN[.rev]>_]<suffix>`."""
    system_name = _text(facts.get("systemName") or facts.get("system_name"))
    system_version = _text(facts.get("systemVersion") or facts.get("system_version"))
    version = version_label(system_version)
    version = re.sub(r"[^a-zA-Z0-9.-]+", "_", version).strip("_")
    card = ""
    if place and place.get("version"):
        card = f"{card_version_short(int(place['version']), int(place.get('revision') or 1))}_"
    return f"{file_slug(system_name)}_{version}_{card}{suffix}"


def system_card_payload(
    facts: dict[str, Any],
    ontology: dict[str, Any] | None,
    now: datetime | None = None,
    place: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The payload the ported renderer consumes (pilot `systemCardPayload`)."""
    payload: dict[str, Any] = {}
    if place is not None:
        payload.update(
            {
                "card_version": place.get("version"),
                "card_revision": int(place.get("revision") or 1),
                "superseded": bool(place.get("superseded")),
                "amend_reason": place.get("amend_reason"),
                "amend_requested_by": place.get("amend_requested_by"),
            }
        )
    target_systems = facts.get("targetSystemTags") or []
    sectors = facts.get("sectorTags") or []
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    stamp = stamp.astimezone(timezone.utc)
    payload.update(
        {
            "system_name": _text(facts.get("systemName") or facts.get("system_name")),
            "system_version": _text(
                facts.get("systemVersion") or facts.get("system_version")
            ),
            "provider": _text(facts.get("company") or facts.get("provider")),
            "description": _text(facts.get("description")),
            "target_use_case": _text(
                facts.get("targetUseCase") or facts.get("target_use_case")
            ),
            "target_users": _text(facts.get("targetUsers") or facts.get("target_users")),
            "classification": {
                "target_systems": [
                    {"subcategory": vair_label("AICapability", t)}
                    for t in target_systems
                    if is_vair_term("AICapability", t)
                ],
                "sectors": [
                    vair_label("Domain", t)
                    for t in sectors
                    if is_vair_term("Domain", t)
                ],
            },
            "generated_at": stamp.strftime("%Y-%m-%d %H:%M UTC"),
            "qualification_id": _text(facts.get("id") or facts.get("qualification_id")),
            **({"ontology": ontology} if ontology else {}),
        }
    )
    return payload


def qualification_facts(
    qualification: Any,
    version: Any = None,
    project_name: str = "",
) -> dict[str, Any]:
    """Our saved `Qualification` (+ its `SystemVersion`) in the pilot `facts` shape."""
    answers = qualification.answers if isinstance(qualification.answers, dict) else {}
    blocks = answers.get("__blocks") if isinstance(answers.get("__blocks"), dict) else {}
    profile = blocks.get("profile") if isinstance(blocks.get("profile"), dict) else {}
    tags = blocks.get("tags") if isinstance(blocks.get("tags"), dict) else {}

    def pick(*values: Any) -> str:
        for value in values:
            text = _text(value)
            if text:
                return text
        return ""

    system_name = pick(
        answers.get("systemName"),
        version.name if version is not None else "",
        project_name,
    )
    system_version = pick(
        answers.get("systemVersion"),
        version.version if version is not None else "",
    )
    company = pick(answers.get("company"))
    description = pick(profile.get("description"), answers.get("description"))
    target_use_case = pick(
        profile.get("targetUseCase"), answers.get("targetUseCase")
    )
    target_users = pick(profile.get("targetUsers"), answers.get("targetUsers"))

    def terms(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(v).strip() for v in value if isinstance(v, str) and v.strip()]

    return {
        "id": str(qualification.pid),
        "systemName": system_name,
        "systemVersion": system_version,
        "company": company,
        "description": description,
        "targetUseCase": target_use_case,
        "targetUsers": target_users,
        "targetSystemTags": terms(tags.get("targetSystem")),
        "sectorTags": terms(tags.get("sector")),
    }


def card_place(
    version: Any = None,
    latest_revision: int | None = None,
) -> dict[str, Any]:
    """Which AI card version/revision a download is, and whether it was superseded."""
    if version is None:
        return {
            "version": None,
            "revision": 1,
            "superseded": False,
            "amend_reason": None,
            "amend_requested_by": None,
        }
    revision = int(version.revision or 1)
    superseded = latest_revision is not None and int(latest_revision) > revision
    return {
        "version": version.number,
        "revision": revision,
        "superseded": superseded,
        "amend_reason": None,
        "amend_requested_by": None,
    }


# Pilot names, kept as aliases for callers used to the TypeScript domain names.
systemCardPayload = system_card_payload
cardFileName = card_file_name
versionLabel = version_label
cardVersionShort = card_version_short
fileSlug = file_slug
releaseLabel = release_label
isVairTerm = is_vair_term
vairLabel = vair_label
