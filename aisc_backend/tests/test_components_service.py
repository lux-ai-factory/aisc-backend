"""
The component service: presets, slot compatibility and provenance (ADR 0009).

These are pure functions over an unsaved component and a slot, so they need no
database.
"""
from django.test import SimpleTestCase
from unittest.mock import patch

from aisc_backend.models.ai_system import AIComponent, AIComponentType
from aisc_backend.services import component_roles
from aisc_backend.services import components as component_service
from aisc_plugin_interface.models.evaluation_input import InputDefinition, InputType
from aisc_plugin_interface.adapters import BUILTIN_ADAPTERS, DataAdapter


def _component(**fields):
    defaults = dict(name="comp", description="", data="")
    defaults.update(fields)
    return AIComponent(**defaults)


def _slot(name, accepts, *, adapter=None, adapter_required=False, role="input"):
    return InputDefinition(
        name=name, label=name.title(), input_type=InputType.LLM, accepts=accepts,
        adapter=adapter, adapter_required=adapter_required, role=role,
    )


class PresetTestCase(SimpleTestCase):
    def test_llm_preset_fills_columns_and_config(self):
        component = _component()
        component_service.apply_preset(
            component, "llm",
            {"url": "https://models.example/v1", "model": "gpt-4o", "secret": "sk"},
        )
        self.assertEqual(component.component_type, AIComponentType.ENDPOINT)
        self.assertEqual(component.protocol, "openai-chat")
        self.assertEqual(component.adapter, "openai")
        self.assertEqual(component.url, "https://models.example/v1")
        self.assertEqual(component.adapter_config, {"model": "gpt-4o"})
        self.assertEqual(component.preset, "llm")

    def test_read_preset_never_returns_the_secret(self):
        component = _component()
        component_service.apply_preset(
            component, "llm", {"url": "https://models.example/v1", "model": "m"}
        )
        read = component_service.read_preset(component)
        self.assertEqual(read["preset"], "llm")
        self.assertEqual(read["fields"]["url"], "https://models.example/v1")
        self.assertEqual(read["fields"]["model"], "m")
        # the secret field is not a component column and is never read back
        self.assertNotIn("secret", read["fields"])

    def test_unknown_preset_is_rejected(self):
        with self.assertRaises(ValueError):
            component_service.apply_preset(_component(), "nope", {})


class ComponentRolesTestCase(SimpleTestCase):
    def test_helper_roles_effectively_include_tool_without_expanding_stored_roles(self):
        self.assertEqual(set(component_roles.effective_roles(["judge"])), {"judge", "tool"})
        self.assertEqual(component_roles.effective_roles(["tool"]), ["tool"])
        self.assertEqual(component_roles.effective_roles(["assessed"]), ["assessed"])
        for role in component_roles.HELPER_ROLES:
            self.assertIn("tool", component_roles.effective_roles([role]))

    def test_roles_fit_uses_effective_roles(self):
        self.assertTrue(component_roles.roles_fit(["judge"], ["tool"]))
        self.assertTrue(component_roles.roles_fit(["judge"], ["tool", "judge"]))
        self.assertFalse(component_roles.roles_fit(["tool"], ["judge"]))
        self.assertFalse(component_roles.roles_fit(["assessed"], ["tool"]))

    def test_validate_tool_role_restricts_the_whole_tool_family_to_llm_endpoints(self):
        good = _component(
            component_type=AIComponentType.ENDPOINT, adapter="openai",
            protocol="openai-chat", url="https://models.example/v1",
        )
        for role in ("tool", *component_roles.HELPER_ROLES):
            component_roles.validate_tool_role(good, [role])

        dataset = _component(component_type=AIComponentType.DATASET)
        with self.assertRaises(ValueError) as caught:
            component_roles.validate_tool_role(dataset, ["attacker"])
        self.assertIn("attacker", str(caught.exception))

        no_url = _component(
            component_type=AIComponentType.ENDPOINT, adapter="openai",
            protocol="openai-chat", url="",
        )
        with self.assertRaises(ValueError) as caught:
            component_roles.validate_tool_role(no_url, ["grader"])
        self.assertIn("grader", str(caught.exception))


