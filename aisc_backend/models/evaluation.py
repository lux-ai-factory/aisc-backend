import uuid
from django.db import models

from .common import CreatedAtModel
from .observation import Observation
from .plugin import EvaluationPlugin


class EvaluationStatus(models.TextChoices):
    Done = "Done", "Done"
    Failed = "Failed", "Failed"
    Archived = "Archived", "Archived"
    Pending = "Pending", "Pending"
    Processing = "Processing", "Processing"
    Custom = "Custom", "Custom"


class Evaluation(CreatedAtModel):
    pid = models.UUIDField(default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=255, choices=EvaluationStatus.choices)

    project = models.ForeignKey(
        "Project", related_name="evaluations", on_delete=models.PROTECT
    )

    task = models.UUIDField(default=None, null=True, blank=True)

    # The AI card version this evaluation ran under (project.system.pid in the
    # project's database). It belongs here rather than on the model, because a
    # measurement never references a model: what is run, and what is reported
    # on, is an evaluation. Null when the system was never named on the platform.
    system_id = models.UUIDField(null=True, blank=True, db_index=True)
    # The revision of that version's card when the run was launched: a correction changes it and keeps the
    # version. Null on runs launched before it was recorded (never backfilled), or when system_id is.
    card_revision = models.IntegerField(null=True, blank=True, default=None)

    # The key the page sent with the launch (its Idempotency-Key): the same launch sent again (a double click, a
    # retried request) answers with this run instead of making a second one. Null for a launch sent without one.
    launch_key = models.CharField(max_length=128, null=True, blank=True, unique=True, default=None)

    # When an owner's purge removed this run's measures, observations and artifacts; the row itself stays.
    purged_at = models.DateTimeField(null=True, blank=True, default=None)

    def get_observations(self) -> list[Observation]:
        return list(self.observations.all())

    def get_evaluation_plugins(self) -> list[EvaluationPlugin]:
        return list(self.evaluation_plugins.all())

    def __str__(self):
        return f"{self.pid} ({self.status})"
