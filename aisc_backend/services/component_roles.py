"""Component roles (ADR 0024): multi-valued role slugs on AIComponent.

One component model; roles are orthogonal to ``component_type`` (source + facet).
Core roles: ``assessed`` (part of the project's assessed AI system / AI card
target) and ``tool`` (platform tooling: configurator/assistant, test tools,
judges/generators). Finer/custom slugs are allowed. Plugin slots declare required
roles; a match needs every required role (empty = any compatible component).
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from aisc_backend.models.ai_system import AIComponent, AIComponentRole, AIComponentType

ROLE_ASSESSED = "assessed"
ROLE_TOOL = "tool"
ROLE_JUDGE = "judge"
ROLE_GENERATOR = "generator"

ROLE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def normalize_roles(roles: Iterable[str] | str | None) -> list[str]:
    """Lowercase/trim/dedupe role slugs; reject empty/invalid with ValueError."""
    if roles is None:
        return []
    if isinstance(roles, str):
        values: Iterable[str] = [roles]
    else:
        values = roles
    out: list[str] = []
    for raw in values:
        if raw is None:
            continue
        slug = str(raw).strip().lower()
        if not slug or not ROLE_SLUG_RE.match(slug):
            raise ValueError(
                f"invalid component role {raw!r}: use lowercase letters/digits/_/- "
                "(1-32 chars, starting with a letter or digit)"
            )
        if slug not in out:
            out.append(slug)
    return out


def roles_fit(component_roles: Iterable[str], required_roles: Iterable[str] | None) -> bool:
    """All required roles must be present on the component (empty = any)."""
    required = set(normalize_roles(required_roles or []))
    return required.issubset(set(normalize_roles(component_roles)))


def validate_tool_role(component: AIComponent, roles: Iterable[str]) -> None:
    """The ``tool`` role is only valid on an OpenAI-compatible LLM endpoint."""
    role_set = set(normalize_roles(roles))
    if ROLE_TOOL not in role_set:
        return
    if (
        component.component_type != AIComponentType.ENDPOINT
        or component.adapter != "openai"
        or component.protocol != "openai-chat"
    ):
        raise ValueError(
            "the 'tool' role only applies to OpenAI-compatible LLM endpoints "
            "(adapter 'openai', protocol 'openai-chat')"
        )
    if not (component.url or "").strip():
        raise ValueError("an LLM endpoint with the 'tool' role needs a URL")


async def roles_of(component: AIComponent) -> list[str]:
    rows = [row.role async for row in AIComponentRole.objects.filter(component=component)]
    return sorted(set(rows))


async def roles_map(components: Iterable[AIComponent]) -> dict[int, list[str]]:
    pks = [c.pk for c in components if c.pk is not None]
    if not pks:
        return {}
    out: dict[int, list[str]] = {pk: [] for pk in pks}
    async for row in AIComponentRole.objects.filter(component_id__in=pks):
        out.setdefault(row.component_id, []).append(row.role)
    return {pk: sorted(set(vals)) for pk, vals in out.items()}


async def add_role(component: AIComponent, role: str) -> AIComponentRole:
    slug = normalize_roles([role])[0] if str(role).strip() else ""
    if not slug:
        raise ValueError("component role cannot be empty")
    row, _ = await AIComponentRole.objects.aget_or_create(
        component=component, role=slug, defaults={"name": slug, "description": ""},
    )
    return row


async def set_roles(component: AIComponent, roles: Iterable[str] | str | None) -> list[str]:
    normalized = normalize_roles(roles)
    validate_tool_role(component, normalized)
    await AIComponentRole.objects.filter(component=component).adelete()
    if normalized:
        await AIComponentRole.objects.abulk_create([
            AIComponentRole(
                component=component, role=role, name=role, description="",
            )
            for role in normalized
        ])
    return normalized


async def components_with_role(project, role: str) -> list[AIComponent]:
    return [
        c
        async for c in AIComponent.objects.filter(
            project=project, role_rows__role=role,
        ).distinct().order_by("name")
    ]
