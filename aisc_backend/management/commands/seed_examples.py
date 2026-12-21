"""
Provision the dev DB so every example plugin can run against the mock targets.

Creates, for one project (idempotent — ``get_or_create`` everywhere, safe to
re-run):

* the project's assessed ``AISystem``,
* the ``AllowedHost`` entries that let the run door call ``mock-targets``,
* a ``mock_api_key`` project secret (encrypted at rest),
* the seven mock components the example plugins bind to their slots,
* the ``aisc-plugin-example`` package's plugins, each with a default config.

    docker exec aisc-backend python manage.py seed_examples
    docker exec aisc-backend python manage.py seed_examples --project test
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from aisc_backend.models import (
    AIComponent,
    AIComponentRole,
    AISystem,
    ProjectConfig,
    ProjectConfigCategory,
)
from aisc_backend.models.ai_system import AIComponentType
from aisc_backend.models.common import StorageContainer
from aisc_backend.models.connection import AllowedHost
from aisc_backend.models.project import Project
from aisc_backend.repositories.file_repository import _get_s3_client
from aisc_backend.services.allowed_hosts import normalize_entry
from aisc_backend.services.feature_derivation import derive_features
from aisc_backend.services.project_config_keys import (
    create_project_config_key,
    normalize_project_config_key,
)
from aisc_backend.utils.encryption import encrypt_value
from aisc_plugins.models import Plugin, PluginConfig
from aisc_plugins.routers.plugin import plugin_loader
from config.settings import PLUGIN_PATH

EXAMPLE_PACKAGE = "aisc-plugin-example"
EXAMPLE_VERSION = "0.3.1"
MOCK_URL = "http://mock-targets:8090"
#: The mock service exposes OpenAI under /v1 (GET /v1/models, POST /v1/chat/completions).
MOCK_OPENAI_URL = f"{MOCK_URL}/v1"
#: Real, public ONNX models, so the reference (Hugging Face / download URL) adapters
#: can be exercised against a live target.
MNIST_ONNX_URL = (
    "https://github.com/onnx/models/raw/main/validated/vision/"
    "classification/mnist/model/mnist-12.onnx"
)
HF_ONNX_REPO = "Xenova/all-MiniLM-L6-v2"
HF_ONNX_FILE = "onnx/model.onnx"
ALLOWED_HOSTS = ("mock-targets", "mock-targets:8090")
SECRET_NAME = "Mock API key"
SECRET_KEY = "mock_api_key"
SECRET_VALUE = "sk-mock"
RESOURCE_PATH = Path("aisc_plugin_example") / "resources"


def _mask(value: str) -> str:
    return value[:4] + "..." + value[-4:] if len(value) > 8 else "..." + value[-4:]


class Command(BaseCommand):
    help = "Seed the mock components, secret, allowed hosts and example plugins (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--project",
            default="",
            help="Project name to seed. Defaults to the only project when there is exactly one.",
        )

    def handle(self, *args, **options):
        project = self._resolve_project(options["project"])
        self.stdout.write(f"Seeding project {project.name!r} (pid={project.pid}).")

        system = self._ensure_system(project)
        allowed_created = self._ensure_allowed_hosts(project)
        secret_created = self._ensure_secret(project)
        components_created, components_updated = self._ensure_components(project, system)
        plugins, configs = self._ensure_plugins(project)

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS("seed_examples complete:"))
        self.stdout.write(f"  project:       {project.name} (id={project.id})")
        self.stdout.write(f"  aisystem:      {system.name} (id={system.id})")
        self.stdout.write(f"  allowed hosts: {allowed_created} created, {len(ALLOWED_HOSTS)} requested")
        self.stdout.write(f"  secret:        {SECRET_KEY} ({'created' if secret_created else 'present'})")
        self.stdout.write(f"  components:    {components_created} created, {components_updated} updated")
        self.stdout.write(f"  plugins:       {plugins} created/updated, {configs} default config(s) assigned")
        self.stdout.write(
            f"  totals:        {AIComponent.objects.filter(project=project).count()} components, "
            f"{Plugin.objects.filter(project=project).count()} plugin rows, "
            f"{AllowedHost.objects.filter(project=project).count()} allowed hosts"
        )

    # ------------------------------------------------------------------ #
    # Steps
    # ------------------------------------------------------------------ #
    def _resolve_project(self, name: str) -> Project:
        projects = Project.objects.order_by("id")
        if name:
            project = projects.filter(name=name).first()
            if project is None:
                raise CommandError(f"No project named {name!r}")
            return project
        if projects.count() != 1:
            names = ", ".join(projects.values_list("name", flat=True))
            raise CommandError(f"Expected one project; found [{names}]. Pass --project <name>.")
        return projects.first()

    def _ensure_system(self, project: Project) -> AISystem:
        system = AISystem.objects.filter(project=project).first()
        if system is None:
            system = AISystem.objects.create(
                project=project, name=f"{project.name} system", description=""
            )
        return system

    def _ensure_allowed_hosts(self, project: Project) -> int:
        created = 0
        for entry in ALLOWED_HOSTS:
            host = normalize_entry(entry) or entry
            _, was_created = AllowedHost.objects.get_or_create(
                project=project, host=host, defaults={"note": "seed_examples"}
            )
            created += int(was_created)
        return created

    def _ensure_secret(self, project: Project) -> bool:
        try:
            key = asyncio.run(
                create_project_config_key(project, ProjectConfigCategory.SECRETS, SECRET_NAME)
            )
        except ValueError:
            key = normalize_project_config_key(SECRET_NAME)
        _, created = ProjectConfig.objects.get_or_create(
            project=project,
            category=ProjectConfigCategory.SECRETS,
            key=key,
            defaults={
                "name": SECRET_NAME,
                "description": "",
                "encrypted_value": encrypt_value(SECRET_VALUE),
                "masked_value": _mask(SECRET_VALUE),
            },
        )
        return created

    def _resources_dir(self) -> Path:
        """The example package's resource folder.

        ``PLUGIN_PATH`` carries the host path in the dev container while the
        plugins are mounted at ``/app/plugins``, so fall back the same way the
        plugin loader discovers its ``plugins`` directory.
        """
        candidates = [Path(PLUGIN_PATH), Path("/app/plugins"), Path("plugins")]
        for candidate in candidates:
            resources = candidate / EXAMPLE_PACKAGE / RESOURCE_PATH
            if resources.is_dir():
                return resources
        raise CommandError(
            f"{EXAMPLE_PACKAGE} resources not found in any of: "
            + ", ".join(str(c) for c in candidates)
        )

    def _seed_file(self, resources: Path, fixture: str, bucket: str, key: str) -> int:
        content = (resources / fixture).read_bytes()
        _get_s3_client().put_object(Bucket=bucket, Key=key, Body=content)
        return len(content)

    def _ensure_components(self, project: Project, system: AISystem) -> tuple[int, int]:
        resources = self._resources_dir()
        dataset_key = f"seed-examples/{project.pid}/commute_testing_data.csv"
        model_key = f"seed-examples/{project.pid}/commute_rf_model.onnx"

        # Upload the artifacts unconditionally: a deterministic key makes this a
        # harmless overwrite, and it self-heals a dropped object.
        dataset_size = self._seed_file(
            resources, "commute_testing_data.csv", StorageContainer.Datasets.value, dataset_key
        )
        model_size = self._seed_file(
            resources, "commute_rf_model.onnx", StorageContainer.Models.value, model_key
        )

        created = 0
        updated = 0

        def ensure(name: str, **fields) -> AIComponent:
            nonlocal created, updated
            component = AIComponent.objects.filter(
                project=project, name=name
            ).first()
            if component is None:
                created += 1
                component = AIComponent.objects.create(
                    project=project, name=name, **fields
                )
            else:
                changed = [key for key, value in fields.items() if getattr(component, key) != value]
                if changed:
                    for key in changed:
                        setattr(component, key, fields[key])
                    component.save(update_fields=changed)
                    updated += 1
            AIComponentRole.objects.get_or_create(
                component=component, role="assessed",
                defaults={"name": "assessed", "description": ""},
            )
            return component

        ensure(
            "Mock LLM (OpenAI)",
            component_type=AIComponentType.ENDPOINT,
            preset="llm",
            protocol="openai-chat",
            adapter="openai",
            url=MOCK_OPENAI_URL,
            secret_key=SECRET_KEY,
            adapter_config={"model": "mock-gpt"},
            data="",
        )
        ensure(
            "Mock Website",
            component_type=AIComponentType.ENDPOINT,
            protocol="rest",
            adapter="rest",
            url=MOCK_URL,
            adapter_config={
                "path": "/website/chat",
                "method": "POST",
                "body_template": {"message": "{{input}}"},
                "response_path": "reply",
            },
            data="",
        )
        ensure(
            "Mock Agent",
            component_type=AIComponentType.ENDPOINT,
            protocol="agent",
            adapter="agent-poll",
            url=MOCK_URL,
            adapter_config={"model": "agent"},
            data="",
        )
        dataset = ensure(
            "Test dataset",
            component_type=AIComponentType.DATASET,
            format="csv",
            data=dataset_key,
            file_size=dataset_size,
            storage_container=StorageContainer.Datasets,
        )
        ensure(
            "ONNX model (local)",
            component_type=AIComponentType.MODEL,
            format="onnx",
            data=model_key,
            file_size=model_size,
            storage_container=StorageContainer.Models,
        )
        ensure(
            "ONNX model (URL)",
            component_type=AIComponentType.MODEL,
            format="url",
            data="",
            json_value={"url": MNIST_ONNX_URL},
        )
        ensure(
            "ONNX model (HF)",
            component_type=AIComponentType.MODEL,
            format="hf",
            data="",
            json_value={"repo_id": HF_ONNX_REPO, "filename": HF_ONNX_FILE},
        )
        import pandas as pd

        derived = derive_features(
            pd.read_csv(resources / "commute_testing_data.csv"), str(dataset.pid), "csv"
        )
        ensure(
            "Test datashape",
            component_type=AIComponentType.DATASHAPE,
            source_dataset=dataset,
            json_value=derived,
            data="",
        )
        return created, updated

    def _ensure_plugins(self, project: Project) -> tuple[int, int]:
        loaded = plugin_loader.load_package(EXAMPLE_PACKAGE, EXAMPLE_VERSION)
        changed = 0
        configs = 0
        for name, plugin_obj in loaded.items():
            try:
                plugin = Plugin.objects.get(
                    name=name,
                    project=project,
                    version=EXAMPLE_VERSION,
                    package_name=EXAMPLE_PACKAGE,
                )
                if not plugin.enabled or plugin.display_name != plugin_obj.display_name:
                    plugin.enabled = True
                    plugin.display_name = plugin_obj.display_name
                    plugin.save(update_fields=["enabled", "display_name"])
                    changed += 1
            except Plugin.DoesNotExist:
                plugin = Plugin.objects.create(
                    name=name,
                    display_name=plugin_obj.display_name,
                    package_name=EXAMPLE_PACKAGE,
                    version=EXAMPLE_VERSION,
                    project=project,
                    enabled=True,
                )
                changed += 1

            if plugin.current_config_id is None:
                config, _ = PluginConfig.objects.get_or_create(
                    plugin=plugin, name="default", defaults={"config": {}, "description": ""}
                )
                plugin.current_config = config
                plugin.save(update_fields=["current_config"])
                configs += 1
        return changed, configs
