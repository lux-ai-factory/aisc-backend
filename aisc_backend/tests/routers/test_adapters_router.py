from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.routers.adapters import router


client = TestAsyncClient(router)


class AdaptersRouterTestCase(TestCase):
    async def test_the_catalogue_lists_the_builtin_library(self):
        res = await client.get("/adapters")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["abi_version"], "2")
        builtin = body["packages"]["aisc-plugin-interface"]
        entry = next(iter(builtin.values()))
        ids = {a["id"] for a in entry["adapters"]}
        # ADR 0011 + ADRs 0014/0018: the standard library is the readers
        # (csv/tsv/parquet/onnx), the translators (openai/rest/a2a) and the
        # sources (upload/url).
        self.assertEqual(
            ids,
            {"csv", "tsv", "parquet", "onnx", "openai", "rest", "a2a", "upload", "url"},
        )
        self.assertEqual(entry["source"], "builtin")
        # ADR 0010: every adapter manifest declares its form (`inputs`).
        openai = next(a for a in entry["adapters"] if a["id"] == "openai")
        targets = {i["key"]: i["target"] for i in openai["inputs"]}
        self.assertEqual(targets.get("model"), "config")
        # ADR 0017: the target url/secret live on the `url` source, not the translator.
        url = next(a for a in entry["adapters"] if a["id"] == "url")
        url_targets = {i["key"]: i["target"] for i in url["inputs"]}
        self.assertEqual(url_targets.get("url"), "url")
        self.assertEqual(url_targets.get("secret"), "secret")

    async def test_the_catalogue_lists_the_protocol_registry(self):
        # The protocols a component may be configured with (ADR 0009).
        res = await client.get("/adapters")
        self.assertEqual(res.status_code, 200, res.text)
        protocols = {p["id"]: p for p in res.json()["protocols"]}
        self.assertLessEqual({"openai-chat", "agent", "oip-v2", "rest"}, set(protocols))
        self.assertTrue(protocols["openai-chat"]["face"])
        self.assertTrue(protocols["agent"]["face"])
        self.assertFalse(protocols["rest"]["face"])
        self.assertTrue(protocols["openai-chat"]["label"])

    async def test_presets_include_the_standard_forms(self):
        res = await client.get("/presets")
        self.assertEqual(res.status_code, 200, res.text)
        ids = {p["id"] for p in res.json()}
        # ADR 0011 removed the `model-api` preset (it pointed at the custom `oip`).
        self.assertLessEqual({"llm", "agent", "dataset", "model-file"}, ids)
        self.assertNotIn("model-api", ids)

    async def test_faces_declare_their_runtime_parameters(self):
        # ADR 0010: the face catalogue carries each face's run-time options.
        res = await client.get("/faces")
        self.assertEqual(res.status_code, 200, res.text)
        faces = {f["id"]: f for f in res.json()["faces"]}
        self.assertIn("openai-chat", faces)
        self.assertIn("agent", faces)
        openai_chat = {p["key"]: p for p in faces["openai-chat"]["parameters"]}
        self.assertIn("model", openai_chat)
        self.assertEqual(openai_chat["model"]["widget"], "model")
