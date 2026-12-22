from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi import HTTPException, Request

from backend.app.main import (
    app,
    get_module_candidates,
    get_modules,
    trust_module,
    untrust_module,
)
from backend.app.modules import (
    BUILTIN_MODULES,
    MODULE_IO_TYPES,
    ModuleRegistry,
    ModuleSecurityError,
    _cached_file_fingerprint,
    _cached_module_fingerprint,
    module_fingerprint,
)
from backend.app.module_runtime import _FILE_CONTENT_SHA256_VERIFIED, resolve_stage_module


class SettingsStore:
    def __init__(self) -> None:
        self.settings: dict[str, Any] = {}

    def get_setting(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def put_setting(self, key: str, value: Any) -> None:
        self.settings[key] = value


def request_with_origin(origin: str | None = None) -> Request:
    headers = [] if origin is None else [(b"origin", origin.encode("ascii"))]
    return Request({"type": "http", "headers": headers})


def write_module(root: Path, entrypoint: str = "plugin.py") -> Path:
    module_dir = root / "example-module"
    module_dir.mkdir(parents=True)
    (module_dir / "manifest.json").write_text(
        json.dumps({
            "id": "example-module",
            "name": "Example",
            "stage": "classifier",
            "version": "1.0",
            "input_type": "CanonicalChart",
            "output_type": "RawPatternIntervals",
            "language": "Python",
            "entrypoint": entrypoint,
        }),
        encoding="utf-8",
    )
    (module_dir / "plugin.py").write_text("VALUE = 42\n", encoding="utf-8")
    return module_dir


class ModuleRegistryTests(unittest.TestCase):
    def test_builtin_and_custom_modules_expose_stage_io_contracts(self) -> None:
        builtin_modules = ModuleRegistry().list_modules()
        for module in builtin_modules:
            expected_input, expected_output = MODULE_IO_TYPES[module["stage"]]
            self.assertEqual(module["input_type"], expected_input)
            self.assertEqual(module["output_type"], expected_output)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = write_module(root)
            registry = ModuleRegistry(root)
            candidate = registry.list_candidates()[0]

            self.assertEqual(candidate["input_type"], "CanonicalChart")
            self.assertEqual(candidate["output_type"], "RawPatternIntervals")
            self.assertTrue(candidate["loadable"])
            self.assertIsNotNone(registry.create_trust_record("example-module"))

    def test_custom_manifest_requires_matching_io_types_and_version(self) -> None:
        for field, value in (
            ("input_type", None),
            ("output_type", "Unknown"),
            ("version", ""),
        ):
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                module_dir = write_module(root)
                manifest_path = module_dir / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if value is None:
                    manifest.pop(field)
                else:
                    manifest[field] = value
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                registry = ModuleRegistry(root)
                candidate = registry.list_candidates()[0]

                self.assertFalse(candidate["loadable"])
                with self.assertRaises(ModuleSecurityError):
                    registry.create_trust_record("example-module")

    def test_custom_manifest_rejects_invalid_parameter_schema_before_trust(self) -> None:
        for schema, error_text in (
            ({"scale": {"type": "number", "min": 3, "max": 1, "default": 2}}, "范围无效"),
            ({"mode": {"type": "choice", "values": [1, 2], "default": True}}, "默认值必须属于"),
        ):
            with self.subTest(schema=schema), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                module_dir = write_module(root)
                manifest_path = module_dir / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["parameters"] = schema
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                registry = ModuleRegistry(root)

                candidate = registry.list_candidates()[0]

                self.assertFalse(candidate["loadable"])
                self.assertIn(error_text, candidate["load_error"])
                with self.assertRaises(ModuleSecurityError):
                    registry.create_trust_record("example-module")

    def test_untrusted_manifest_is_listed_as_candidate_but_never_executed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = write_module(root)
            marker = root / "executed.txt"
            (module_dir / "plugin.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\nVALUE = 42\n",
                encoding="utf-8",
            )
            registry = ModuleRegistry(root)

            candidates = registry.list_candidates()

            self.assertEqual(candidates[0]["id"], "example-module")
            self.assertFalse(candidates[0]["trusted"])
            self.assertNotIn("example-module", {item["id"] for item in registry.list_modules()})
            self.assertFalse(marker.exists())
            with self.assertRaises(PermissionError):
                registry.load_module("example-module", {})
            self.assertFalse(marker.exists())

            trust_record = registry.create_trust_record("example-module")
            loaded = registry.load_module("example-module", {"example-module": trust_record})

            self.assertIn("_malody_metrics_custom_example_module_", loaded.__name__)
            self.assertEqual(loaded.VALUE, 42)
            self.assertTrue(marker.exists())
            self.assertIn("example-module", {item["id"] for item in registry.list_modules({"example-module": trust_record})})

            registry.untrust_module("example-module")
            with self.assertRaises(PermissionError):
                registry.load_module("example-module", {})

    def test_source_changes_require_trust_again(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = write_module(root)
            registry = ModuleRegistry(root)
            trust_record = registry.create_trust_record("example-module")
            (module_dir / "plugin.py").write_text("VALUE = 43\n", encoding="utf-8")

            self.assertNotIn(
                "example-module",
                {item["id"] for item in registry.list_modules({"example-module": trust_record})},
            )
            with self.assertRaises(PermissionError):
                registry.load_module("example-module", {"example-module": trust_record})

    def test_entrypoint_cannot_escape_module_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = write_module(root, "../outside.py")
            (root / "outside.py").write_text("VALUE = 42\n", encoding="utf-8")
            registry = ModuleRegistry(root)

            self.assertFalse(registry.list_candidates()[0]["loadable"])
            with self.assertRaises(ValueError):
                registry.create_trust_record("example-module")
            self.assertTrue(module_dir.is_dir())

    def test_unsupported_module_stage_cannot_be_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = write_module(root)
            manifest_path = module_dir / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["stage"] = "not-a-parser"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            registry = ModuleRegistry(root)

            candidate = registry.list_candidates()[0]

            self.assertFalse(candidate["loadable"])
            with self.assertRaisesRegex(ModuleSecurityError, "阶段尚未开放"):
                registry.create_trust_record("example-module")

    def test_parser_stages_are_open_and_auto_adapters_are_registered(self) -> None:
        for stage in ("replay_parser", "chart_parser", "alignment", "segmenter", "selector"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                module_dir = write_module(root)
                manifest_path = module_dir / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["stage"] = stage
                manifest["input_type"], manifest["output_type"] = MODULE_IO_TYPES[stage]
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                registry = ModuleRegistry(root)

                self.assertTrue(registry.list_candidates()[0]["loadable"])
                self.assertIsNotNone(registry.create_trust_record("example-module"))

        auto_modules = {item["id"]: item for item in BUILTIN_MODULES}
        self.assertEqual(auto_modules["auto-replay-parser"]["stage"], "replay_parser")
        self.assertEqual(auto_modules["auto-chart-parser"]["stage"], "chart_parser")
        self.assertEqual(auto_modules["replay-alignment"]["stage"], "alignment")
        self.assertEqual(auto_modules["note-gap-segmenter"]["stage"], "segmenter")
        self.assertEqual(auto_modules["difficulty-rank-truncate"]["stage"], "selector")
        self.assertIn("parameters", auto_modules["auto-replay-parser"])
        self.assertIn("parameters", auto_modules["auto-chart-parser"])

    def test_resolved_custom_replay_parser_receives_parameters_and_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = write_module(root)
            manifest_path = module_dir / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["stage"] = "replay_parser"
            manifest["input_type"], manifest["output_type"] = MODULE_IO_TYPES["replay_parser"]
            manifest["parameters"] = {
                "player": {"type": "string", "default": "default player"},
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (module_dir / "plugin.py").write_text(
                "def run(payload):\n"
                "    return {\n"
                "        'source': payload['source'],\n"
                "        'format': payload['format'],\n"
                "        'chart_hash': '0123456789abcdef0123456789abcdef',\n"
                "        'player_name': payload['parameters']['player'],\n"
                "        'user_id': 7,\n"
                "        'mode': 0,\n"
                "        'mods': [],\n"
                "    }\n",
                encoding="utf-8",
            )
            registry = ModuleRegistry(root)
            trusted = {
                "example-module": registry.create_trust_record("example-module"),
            }
            resolved = resolve_stage_module(
                registry,
                trusted,
                None,
                "replay_parser",
                "example-module",
                {"player": "trusted parser"},
            )
            content = b"custom replay"
            payload = {
                "path": str(root / "sample.mrv"),
                "format": "mrv",
                "file_sha256": hashlib.sha256(content).hexdigest(),
                "content_base64": base64.b64encode(content).decode("ascii"),
                "source": "malody",
            }
            with patch(
                "backend.app.module_runtime.hashlib.sha256",
                wraps=hashlib.sha256,
            ) as digest:
                parsed = resolved["run"](
                    payload,
                    _verified_content_token=_FILE_CONTENT_SHA256_VERIFIED,
                )

        self.assertFalse(resolved["builtin"])
        self.assertEqual(resolved["id"], "example-module")
        self.assertEqual(resolved["identity"]["parameters"], {"player": "trusted parser"})
        self.assertEqual(parsed["player_name"], "trusted parser")
        self.assertEqual(parsed["source"], "malody")
        self.assertEqual(parsed["format"], "mrv")
        self.assertEqual(digest.call_count, 0)
        untrusted_payload = dict(payload)
        untrusted_payload["file_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "file_sha256 与内容不匹配"):
            resolved["run"](untrusted_payload)

    def test_module_root_symlink_cannot_redirect_outside_project_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            actual_root = parent / "outside-modules"
            actual_root.mkdir()
            write_module(actual_root)
            linked_root = parent / "modules"
            try:
                linked_root.symlink_to(actual_root, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"directory symlink is unavailable: {error}")

            registry = ModuleRegistry(linked_root)

            self.assertEqual(registry.list_candidates(), [])

    def test_builtin_module_selection_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            modules = ModuleRegistry(Path(temporary)).list_modules()

        self.assertEqual([item["id"] for item in modules], [item["id"] for item in BUILTIN_MODULES])
        self.assertTrue(all(item["enabled"] and item["trusted"] for item in modules))

    def test_module_fingerprint_reuses_file_hash_and_invalidates_modified_source(self) -> None:
        _cached_file_fingerprint.cache_clear()
        _cached_module_fingerprint.cache_clear()
        self.addCleanup(_cached_file_fingerprint.cache_clear)
        self.addCleanup(_cached_module_fingerprint.cache_clear)
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "module.py"
            source.write_text("VALUE = 1\n", encoding="utf-8")

            original = module_fingerprint({"id": "test"}, source)
            unchanged = module_fingerprint({"id": "test"}, source)

            self.assertEqual(original, unchanged)
            self.assertEqual(_cached_file_fingerprint.cache_info().misses, 1)
            self.assertEqual(_cached_file_fingerprint.cache_info().hits, 1)
            self.assertEqual(_cached_module_fingerprint.cache_info().misses, 1)
            self.assertEqual(_cached_module_fingerprint.cache_info().hits, 1)

            source.write_text("VALUE = 12345\n", encoding="utf-8")
            changed = module_fingerprint({"id": "test"}, source)

            self.assertNotEqual(changed, original)
            self.assertEqual(_cached_file_fingerprint.cache_info().misses, 2)
            self.assertEqual(_cached_module_fingerprint.cache_info().misses, 2)

    def test_trusted_javascript_entrypoint_is_returned_without_python_execution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_dir = root / "example-js"
            module_dir.mkdir()
            (module_dir / "manifest.json").write_text(json.dumps({
                "id": "example-js",
                "name": "Example JS",
                "stage": "classifier",
                "version": "1.0",
                "input_type": "CanonicalChart",
                "output_type": "RawPatternIntervals",
                "language": "JavaScript",
                "entrypoint": "plugin.mjs",
            }), encoding="utf-8")
            entrypoint = module_dir / "plugin.mjs"
            entrypoint.write_text("export function run(payload) { return payload; }\n", encoding="utf-8")
            registry = ModuleRegistry(root)
            trust_record = registry.create_trust_record("example-js")

            loaded = registry.load_module("example-js", {"example-js": trust_record})

            self.assertEqual(loaded["language"], "JavaScript")
            self.assertEqual(Path(loaded["entrypoint_path"]), entrypoint.resolve())


class ModuleTrustApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        write_module(self.root)
        self.original_registry = app.state.registry
        self.original_store = app.state.store
        app.state.registry = ModuleRegistry(self.root)
        app.state.store = SettingsStore()

    def tearDown(self) -> None:
        app.state.registry = self.original_registry
        app.state.store = self.original_store
        self.temporary.cleanup()

    def test_trust_and_untrust_require_allowed_origin_and_update_selectable_list(self) -> None:
        with self.assertRaises(HTTPException) as denied:
            trust_module("example-module", request_with_origin("https://attacker.invalid"))
        self.assertEqual(denied.exception.status_code, 403)
        self.assertNotIn("example-module", {item["id"] for item in get_modules()["modules"]})

        candidate = get_module_candidates()["modules"][0]
        self.assertFalse(candidate["trusted"])
        self.assertFalse(candidate["enabled"])

        trusted = trust_module("example-module", request_with_origin("http://127.0.0.1:8000"))
        self.assertTrue(trusted["module"]["trusted"])
        self.assertIn("example-module", {item["id"] for item in get_modules()["modules"]})

        untrusted = untrust_module("example-module", request_with_origin("http://localhost:8000"))
        self.assertFalse(untrusted["trusted"])
        self.assertNotIn("example-module", {item["id"] for item in get_modules()["modules"]})

    def test_untrust_rejects_disallowed_origin(self) -> None:
        with self.assertRaises(HTTPException) as denied:
            untrust_module("example-module", request_with_origin("http://remote.invalid:8000"))

        self.assertEqual(denied.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