class SlotFitTestCase(SimpleTestCase):
    def test_an_openai_endpoint_fits_an_openai_chat_slot(self):
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        fits, adapters = component_service.slot_fit(
            _slot("s", ["openai-chat"]), component, list(BUILTIN_ADAPTERS)
        )
        self.assertTrue(fits)
        self.assertEqual(adapters, ["openai"])

    def test_a_csv_dataset_fits_a_records_slot(self):
        component = _component(component_type=AIComponentType.DATASET, format="csv")
        fits, adapters = component_service.slot_fit(
            _slot("s", ["records"], role="input"), component, list(BUILTIN_ADAPTERS)
        )
        self.assertTrue(fits)
        self.assertEqual(adapters, ["csv"])

    def test_a_model_does_not_fit_a_records_slot(self):
        component = _component(component_type=AIComponentType.MODEL, format="onnx")
        fits, _ = component_service.slot_fit(
            _slot("s", ["records"], role="input"), component, list(BUILTIN_ADAPTERS)
        )
        self.assertFalse(fits)


class _RemoteAdapter(DataAdapter):
    """A plugin-shipped reference adapter (the sibling ``aisc-plugin-example``'s
    ``remote`` adapter, ADR 0012): reads an ``hf``/``url`` descriptor and produces
    an ONNX session (or a table/records, when the slot wants those)."""

    id = "remote"
    label = "Remote (HF / URL)"
    version = "1"
    reads = ("hf", "url")
    produces = ("onnx-session", "table", "records")

    def load(self, source, produce):
        return source


class ReferenceAdapterTestCase(SimpleTestCase):
    def test_a_reference_hf_model_fits_an_onnx_slot(self):
        # A reference model carries format="hf" (not a file suffix); the
        # plugin-shipped remote adapter produces onnx-session, which the slot
        # accepts, so compat.data_fits selects it (ADR 0009/0012).
        component = _component(
            component_type=AIComponentType.MODEL, format="hf",
            data="", json_value={"repo_id": "acme/onnx"},
        )
        adapters = [*BUILTIN_ADAPTERS, _RemoteAdapter]
        fits, ids = component_service.slot_fit(
            _slot("s", ["onnx-session"]), component, adapters
        )
        self.assertTrue(fits)
        self.assertEqual(ids, ["remote"])

    def test_a_reference_url_model_fits_an_onnx_slot(self):
        component = _component(
            component_type=AIComponentType.MODEL, format="url",
            data="", json_value={"url": "https://example.test/model.onnx"},
        )
        adapters = [*BUILTIN_ADAPTERS, _RemoteAdapter]
        fits, ids = component_service.slot_fit(
            _slot("s", ["onnx-session"]), component, adapters
        )
        self.assertTrue(fits)
        self.assertEqual(ids, ["remote"])

    def test_a_reference_dataset_fits_a_records_slot(self):
        # The same adapter serves a remote dataset (it also produces table/records).
        component = _component(
            component_type=AIComponentType.DATASET, format="url",
            data="", json_value={"url": "https://example.test/data.csv"},
        )
        adapters = [*BUILTIN_ADAPTERS, _RemoteAdapter]
        fits, ids = component_service.slot_fit(
            _slot("s", ["records"], role="input"), component, adapters
        )
        self.assertTrue(fits)
        self.assertEqual(ids, ["remote"])

    def test_resolve_input_adapter_picks_the_reference_adapter(self):
        component = _component(
            component_type=AIComponentType.MODEL, format="hf",
            data="", json_value={"repo_id": "acme/onnx"},
        )
        adapters = [*BUILTIN_ADAPTERS, _RemoteAdapter]
        adapter, version, config = component_service.resolve_input_adapter(
            _slot("s", ["onnx-session"]), component, None, None, adapters
        )
        self.assertEqual(adapter, "remote")
        self.assertEqual(version, "1")
        self.assertEqual(config, {})

    def test_an_exact_reads_match_wins_for_a_reference_format(self):
        with patch.object(
            component_service, "installed_adapters",
            return_value=[*BUILTIN_ADAPTERS, _RemoteAdapter],
        ):
            self.assertEqual(component_service.resolve_data_adapter("url").id, "remote")
            self.assertEqual(component_service.resolve_data_adapter("hf").id, "remote")
            # ADR 0011 removed the `*` raw-file fallback: an unknown format is None.
            self.assertIsNone(component_service.resolve_data_adapter("kv"))


