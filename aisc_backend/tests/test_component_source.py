"""A data component's origin (ADR 0014/0018): the ``source`` column +
``source_config``, and the migrations that convert a legacy ``url`` origin to the
built-in source."""
import importlib
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from aisc_backend.models.ai_system import AIComponent, AIComponentSource, AIComponentType
from aisc_backend.services import components as component_service


class ComponentSourceModelTestCase(SimpleTestCase):
    def test_source_defaults_to_upload(self):
        self.assertEqual(AIComponent(name="c").source, AIComponentSource.UPLOAD)

    def test_builtin_source_ids(self):
        self.assertEqual(AIComponentSource.UPLOAD, "upload")
        self.assertEqual(AIComponentSource.URL, "url")

    async def test_component_row_reports_the_source_and_config(self):
        component = AIComponent(
            name="c", description="", data="", component_type=AIComponentType.DATASET,
            format="csv", source="url", source_config={"url": "https://example.test/d.csv"},
        )
        with patch.object(component_service, "resolve_data_adapter", return_value=None), \
             patch.object(component_service.secrets, "component_key_set", new=AsyncMock(return_value=False)), \
             patch.object(component_service.secrets, "secret_header_names", new=AsyncMock(return_value=[])):
            row = await component_service.component_row(component)
        self.assertEqual(row["source"], "url")
        self.assertEqual(row["source_config"], {"url": "https://example.test/d.csv"})


class ComponentAddressTestCase(SimpleTestCase):
    """An endpoint is an address source + a translator (ADR 0017): its address
    lives on the source, with the legacy `url` as a fallback."""

    def test_an_endpoint_address_is_read_from_the_source(self):
        component = AIComponent(
            name="e", component_type=AIComponentType.ENDPOINT,
            source="url", source_config={"url": "https://api.test/v1"}, url="",
        )
        self.assertEqual(component_service.component_address(component), "https://api.test/v1")

    def test_the_legacy_url_column_is_a_fallback(self):
        component = AIComponent(
            name="e", component_type=AIComponentType.ENDPOINT,
            source="upload", url="https://legacy.test/v1",
        )
        self.assertEqual(component_service.component_address(component), "https://legacy.test/v1")

    def test_the_endpoint_migration_moves_the_url_onto_the_source(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        migration = importlib.import_module(
            "aisc_backend.migrations.0050_endpoint_address_source"
        )
        component = SimpleNamespace(
            url="https://legacy.test/v1", source="upload", source_config={}, save=MagicMock(),
        )

        def _get_model(app, model):
            return SimpleNamespace(objects=SimpleNamespace(filter=lambda **kw: [component]))

        migration._endpoint_to_address_source(SimpleNamespace(get_model=_get_model), None)
        self.assertEqual(component.source, "url")
        self.assertEqual(component.source_config, {"url": "https://legacy.test/v1"})


class ManifestRoleTestCase(SimpleTestCase):
    """A catalogue manifest's roles (ADR 0016): a composite fills several, so it
    resolves in each of its columns."""

    def test_roles_take_precedence_over_kind(self):
        manifest = {"kind": "data", "roles": ["source", "reader"]}
        self.assertTrue(component_service._manifest_has_role(manifest, "source"))
        self.assertTrue(component_service._manifest_has_role(manifest, "reader"))
        self.assertFalse(component_service._manifest_has_role(manifest, "endpoint"))

    def test_an_older_manifest_falls_back_to_kind(self):
        # No `roles`: the `data` kind normalises to the `reader` role.
        self.assertTrue(component_service._manifest_has_role({"kind": "data"}, "reader"))
        self.assertTrue(component_service._manifest_has_role({"kind": "endpoint"}, "endpoint"))
        self.assertTrue(component_service._manifest_has_role({"kind": "source"}, "source"))
        self.assertFalse(component_service._manifest_has_role({"kind": "data"}, "source"))


class ComponentSourceMigrationTestCase(SimpleTestCase):
    def test_extension_from_filename_and_url(self):
        migration = importlib.import_module(
            "aisc_backend.migrations.0048_add_component_source"
        )
        self.assertEqual(migration._extension("model.onnx"), "onnx")
        self.assertEqual(migration._extension("https://example.test/a/b.csv?x=1"), "csv")
        self.assertEqual(migration._extension("https://example.test/no-ext"), "")
        self.assertEqual(migration._extension(""), "")

    def test_the_url_migration_maps_http_to_url(self):
        # ADR 0018: the http bytes source is merged into url; only the source
        # value moves (the descriptor's {"url": ...} is unchanged).
        from types import SimpleNamespace

        migration = importlib.import_module("aisc_backend.migrations.0051_url_source")
        calls: dict = {}

        class _QuerySet:
            def update(self, **kwargs):
                calls["update"] = kwargs

        def _filter(**kwargs):
            calls["filter"] = kwargs
            return _QuerySet()

        model = SimpleNamespace(objects=SimpleNamespace(filter=_filter))
        apps = SimpleNamespace(get_model=lambda app, name: model)
        migration._http_to_url(apps, None)
        self.assertEqual(
            calls["filter"], {"component_type__in": ("dataset", "model"), "source": "http"}
        )
        self.assertEqual(calls["update"], {"source": "url"})
