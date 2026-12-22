from __future__ import annotations

import hashlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import backend.app.baka_toolkit as baka_toolkit_module
from backend.app.baka_toolkit import BakaToolkit, BakaToolkitError


class BakaToolkitImportIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        original_meta_path = list(sys.meta_path)
        self.addCleanup(lambda: sys.meta_path.__setitem__(slice(None), original_meta_path))
        self.enterContext(patch.dict(sys.modules))
        for module_name in list(sys.modules):
            if module_name == baka_toolkit_module._PACKAGE_NAME or module_name.startswith(
                f"{baka_toolkit_module._PACKAGE_NAME}."
            ):
                sys.modules.pop(module_name, None)
        self.enterContext(patch.object(baka_toolkit_module, "_SOURCE_SNAPSHOTS", {}))
        self.enterContext(patch.object(baka_toolkit_module, "_SOURCE_FINDER", None))

    def _source_tree(self, root: Path) -> tuple[dict[str, types.ModuleType], object]:
        source_modules = {
            module_name: relative_path
            for relative_path, module_name in baka_toolkit_module._SOURCE_MODULE_PATHS.items()
        }
        for relative_path in baka_toolkit_module._SOURCE_FILE_PATHS:
            path = root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"source A: {relative_path}\n", encoding="utf-8")

        fake_modules: dict[str, types.ModuleType] = {}
        for module_name, relative_path in source_modules.items():
            module = types.ModuleType(module_name)
            module_path = root / relative_path
            module.__file__ = str(module_path)
            module.__baka_source_sha256__ = hashlib.sha256(module_path.read_bytes()).hexdigest()
            fake_modules[module_name] = module

        parser = fake_modules[f"{baka_toolkit_module._PACKAGE_NAME}.parser.osu_file_parser"]
        parser.osu_file = parser.NOTE_NORMAL = parser.NOTE_HOLD_HEAD = parser.NOTE_HOLD_TAIL = object
        fake_modules[f"{baka_toolkit_module._PACKAGE_NAME}.parser.osr_file_parser"].osr_file = object
        fake_modules[f"{baka_toolkit_module._PACKAGE_NAME}.parser.ruleset_file_parser"].ruleset_file = object
        fake_modules[
            f"{baka_toolkit_module._PACKAGE_NAME}.algorithm.matching.matching"
        ].match_notes_and_presses = object
        fake_modules[
            f"{baka_toolkit_module._PACKAGE_NAME}.algorithm.scoring.score"
        ].get_score_result = object

        class FakeBakaScoreSpec:
            def __init__(self, **parameters: object) -> None:
                self.parameters = parameters

        def fake_compute_baka_score(payload: dict, spec: FakeBakaScoreSpec) -> dict:
            return {
                "status": "OK",
                "accuracy_fraction": 1.0,
                "note_count": payload["note_count"],
                "meta": {"algorithm_version": "test"},
            }

        def fake_baka_quadratic_accuracy(delta: object, miss_window_ms: float) -> float:
            return 1.0

        fake_modules[
            f"{baka_toolkit_module._PACKAGE_NAME}.algorithm.scoring.convert"
        ].compute_baka_score = fake_compute_baka_score
        fake_modules[
            f"{baka_toolkit_module._PACKAGE_NAME}.algorithm.scoring.convert"
        ]._baka_quadratic_accuracy = fake_baka_quadratic_accuracy
        fake_modules[
            f"{baka_toolkit_module._PACKAGE_NAME}.algorithm.scoring.ruleset"
        ].BakaScoreSpec = FakeBakaScoreSpec

        def mock_importer(module_name: str) -> types.ModuleType:
            module = fake_modules[module_name]
            sys.modules[module_name] = module
            return module

        return fake_modules, mock_importer

    def test_source_only_loader_does_not_create_or_update_pyc(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "module.py"
            source_path.write_text("loaded_value = 42\n", encoding="utf-8")
            pycache = root / "__pycache__"
            pycache.mkdir()
            cached_path = pycache / "module.cpython-test.pyc"
            cached_path.write_bytes(b"existing cache must remain untouched")
            original_cache_bytes = cached_path.read_bytes()
            original_cache_mtime = cached_path.stat().st_mtime_ns

            package = types.ModuleType(baka_toolkit_module._PACKAGE_NAME)
            package.__path__ = [str(root)]
            sys.modules[baka_toolkit_module._PACKAGE_NAME] = package
            finder = baka_toolkit_module._BakaSourceFinder(root)
            sys.meta_path.insert(0, finder)
            imported = baka_toolkit_module.importlib.import_module(
                f"{baka_toolkit_module._PACKAGE_NAME}.module"
            )

            self.assertEqual(imported.loaded_value, 42)
            self.assertEqual(
                imported.__baka_source_sha256__,
                hashlib.sha256(source_path.read_bytes()).hexdigest(),
            )
            self.assertEqual(cached_path.read_bytes(), original_cache_bytes)
            self.assertEqual(cached_path.stat().st_mtime_ns, original_cache_mtime)
            self.assertEqual(list(pycache.iterdir()), [cached_path])

    def test_new_toolkit_fails_closed_when_shared_modules_are_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_root = Path(temporary)
            _, mock_importer = self._source_tree(source_root)
            first_toolkit = BakaToolkit()
            first_toolkit.source_root = source_root
            second_toolkit = BakaToolkit()
            second_toolkit.source_root = source_root

            with patch.object(
                baka_toolkit_module.importlib,
                "import_module",
                side_effect=mock_importer,
            ):
                first_toolkit.modules()
                first_toolkit.fingerprint()
                first_toolkit.scoring_fingerprint()
                changed_source = source_root / "algorithm" / "scoring" / "score.py"
                changed_source.write_text("source B: scoring changed\n", encoding="utf-8")

                for operation in (
                    second_toolkit.fingerprint,
                    second_toolkit.scoring_fingerprint,
                    second_toolkit.modules,
                ):
                    with self.subTest(operation=operation.__name__):
                        with self.assertRaisesRegex(BakaToolkitError, "restart the service"):
                            operation()

    def test_repeated_modules_calls_use_verified_per_instance_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_root = Path(temporary)
            _, mock_importer = self._source_tree(source_root)
            toolkit = BakaToolkit()
            toolkit.source_root = source_root
            with patch.object(
                baka_toolkit_module.importlib,
                "import_module",
                side_effect=mock_importer,
            ):
                first_modules = toolkit.modules()
                with patch.object(
                    baka_toolkit_module,
                    "_current_source_snapshot",
                    wraps=baka_toolkit_module._current_source_snapshot,
                ) as snapshot_reader:
                    self.assertIs(toolkit.modules(), first_modules)
                    self.assertIs(toolkit.modules(), first_modules)
                    for _ in range(8):
                        toolkit.score_observations(
                            [{
                                "note_id": "tap-1",
                                "kind": "tap",
                                "matched": True,
                                "time_ms": 100.0,
                                "delta_ms": 0.0,
                            }],
                            miss_window_ms=100.0,
                            include_ln_tails=False,
                        )
                self.assertEqual(snapshot_reader.call_count, 0)

    def test_same_instance_rejects_ruleset_template_changes_during_alignment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_root = Path(temporary)
            _, mock_importer = self._source_tree(source_root)
            toolkit = BakaToolkit()
            toolkit.source_root = source_root
            with patch.object(
                baka_toolkit_module.importlib,
                "import_module",
                side_effect=mock_importer,
            ):
                original_fingerprint = toolkit.fingerprint()
                modules = toolkit.modules()

            template_path = source_root / baka_toolkit_module._OSU_RULESET_TEMPLATE_PATH
            original_template = template_path.read_bytes()
            chart_path = source_root / "test.osu"
            replay_path = source_root / "test.osr"
            chart_path.write_bytes(b"temporary chart")
            replay_path.write_bytes(b"temporary replay")
            chart_hash = hashlib.md5(chart_path.read_bytes()).hexdigest()

            class FakeChart:
                def __init__(self, _path: str) -> None:
                    self.status = "OK"
                    self.column_count = 4
                    self.GameMode = "3"
                    self.od = 8.0

                def process(self) -> None:
                    pass

            class FakeReplay:
                def __init__(self, _path: str) -> None:
                    self.status = "OK"
                    self.game_mode = 3
                    self.beatmap_hash = chart_hash
                    self.gekis = 0
                    self.number_300s = 0
                    self.katus = 0
                    self.number_100s = 0
                    self.number_50s = 0
                    self.misses = 0

                def process(self) -> None:
                    pass

            ruleset = types.SimpleNamespace(status="OK", errors=[])
            mutation_stage = ["before_ruleset_load"]
            ruleset_calls: list[object] = []
            matcher_calls: list[object] = []

            def mutate_template() -> None:
                template_path.write_bytes(f"changed:{mutation_stage[0]}".encode("utf-8"))

            def load_ruleset(arguments: object) -> types.SimpleNamespace:
                ruleset_calls.append(arguments)
                if mutation_stage[0] == "ruleset_load":
                    mutate_template()
                return ruleset

            def match_replay(*_args: object, **_kwargs: object) -> dict[str, object]:
                matcher_calls.append(None)
                if mutation_stage[0] == "matching":
                    mutate_template()
                return {"status": "OK", "matched_events": []}

            modules.update({
                "osu_file": FakeChart,
                "osr_file": FakeReplay,
                "ruleset_file": load_ruleset,
                "match_notes_and_presses": match_replay,
            })
            toolkit._modules = modules

            mutate_template()
            self.assertEqual(toolkit.fingerprint(), original_fingerprint)
            with self.assertRaisesRegex(BakaToolkitError, "restart the service"):
                toolkit.align_osu_replay(chart_path, replay_path)
            self.assertEqual(ruleset_calls, [])
            template_path.write_bytes(original_template)

            mutation_stage[0] = "ruleset_load"
            with self.assertRaisesRegex(BakaToolkitError, "restart the service"):
                toolkit.align_osu_replay(chart_path, replay_path)
            self.assertEqual(len(ruleset_calls), 1)
            self.assertEqual(matcher_calls, [])
            template_path.write_bytes(original_template)

            mutation_stage[0] = "matching"
            with self.assertRaisesRegex(BakaToolkitError, "restart the service"):
                toolkit.align_osu_replay(chart_path, replay_path)
            self.assertEqual(len(ruleset_calls), 2)
            self.assertEqual(len(matcher_calls), 1)

    def test_ruleset_template_snapshot_hash_is_reused_until_file_revision_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_root = Path(temporary)
            _, mock_importer = self._source_tree(source_root)
            toolkit = BakaToolkit()
            toolkit.source_root = source_root
            with patch.object(
                baka_toolkit_module.importlib,
                "import_module",
                side_effect=mock_importer,
            ):
                toolkit.modules()

            with patch.object(
                toolkit,
                "_validate_source_snapshot",
                return_value=toolkit._verified_source_snapshot,
            ), patch.object(
                baka_toolkit_module.hashlib,
                "sha256",
                wraps=baka_toolkit_module.hashlib.sha256,
            ) as digest:
                for _ in range(5):
                    toolkit._validate_ruleset_template_snapshot()
                self.assertEqual(digest.call_count, 1)

                template_path = source_root / baka_toolkit_module._OSU_RULESET_TEMPLATE_PATH
                template_path.write_text("template changed", encoding="utf-8")
                with self.assertRaisesRegex(BakaToolkitError, "restart the service"):
                    toolkit._validate_ruleset_template_snapshot()
                self.assertEqual(digest.call_count, 2)


if __name__ == "__main__":
    unittest.main()