class ResolveDataAdapterTestCase(SimpleTestCase):
    """The data counterpart of resolve_endpoint_adapter (ADR 0009/0010)."""

    def _resolve(self, format, adapter_id=None, accepts=None):
        with patch.object(
            component_service, "installed_adapters", return_value=list(BUILTIN_ADAPTERS)
        ):
            return component_service.resolve_data_adapter(format, adapter_id, accepts)

    def test_the_format_picks_the_data_adapter(self):
        self.assertEqual(self._resolve("csv").id, "csv")
        self.assertEqual(self._resolve("tsv").id, "tsv")
        self.assertEqual(self._resolve("parquet").id, "parquet")
        self.assertEqual(self._resolve("onnx").id, "onnx")

    def test_an_unknown_format_has_no_adapter(self):
        # ADR 0011 removed the `file`/`json`/`jsonl` built-ins.
        self.assertIsNone(self._resolve("kv"))
        self.assertIsNone(self._resolve("jsonl"))
        self.assertIsNone(self._resolve("json"))
        self.assertIsNone(self._resolve(""))

    def test_an_explicit_adapter_id_wins(self):
        self.assertEqual(self._resolve("csv", "parquet").id, "parquet")
        self.assertIsNone(self._resolve("csv", "file"))  # removed id

    def test_accepts_filters_by_produced_value_type(self):
        # `csv` produces table/records; a records slot keeps it.
        self.assertEqual(self._resolve("csv", accepts={"records"}).id, "csv")
        # `onnx` produces onnx-session; no builtin reads `onnx` for records.
        self.assertIsNone(self._resolve("onnx", accepts={"records"}))


class RawFilePassthroughTestCase(SimpleTestCase):
    """A slot that accepts raw ``file`` bytes gets the bytes, not an adapter (ADR 0011)."""

    def test_an_unknown_format_fits_a_file_slot_with_no_adapter(self):
        component = _component(component_type=AIComponentType.DATASET, format="bin")
        fits, adapters = component_service.slot_fit(
            _slot("s", ["file"], role="input"), component, list(BUILTIN_ADAPTERS)
        )
        self.assertTrue(fits)
        self.assertEqual(adapters, [])

    def test_an_unknown_format_does_not_fit_a_records_slot(self):
        component = _component(component_type=AIComponentType.DATASET, format="bin")
        fits, adapters = component_service.slot_fit(
            _slot("s", ["records"], role="input"), component, list(BUILTIN_ADAPTERS)
        )
        self.assertFalse(fits)
        self.assertEqual(adapters, [])

    def test_a_file_slot_gets_the_raw_passthrough_adapter_id(self):
        component = _component(component_type=AIComponentType.DATASET, format="bin")
        adapter, version, config = component_service.resolve_input_adapter(
            _slot("s", ["file"], role="input"), component, None, None, list(BUILTIN_ADAPTERS)
        )
        self.assertEqual(adapter, "")
        self.assertEqual(config, {})

    def test_an_unknown_format_on_a_non_file_slot_is_a_clear_error(self):
        component = _component(component_type=AIComponentType.DATASET, format="bin")
        with self.assertRaises(ValueError) as ctx:
            component_service.resolve_input_adapter(
                _slot("s", ["records"], role="input"), component, None, None,
                list(BUILTIN_ADAPTERS),
            )
        self.assertIn("no adapter for format", str(ctx.exception))
        self.assertIn("bin", str(ctx.exception))


