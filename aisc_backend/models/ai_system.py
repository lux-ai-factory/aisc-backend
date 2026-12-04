from django.db import models

from .common import Base, HasData


class AIComponentType(models.TextChoices):
    """The kind of an ``AIComponent`` (ADR 0009): file, derived, reference, endpoint.

    There is no ``llm`` type: an LLM is an endpoint with the ``openai`` adapter.
    Historical migrations still name the string (0043 converts old ``llm`` rows to
    ``endpoint``); new rows never use it. There is no ``resource`` type either
    (ADR 0012): a generic reference is a data-adapter concern, not a component kind.
    """

    DATASET = "dataset", "Dataset"
    MODEL = "model", "Model / file-backed artifact"
    DATASHAPE = "datashape", "DataShape (derived from a dataset)"
    ENDPOINT = "endpoint", "Endpoint"


class AIComponentSource(models.TextChoices):
    """Where a data component's bytes come from (ADR 0013).

    An ``upload`` stores an artifact (``data``); a ``url`` downloads the bytes at
    run time from ``url`` (with an optional ``secret_key`` bearer token). The
    origin is independent of the format adapter.
    """

    UPLOAD = "upload", "Uploaded file"
    URL = "url", "Remote URL"


class AISystem(Base):
    """The assessed AI product/system. A project has exactly one of these.

    `Project` is the workspace/tenant; `AISystem` is the assessed target,
    composed of one or more `AIComponent`s.
    """

    project = models.OneToOneField(
        "Project", related_name="aisystem", on_delete=models.CASCADE
    )

    def get_components(self) -> list["AIComponent"]:
        # Use the prefetched cache when available (async-safe); otherwise this
        # must be called outside an async context or after prefetching.
        return list(self.components.all())

    def __str__(self):
        return f"{self.name}"


class AIComponent(HasData):
    """Everything a run can use, as one model (ADR 0009).

    File components (``dataset``, ``model``) carry a stored artifact (the
    ``HasData`` fields) or, when ``source`` is ``url``, a remote ``url`` (with an
    optional ``secret_key`` token) the worker downloads at run time; ``datashape``
    carries its derived document and an ``endpoint`` carries a URL, a protocol, an
    adapter id/version and that adapter's config as JSON, with its key in the
    project's secret store (``secret_key`` names it, never its value).

    A component belongs to a project, and optionally to the project's ``AISystem``
    (a project-level endpoint — a judge, the AI assistant's model — has no system).
    """

    project = models.ForeignKey(
        "Project", related_name="components", on_delete=models.CASCADE
    )
    system = models.ForeignKey(
        "AISystem", related_name="components", on_delete=models.CASCADE,
        null=True, blank=True,
    )
    component_type = models.CharField(
        max_length=50, choices=AIComponentType.choices, default=AIComponentType.MODEL
    )
    #: For a file component, the format derived from the stored name's suffix.
    format = models.CharField(max_length=32, blank=True, default="")
    #: Where a data component's bytes come from (ADR 0013): an uploaded artifact
    #: (``data``) or a remote ``url`` (with an optional ``secret_key`` token). The
    #: origin is independent of the format adapter.
    source = models.CharField(
        max_length=16,
        choices=AIComponentSource.choices,
        default=AIComponentSource.UPLOAD,
    )

    # datashape components: which dataset component they were derived from,
    # plus the derived datashape document.
    source_dataset = models.ForeignKey(
        "self", related_name="derived_datashapes", on_delete=models.SET_NULL,
        null=True, blank=True,
    )
    # Type-specific configuration for datashape (the document) and, on migration,
    # an old llm's config.
    json_value = models.JSONField(blank=True, default=dict)

    # endpoint components (ADR 0009): a URL, a protocol and an adapter.
    url = models.CharField(max_length=500, blank=True, default="")
    protocol = models.CharField(max_length=64, blank=True, default="")
    adapter = models.CharField(max_length=255, blank=True, default="")
    adapter_version = models.CharField(max_length=32, blank=True, default="")
    adapter_config = models.JSONField(blank=True, default=dict)
    #: The preset form that made it (for reopening); not a mode.
    preset = models.CharField(max_length=64, blank=True, default="")
    #: The project config key holding the key/secret. Never the value.
    secret_key = models.CharField(max_length=255, blank=True, default="")

    @property
    def is_file_backed(self) -> bool:
        return self.component_type in {AIComponentType.DATASET, AIComponentType.MODEL}

    @property
    def is_endpoint(self) -> bool:
        return self.component_type == AIComponentType.ENDPOINT

    @property
    def source_dataset_pid(self):
        return self.source_dataset.pid if self.source_dataset_id else None

    def save(self, *args, **kwargs):
        # A component's project is its system's project; a project-level
        # component sets `project` directly (ADR 0009).
        if self.project_id is None and self.system_id is not None:
            self.project_id = self.system.project_id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name}"
