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
    """The built-in data origins (ADR 0014/0018). ``source`` is a source-adapter id;
    a plugin may ship more, so the column is not restricted to these choices."""

    UPLOAD = "upload", "Uploaded file"
    URL = "url", "URL"


class AISystem(Base):
    """The assessed AI product/system. A project has exactly one of these.

    `Project` is the workspace/tenant; `AISystem` is the assessed target,
    composed of one or more `AIComponent`s.
    """

    project = models.OneToOneField(
        "Project", related_name="aisystem", on_delete=models.CASCADE
    )

    def __str__(self):
        return f"{self.name}"


class AIComponentRole(Base):
    """One role slug a component carries (ADR 0024).

    Roles are multi-valued and orthogonal to ``component_type`` (source + facet):
    e.g. ``assessed``, ``tool``, ``judge``, ``generator``, or a custom slug.
    """

    component = models.ForeignKey(
        "AIComponent", related_name="role_rows", on_delete=models.CASCADE
    )
    role = models.CharField(max_length=64)

    class Meta:
        app_label = "aisc_backend"
        constraints = [
            models.UniqueConstraint(
                fields=("component", "role"), name="ai_component_role_component_role_uniq",
            ),
        ]
        indexes = [models.Index(fields=["role"], name="aisc_comp_role_idx")]

    def __str__(self):  # pragma: no cover - debug helper
        return f"{self.component_id}:{self.role}"


class AIComponent(HasData):
    """Everything a run can use, as one model (ADR 0009).

    File components (``dataset``, ``model``) carry a stored artifact (the
    ``HasData`` fields) or, when ``source`` is ``url``, a remote ``url`` (with an
    optional ``secret_key`` token) the worker downloads at run time; ``datashape``
    carries its derived document and an ``endpoint`` carries a URL, a protocol, an
    adapter id/version and that adapter's config as JSON, with its key in the
    project's secret store (``secret_key`` names it, never its value).

    Components belong to a project and carry multi-valued roles (ADR 0024): e.g.
    ``assessed`` (part of the project's assessed AI system), ``tool`` (platform
    tooling such as configurator/test-tool/judge/generator LLMs), plus custom roles.
    """

    project = models.ForeignKey(
        "Project", related_name="components", on_delete=models.CASCADE
    )
    component_type = models.CharField(
        max_length=50, choices=AIComponentType.choices, default=AIComponentType.MODEL
    )
    #: For a file component, the format derived from the stored name's suffix.
    format = models.CharField(max_length=32, blank=True, default="")
    #: A data component's origin: a **source-adapter** id (ADR 0014), e.g. the
    #: built-ins ``upload`` and ``url``. The origin is independent of the reader.
    source = models.CharField(max_length=64, blank=True, default=AIComponentSource.UPLOAD)
    #: The source adapter's descriptor (e.g. ``{"url": ...}``).
    source_config = models.JSONField(blank=True, default=dict)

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

    @property
    def roles(self) -> list[str]:
        """Role slugs from the role rows (prefetch ``role_rows`` in async paths)."""
        if self.pk is None:
            return []
        return sorted({row.role for row in self.role_rows.all() if row.role})

    def __str__(self):
        return f"{self.name}"
