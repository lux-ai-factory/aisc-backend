from django.db import models

from .ai_system import AIComponent
from .project_config import ProjectConfig
from aisc_evaluation.models import Evaluation
from .common import Base
from aisc_plugins.models import Plugin


class ProjectStatus(models.TextChoices):
    Ready = 'Ready', 'Ready'
    Closed = 'Closed', 'Closed'
    Pending = 'Pending', 'Pending'
    Archived = 'Archived', 'Archived'
    Created = 'Created', 'Created'


class Project(Base):
    status = models.CharField(max_length=255, choices=ProjectStatus.choices)

    def get_components(self) -> list[AIComponent]:
        # ALL project components (roles are serialized on each row; ADR 0024).
        return list(self.components.all())

    def get_evaluations(self) -> list[Evaluation]:
        return list(self.evaluations.all())

    def get_enabled_plugins(self) -> list[Plugin]:
        # Filter the prefetched list in Python so this works from async
        # contexts (ninja's get-project endpoint). A `.filter()` call would
        # trigger a new sync DB query and raise SynchronousOnlyOperation.
        return sorted(
            [p for p in self.enabled_plugins.all() if p.enabled],
            key=lambda plugin: (
                plugin.package_name.lower(),
                plugin.version.lower(),
                plugin.name.lower(),
            ),
        )

    def get_plugins(self) -> list[Plugin]:
        return sorted(
            list(self.enabled_plugins.all()),
            key=lambda plugin: (
                plugin.package_name.lower(),
                plugin.version.lower(),
                plugin.name.lower(),
            ),
        )

    def get_configs(self) -> list[ProjectConfig]:
        return list(self.configs.all())

    def __str__(self):
        return f'{self.name}, status: {self.status}'
