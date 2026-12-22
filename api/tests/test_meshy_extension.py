import base64
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import services.generator_registry as registry_module
from services.generators.base import GenerationCancelled


EXTENSION = Path(__file__).resolve().parents[2] / "examples" / "extensions" / "meshy"
SPEC = importlib.util.spec_from_file_location("meshy_example_generator", EXTENSION / "generator.py")
meshy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(meshy)

PNG = b"\x89PNG\r\n\x1a\nexample image"
GLB = b"glTF\x02\x00\x00\x00"


def response(body, headers=None):
    result = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
    result.headers = headers or {}
    return result


class MeshyExtensionDiscoveryTests(unittest.TestCase):
    def test_discovers_meshy_without_overriding_the_selected_local_generator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            extensions = root / "extensions"
            shutil.copytree(EXTENSION, extensions / "meshy")
            local = extensions / "z-local"
            local.mkdir()
            weights = root / "models" / "z-local" / "generate"
            weights.mkdir(parents=True)
            (weights / "model.bin").write_bytes(b"local weights")
            (local / "manifest.json").write_text(json.dumps({
                "id": "z-local",
                "name": "Local",
                "generator_class": "LocalGenerator",
                "nodes": [{"id": "generate", "input": "image", "output": "mesh"}],
            }), encoding="utf-8")
            (local / "generator.py").write_text(
                "from services.generators.base import BaseGenerator\n"
                "class LocalGenerator(BaseGenerator):\n"
                "    def load(self):\n"
                "        self._model = True\n",
                encoding="utf-8",
            )
            with mock.patch.multiple(
                registry_module, EXTENSIONS_DIR=extensions, MODELS_DIR=root / "models", WORKSPACE_DIR=root,
            ), mock.patch.dict("os.environ", {"SELECTED_MODEL_ID": "z-local/generate"}):
                registry = registry_module.GeneratorRegistry()
                try:
                    registry.initialize()
                    self.assertEqual(registry.load_errors(), {})
                    self.assertEqual(registry.get_active().MODEL_ID, "z-local/generate")
                    generator = registry.get_ready_generator("meshy/generate")
                    self.assertTrue(generator.is_downloaded())
                    self.assertTrue(generator.is_loaded())
                    texture = generator.params_schema()[0]
                    self.assertEqual((texture["id"], texture["type"], texture["default"]), ("should_texture", "select", "on"))
                    self.assertEqual(registry.get_active().MODEL_ID, "z-local/generate")
                finally:
                    registry._remove_legacy_paths()
                    sys.modules.pop("extensions.meshy.generator", None)
                    sys.modules.pop("extensions.z-local.generator", None)


class MeshyGenerationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.outputs = root / "collection"
        self.generator = meshy.MeshyGenerator(root / "models", self.outputs)
        self.open = self.enterContext(mock.patch.object(meshy, "urlopen"))
        self.sleep = self.enterContext(mock.patch.object(meshy.time, "sleep"))
        self.enterContext(mock.patch.dict("os.environ", {"MESHY_API_KEY": "test-key"}))

    def test_submits_then_polls_and_writes_the_glb(self):
        for params, texture in (({}, True), ({"should_texture": False}, False), ({"should_texture": "off"}, False)):
            with self.subTest(should_texture=texture):
                self.open.reset_mock()
                self.sleep.reset_mock()
                self.open.side_effect = [
                    response({"id": "test-id", "status": "PENDING", "progress": 0}, {"Retry-After": "2"}),
                    response({"status": "IN_PROGRESS", "progress": 54}),
                    response({"status": "SUCCEEDED", "output": {
                        "model_urls": {"glb": "https://assets.meshy.ai/model.glb"},
                    }}),
                    response(GLB),
                ]
                progress = mock.Mock()
                result = self.generator.generate(PNG, params, progress)
                self.assertEqual(result.parent, self.outputs)
                self.assertEqual(result.suffix, ".glb")
                self.assertEqual(result.read_bytes(), GLB)
                self.assertEqual([call.args[0] for call in progress.call_args_list], [0, 0, 54, 99, 100])
                self.assertEqual(self.sleep.call_args_list, [mock.call(2), mock.call(5)])
                create, poll, final_poll, download = [call.args[0] for call in self.open.call_args_list]
                self.assertEqual(create.get_method(), "POST")
                self.assertEqual(create.full_url, "https://api.meshy.ai/openapi/v2/image-to-3d")
                payload = json.loads(create.data)
                self.assertEqual(payload["ai_model"], "latest")
                self.assertEqual(payload["image_url"], "data:image/png;base64," + base64.b64encode(PNG).decode())
                self.assertIs(payload["should_texture"], texture)
                if texture:
                    self.assertEqual(payload["texture_model"], "meshy-7")
                else:
                    self.assertNotIn("texture_model", payload)
                for request in (poll, final_poll):
                    self.assertEqual(request.get_method(), "GET")
                    self.assertEqual(request.full_url, "https://api.meshy.ai/openapi/v2/tasks/test-id")
                for request in (create, poll, final_poll, download):
                    self.assertEqual(request.get_header("User-agent"), "modly-meshy-extension/0.1.0")
                for request in (create, poll, final_poll):
                    self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
                self.assertEqual(download.full_url, "https://assets.meshy.ai/model.glb")
                self.assertIsNone(download.get_header("Authorization"))

    def test_cancel_during_polling_stops_without_a_download(self):
        self.open.return_value = response({"id": "test-id", "status": "PENDING"})
        cancel = threading.Event()

        def progress(_, message):
            if message == "Generating with Meshy...":
                cancel.set()

        with self.assertRaises(GenerationCancelled):
            self.generator.generate(PNG, {}, progress, cancel)
        self.open.assert_called_once()
        self.assertFalse(self.outputs.exists())

    def test_missing_key_does_not_contact_meshy(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Set MESHY_API_KEY"):
                self.generator.generate(PNG, {})
        self.open.assert_not_called()

    def test_task_failure_reports_status_and_does_not_download(self):
        self.open.side_effect = [
            response({"id": "test-id", "status": "PENDING"}),
            response({"status": "FAILED", "task_error": {"message": "Image rejected: test-key"}}),
        ]
        with self.assertRaisesRegex(RuntimeError, r"Meshy task FAILED: Image rejected: \[redacted\]"):
            self.generator.generate(PNG, {})
        self.assertEqual(self.open.call_count, 2)
        self.assertFalse(self.outputs.exists())

    def test_missing_glb_url_does_not_download(self):
        self.open.return_value = response({"id": "test-id", "status": "SUCCEEDED", "output": {}})
        with self.assertRaisesRegex(RuntimeError, "valid GLB download URL"):
            self.generator.generate(PNG, {})
        self.open.assert_called_once()
        self.assertFalse(self.outputs.exists())

    def test_invalid_glb_does_not_leave_a_file(self):
        self.open.side_effect = [
            response({"id": "test-id", "status": "SUCCEEDED", "output": {
                "model_urls": {"glb": "https://assets.meshy.ai/model.glb"},
            }}),
            response(b"not a GLB"),
        ]
        with self.assertRaisesRegex(RuntimeError, "invalid GLB download"):
            self.generator.generate(PNG, {})
        self.assertEqual(list(self.outputs.iterdir()), [])
