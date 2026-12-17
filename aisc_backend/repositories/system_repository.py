"""
Repository for systems and their card versions (the system-versions contract).
"""
from aisc_backend.models.system import System, SystemVersion
from aisc_backend.models.project import Project
from aisc_backend.repositories.ai_component_repository import AISystemRepository


class SystemRepository:
    def _versions(self, system: System):
        return SystemVersion.objects.filter(system=system)

    async def get_or_create(self, project: Project) -> System:
        system = await System.objects.filter(project=project).afirst()
        if system is None:
            system = await System.objects.acreate(
                project=project,
                name=project.name,
                description="",
            )
        return await self.linked_to_assessed_system(system, project)

    async def linked_to_assessed_system(self, system: System, project: Project) -> System:
        """Point this qualification content at the project's one assessed system.

        The core `AISystem` is the assessed-system identity; the qualification
        `System` is optional content about it. Resolving the link here — the one
        place qualification content is materialised — keeps a project from ever
        carrying two assessed systems.
        """
        if system.aisystem_id is None:
            system.aisystem = await AISystemRepository().get_or_create_for_project(project)
            await system.asave(update_fields=["aisystem"])
        return system

    async def next_number(self, system: System) -> int:
        last = await self._versions(system).order_by("-number", "-revision").afirst()
        return (last.number + 1) if last is not None else 1

    async def create_version(
        self, system: System, name: str, version: str = "", provider: str = "",
        description: str = "", created_by: str = "",
    ) -> SystemVersion:
        number = await self.next_number(system)
        row = await SystemVersion.objects.acreate(
            system=system,
            project_id=system.project_id,   # FK column (int), no relation fetch
            number=number,
            revision=1,
            name=name,
            version=version,
            provider=provider,
            description=description,
            created_by=created_by,
        )
        return row

    async def latest(self, system: System) -> SystemVersion | None:
        """The latest version: highest number, then highest revision."""
        return await self._versions(system).order_by("-number", "-revision").afirst()

    async def list_versions(self, system: System) -> list[SystemVersion]:
        """One row per number: the latest revision of each version."""
        rows = [
            row
            async for row in self._versions(system).order_by("-number", "-revision")
        ]
        seen: set[int] = set()
        out: list[SystemVersion] = []
        for row in rows:
            if row.number in seen:
                continue
            seen.add(row.number)
            out.append(row)
        return out

    async def iterate_versions(self, system: System, *, include_revisions: bool = False):
        """An async iterable of a system's versions, newest first.

        By default one row per number: its latest revision. `include_revisions`
        yields every revision row instead.
        """
        seen: set[int] = set()
        rows = self._versions(system).order_by("-number", "-revision")
        async for row in rows:
            if not include_revisions and row.number in seen:
                continue
            seen.add(row.number)
            yield row
