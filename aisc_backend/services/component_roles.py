"""Component roles (ADR 0024): multi-valued role slugs on AIComponent.

One component model; roles are orthogonal to ``component_type`` (source + facet).
Core roles: ``assessed`` (part of the project's assessed AI system / AI card
target) and ``tool`` (platform tooling: configurator/assistant, test tools,
judges/generators). The helper roles (``judge``, ``attacker``, ``grader``,
``embedder``, ``generator``) form the **tool family**: carrying one effectively
grants ``tool`` for matching, endpoint listing, assistant selection and plugin
slot fit, while the stored/API ``roles`` list stays exactly what was submitted.
Finer/custom slugs are allowed. Plugin slots declare required roles; a match
needs every required role against the effective roles (empty = any compatible
component).
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from aisc_backend.models.ai_system import AIComponent, AIComponentRole, AIComponentType

ROLE_ASSESSED = "assessed"
ROLE_TOOL = "tool"
ROLE_JUDGE = "judge"
ROLE_ATTACKER = "attacker"
ROLE_GRADER = "grader"
ROLE_EMBEDDER = "embedder"
ROLE_GENERATOR = "generator"
HELPER_ROLES = (
    ROLE_JUDGE,
    ROLE_ATTACKER,
    ROLE_GRADER,
    ROLE_EMBEDDER,
    ROLE_GENERATOR,
)
TOOL_FAMILY_ROLES = frozenset({ROLE_TOOL, *HELPER_ROLES})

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


def effective_roles(roles: Iterable[str] | str | None) -> list[str]:
    """The stored roles plus ``tool`` when any helper role is present.

    Used for matching/eligibility only; stored/API roles are never expanded.
    """
    normalized = normalize_roles(roles)
    if any(role in HELPER_ROLES for role in normalized) and ROLE_TOOL not in normalized:
        return [*normalized, ROLE_TOOL]
    return normalized


def roles_fit(component_roles: Iterable[str], required_roles: Iterable[str] | None) -> bool:
    """All required roles must be present on the effective component roles (empty = any).

    A helper-role component (e.g. ``["judge"]``) satisfies required ``["tool"]``
    or ``["tool", "judge"]``; a component with only ``["tool"]`` does not satisfy
    required ``["judge"]``.
    """
    required = set(normalize_roles(required_roles or []))
    return required.issubset(set(effective_roles(component_roles)))


def validate_tool_role(component: AIComponent, roles: Iterable[str]) -> None:
    """Tool-family roles are only valid on an OpenAI-compatible LLM endpoint."""
    role_set = set(normalize_roles(roles))
    offending = sorted(role_set & TOOL_FAMILY_ROLES)
    if not offending:
        return
    role_list = ", ".join(offending)
    if (
        component.component_type != AIComponentType.ENDPOINT
        or component.adapter != "openai"
        or component.protocol != "openai-chat"
    ):
        raise ValueError(
            f"tool-family role(s) {role_list} only apply to OpenAI-compatible LLM "
            "endpoints (adapter 'openai', protocol 'openai-chat')"
        )
    if not (component.url or "").strip():
        raise ValueError(
            f"an LLM endpoint with tool-family role(s) {role_list} needs a URL"
        )


async def roles_of(component: AIComponent) -> list[str]:
    if component.pk is None:
        return []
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
    if component.pk is None:
        raise ValueError("component must be saved before assigning roles")
    row, _ = await AIComponentRole.objects.aget_or_create(
        component=component, role=slug, defaults={"name": slug, "description": ""},
    )
    return row


async def set_roles(component: AIComponent, roles: Iterable[str] | str | None) -> list[str]:
    normalized = normalize_roles(roles)
    validate_tool_role(component, normalized)
    if component.pk is None:
        raise ValueError("component must be saved before assigning roles")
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
    """Components carrying a role; ``tool`` matches the whole tool family."""
    if role == ROLE_TOOL:
        rows = AIComponent.objects.filter(
            project=project, role_rows__role__in=TOOL_FAMILY_ROLES,
        )
    else:
        rows = AIComponent.objects.filter(project=project, role_rows__role=role)
    return [c async for c in rows.distinct().order_by("name")]