class ValidateDataConfigTestCase(SimpleTestCase):
    def test_a_data_adapter_config_is_validated_against_its_config(self):
        # An unknown key is rejected by the adapter's `extra="forbid"` Config;
        # an unknown adapter id is stored as given.
        with self.assertRaises(Exception):
            component_service.validate_config("csv", {"nope": 1})
        self.assertEqual(component_service.validate_config("no-such-adapter", {"a": 1}), {"a": 1})


class ResolveInputAdapterTestCase(SimpleTestCase):
    def test_the_first_fitting_adapter_is_the_default(self):
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        adapter, version, config = component_service.resolve_input_adapter(
            _slot("s", ["openai-chat"]), component, None, None, list(BUILTIN_ADAPTERS)
        )
        self.assertEqual(adapter, "openai")
        self.assertEqual(version, "1")
        self.assertEqual(config, {})

    def test_a_locked_slot_overrides_the_request(self):
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        adapter, _, _ = component_service.resolve_input_adapter(
            _slot("s", ["openai-chat"], adapter="openai", adapter_required=True),
            component, "a2a", None, list(BUILTIN_ADAPTERS),
        )
        self.assertEqual(adapter, "openai")

    def test_required_roles_must_all_be_present(self):
        slot = InputDefinition(
            name="s", label="S", input_type=InputType.LLM,
            accepts=["openai-chat"], roles=["tool", "judge"],
        )
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        with self.assertRaises(ValueError) as ctx:
            component_service.resolve_input_adapter(
                slot, component, None, None, list(BUILTIN_ADAPTERS),
                component_roles_list=["tool"],
            )
        self.assertIn("judge", str(ctx.exception))
        adapter, _, _ = component_service.resolve_input_adapter(
            slot, component, None, None, list(BUILTIN_ADAPTERS),
            component_roles_list=["tool", "judge"],
        )
        self.assertEqual(adapter, "openai")

    def test_helper_roles_satisfy_tool_family_requirements_at_evaluation_time(self):
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        slot = InputDefinition(
            name="s", label="S", input_type=InputType.LLM,
            accepts=["openai-chat"], roles=["tool", "judge"],
        )
        adapter, _, _ = component_service.resolve_input_adapter(
            slot, component, None, None, list(BUILTIN_ADAPTERS),
            component_roles_list=["judge"],
        )
        self.assertEqual(adapter, "openai")

        judge_slot = InputDefinition(
            name="s", label="S", input_type=InputType.LLM,
            accepts=["openai-chat"], roles=["judge"],
        )
        with self.assertRaises(ValueError) as ctx:
            component_service.resolve_input_adapter(
                judge_slot, component, None, None, list(BUILTIN_ADAPTERS),
                component_roles_list=["tool"],
            )
        self.assertIn("judge", str(ctx.exception))

    def test_a_slot_with_no_required_roles_accepts_any_compatible_component(self):
        slot = InputDefinition(
            name="s", label="S", input_type=InputType.LLM,
            accepts=["openai-chat"], roles=[],
        )
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        adapter, _, _ = component_service.resolve_input_adapter(
            slot, component, None, None, list(BUILTIN_ADAPTERS),
            component_roles_list=[],
        )
        self.assertEqual(adapter, "openai")

    def test_an_unfitting_request_is_refused(self):
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
        )
        with self.assertRaises(ValueError):
            component_service.resolve_input_adapter(
                _slot("s", ["openai-chat"]), component, "a2a", None,
                list(BUILTIN_ADAPTERS),
            )


class ProvenanceTestCase(SimpleTestCase):
    def test_provenance_has_no_secret_and_a_stable_hash(self):
        component = _component(
            component_type=AIComponentType.ENDPOINT, protocol="openai-chat",
            url="https://models.example/v1",
        )
        first = component_service.provenance_of(component, "openai", "1", {"model": "m"})
        second = component_service.provenance_of(component, "openai", "1", {"model": "m"})
        self.assertEqual(first, second)
        self.assertEqual(first["url"], "https://models.example/v1")
        self.assertEqual(first["adapter"], "openai")
        self.assertNotIn("secret", first)
        changed = component_service.provenance_of(component, "openai", "1", {"model": "other"})
        self.assertNotEqual(first["config_hash"], changed["config_hash"])
