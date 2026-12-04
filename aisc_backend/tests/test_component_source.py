"""A data component's origin (ADR 0013): the ``source`` column and the migration
that converts references to a ``url`` origin."""
import importlib
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from aisc_backend.models.ai_system import AIComponent, AIComponentSource, AIComponentType
from aisc_backend.services import components as component_service


class ComponentSourceModelTestCase(SimpleTestCase):
    def test_source_defaults_to_upload(self):
        self.assertEqual(AIComponent(name="c").source, AIComponentSource.UPLOAD)

    def test_source_choices(self):
        self.assertEqual(
            {value for value, _ in AIComponentSource.choices}, {"upload", "url"}
        )

    async def test_component_row_reports_the_source(self):
        component = AIComponent(
            name="c", description="", data="", component_type=AIComponentType.DATASET,
            format="csv", source=AIComponentSource.URL, url="https://example.test/d.csv",
        )
        with patch.object(component_service, "resolve_data_adapter", return_value=None), \
             patch.object(component_service.secrets, "component_key_set", new=AsyncMock(return_value=False)), \
             patch.object(component_service.secrets, "secret_header_names", new=AsyncMock(return_value=[])):
            row = await component_service.component_row(component)
        self.assertEqual(row["source"], "url")
        self.assertEqual(row["url"], "https://example.test/d.csv")


class ComponentSourceMigrationTestCase(SimpleTestCase):
    def _migration(self):
        return importlib.import_module(
            "aisc_backend.migrations.0048_add_component_source"
        )

    def test_extension_from_filename_and_url(self):
        migration = self._migration()
        self.assertEqual(migration._extension("model.onnx"), "onnx")
        self.assertEqual(migration._extension("https://example.test/a/b.csv?x=1"), "csv")
        self.assertEqual(migration._extension("https://example.test/no-ext"), "")
        self.assertEqual(migration._extension(""), "")
