import uuid

from asgiref.sync import sync_to_async
from django.db import transaction

from aisc_backend.models import Project
from aisc_backend.models.project import ProjectStatus
from aisc_backend.repositories.base_repository import BaseRepository


class ProjectRepository(BaseRepository[Project]):

    def __init__(self):
        super().__init__(Project)

    async def delete(self, instance: Project) -> None:
        """Delete a project and everything the project owns in one transaction.

        Most relations cascade from `Project`; the two PROTECT paths that would
        block that cascade (an `Evaluation` -> project, and an `Artifact` ->
        `EvaluationPlugin`) are removed first. Evaluating runs are project-owned
        history, so they go with the project; shared catalogue rows (seeded
        objectives, control templates, metrics) are not touched.
        """
        await sync_to_async(_delete_project_rows)(instance.pk)

    async def create(self, name: str) -> Project:
        project = Project(
            name=name,
            status=ProjectStatus.Created
        )
        await project.asave()
        return project


    async def get_with_related(self, pid: uuid.UUID) -> Project:
        project = await (
            Project.objects
            .prefetch_related(
                "aisystem",
                "aisystem__components",
                "aisystem__components__source_dataset",
                "enabled_plugins",
                "configs",

                "enabled_plugins__current_config"
            )
            .aget(pid=pid)
        )
        return project


def _delete_project_rows(project_pk: int) -> None:
    """Synchronous cascade helper for `ProjectRepository.delete` (one transaction)."""
    # Imported lazily: the evaluation models reference the core project model.
    from aisc_evaluation.models import Artifact, Evaluation

    with transaction.atomic():
        # Artifacts PROTECT their EvaluationPlugin, and evaluations PROTECT their
        # project; delete those rows first so the project cascade can run.
        Artifact.objects.filter(
            evaluation_plugin__evaluation__project_id=project_pk
        ).delete()
        Evaluation.objects.filter(project_id=project_pk).delete()
        # Everything else (AISystem/components, plugins/configs, project configs,
        # members, allowed hosts, qualification/card versions, controls
        # checklists/submissions, objectives/risks/evidence, reports/report
        # layouts) cascades from Project. Queryset deletion also clears
        # append-only rows (SystemVersion/Qualification) as part of a project
        # teardown without invoking their single-row delete guards.
        Project.objects.filter(pk=project_pk).delete()
