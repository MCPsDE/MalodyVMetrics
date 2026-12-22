from __future__ import annotations

import base64
import hashlib
import json
import lzma
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from backend.app import scanner as scanner_module
from backend.app.modules import MODULE_IO_TYPES, ModuleRegistry
from backend.app.module_runtime import _validate_chart_result, parser_cache_key, resolve_stage_module
from backend.app.node_worker import NodeAlgorithmWorker, NodeWorkerTransportError
from backend.app.pipeline import _load_chart
from backend.app.scanner import (
    ScanCancelledError,
    _ScanCacheWriteBatch,
    _exclusion_reason,
    _iter_files,
    _prefetch_scan_cache_batch,
    _read_chart,
    _read_replay,
    _read_replay_metadata,
    _player_key,
    scan_directories,
)
from backend.app.store import CACHE_MISS, Store


def _varint(value: int) -> bytes:
    output = bytearray()
    while value > 0x7F:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def _proto_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _proto_bytes(field: int, value: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def _cstring(value: str) -> bytes:
    encoded = value.encode("ascii")
    return struct.pack("<i", len(encoded)) + encoded


def _legacy_mr(
    chart_hash: str,
    key_code: int = 10,
    client_version: int = 0x06070C,
    mods_mask: int = 0,
) -> bytes:
    version = client_version
    result = bytearray()
    result.extend(_cstring("mr format head"))
    result.extend(struct.pack("<I", version))
    result.extend(_cstring(chart_hash))
    result.extend(_cstring("4K"))
    result.extend(_cstring("Legacy"))
    result.extend(_cstring("Artist"))
    result.extend(struct.pack("<9I", 1000, 1, 1, 0, 0, 0, 0, mods_mask, 2))
    result.extend(_cstring("mr data"))
    result.extend(struct.pack("<i", 2))
    result.extend(struct.pack("<q", 0))
    result.extend(struct.pack("<iBB", 1000, 1, key_code))
    result.extend(struct.pack("<iBB", 1100, 2, key_code))
    result.extend(struct.pack("<i", 0))
    return bytes(result)


def _mrv(
    chart_hash: str,
    player_name: str,
    user_id: int,
    mods: int = 0,
    *,
    client_version: int | None = 0x06070C,
    judge_level: int = 2,
    pro_judge: bool = False,
    custom_judge: str = "",
    judge_settings: bytes | None = None,
    random_seed: int | None = None,
) -> bytes:
    score = (
        _proto_int(1, 0)
        + _proto_int(2, mods)
        + _proto_int(4, judge_level)
        + _proto_int(16, int(pro_judge))
        + _proto_bytes(17, custom_judge.encode("utf-8"))
    )
    result = (
        _proto_bytes(5, chart_hash.encode("ascii"))
        + _proto_bytes(6, player_name.encode("utf-8"))
        + _proto_int(7, user_id)
        + _proto_bytes(8, score)
    )
    if judge_settings is not None:
        result += _proto_bytes(10, judge_settings)
    if client_version is not None:
        result += _proto_int(13, client_version)
    if random_seed is not None:
        result += _proto_int(11, random_seed)
    return result


def _osr(chart_hash: str, mods: int, player_name: str = "Mania Player") -> bytes:
    def osu_string(value: str) -> bytes:
        encoded = value.encode("ascii")
        return b"\x0b" + _varint(len(encoded)) + encoded

    frames = lzma.compress(
        b"0|0|0|0,1000|1|0|0,50|0|0|0,-12345|0|0|0,",
        format=lzma.FORMAT_ALONE,
    )
    return (
        struct.pack("<Bi", 3, 20260101)
        + osu_string(chart_hash)
        + osu_string(player_name)
        + osu_string("score hash")
        + struct.pack("<6hihBi", 0, 0, 0, 1, 0, 0, 1_000_000, 1, 1, mods)
        + b"\x00"
        + struct.pack("<Qi", 638000000000000000, len(frames))
        + frames
        + struct.pack("<q", 42)
    )


def _write_python_module(
    root: Path,
    module_id: str,
    stage: str,
    source: str,
    parameters: dict[str, object] | None = None,
) -> Path:
    module_dir = root / module_id
    module_dir.mkdir()
    (module_dir / "manifest.json").write_text(
        json.dumps({
            "id": module_id,
            "name": module_id,
            "stage": stage,
            "version": "1.0",
            "input_type": MODULE_IO_TYPES[stage][0],
            "output_type": MODULE_IO_TYPES[stage][1],
            "language": "Python",
            "entrypoint": "plugin.py",
            "parameters": parameters or {},
        }),
        encoding="utf-8",
    )
    (module_dir / "plugin.py").write_text(source, encoding="utf-8")
    return module_dir


class ScannerTests(unittest.TestCase):
    def test_file_inventory_is_disk_backed_deduplicated_and_cleaned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            nested = root / "nested"
            nested.mkdir()
            (root / "first.mrv").touch()
            (nested / "second.mrv").touch()
            (nested / "ignored.dat").touch()

            inventory = _iter_files(
                [root, nested],
                {".mrv"},
                root,
            )
            inventory_directory = Path(inventory._temporary_directory.name)
            try:
                self.assertEqual(len(inventory), 2)
                self.assertEqual(
                    [path.name for path in inventory],
                    ["first.mrv", "second.mrv"],
                )
                self.assertTrue(inventory_directory.exists())
            finally:
                inventory.close()

            self.assertFalse(inventory_directory.exists())

    def test_file_inventory_cancellation_cleans_temporary_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.mkdir(exist_ok=True)
            temporary_directories: list[Path] = []
            temporary_directory_factory = tempfile.TemporaryDirectory

            def track_temporary_directory(*args: object, **kwargs: object) -> tempfile.TemporaryDirectory:
                temporary_directory = temporary_directory_factory(*args, **kwargs)
                temporary_directories.append(Path(temporary_directory.name))
                return temporary_directory

            with patch(
                "backend.app.scanner.tempfile.TemporaryDirectory",
                side_effect=track_temporary_directory,
            ):
                with self.assertRaises(ScanCancelledError):
                    _iter_files(
                        [root],
                        {".mrv"},
                        root,
                        cancel_requested=lambda: True,
                    )

            self.assertEqual(len(temporary_directories), 1)
            self.assertFalse(temporary_directories[0].exists())

    def test_scan_cancellation_closes_all_file_inventories(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            temporary_directories: list[Path] = []
            temporary_directory_factory = tempfile.TemporaryDirectory

            def track_temporary_directory(*args: object, **kwargs: object) -> tempfile.TemporaryDirectory:
                temporary_directory = temporary_directory_factory(*args, **kwargs)
                temporary_directories.append(Path(temporary_directory.name))
                return temporary_directory

            def cancel_after_enumeration(_: float, stage: str) -> None:
                if stage.startswith("目录清单完成"):
                    raise ScanCancelledError()

            with patch(
                "backend.app.scanner.tempfile.TemporaryDirectory",
                side_effect=track_temporary_directory,
            ):
                store = Store(root / "scan.sqlite3")
                try:
                    with self.assertRaises(ScanCancelledError):
                        scan_directories(
                            store,
                            [str(replay_root)],
                            [str(chart_root)],
                            cancel_after_enumeration,
                        )
                finally:
                    store.close()

            self.assertEqual(len(temporary_directories), 2)
            self.assertTrue(all(not directory.exists() for directory in temporary_directories))

    def test_scan_id_persists_output_in_batches_and_flushes_on_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            for index in range(257):
                (chart_root / f"chart-{index:03}.mc").write_bytes(chart_bytes)
                (replay_root / f"replay-{index:03}.mrv").write_bytes(
                    _mrv(chart_hash, "Batch Player", 7)
                )
            (chart_root / "bad-chart.mc").write_text("{", encoding="utf-8")
            (replay_root / "zz-bad-replay.mrv").write_bytes(b"\xff")

            store = Store(root / "scan.sqlite3")
            inventories: dict[str, dict[str, list[dict[str, object]]]] = {}
            chart_batch_sizes: list[int] = []
            file_batch_sizes: list[int] = []
            item_batch_sizes: list[int] = []
            chart_lookup_calls = [0]

            def clear_inventory(scan_id: str) -> None:
                inventories[scan_id] = {"charts": [], "files": [], "items": []}

            def put_charts(scan_id: str, records: list[dict[str, object]]) -> None:
                chart_batch_sizes.append(len(records))
                inventories[scan_id]["charts"].extend(dict(record) for record in records)

            def find_charts(scan_id: str, requested_hash: str) -> list[dict[str, object]]:
                chart_lookup_calls[0] += 1
                matches = [
                    record
                    for record in inventories[scan_id]["charts"]
                    if record["chart_hash"].casefold() == requested_hash
                ]
                return list(reversed(matches))

            def find_first_chart(
                scan_id: str,
                requested_hash: str,
                replay_source: str,
                replay_format: str,
            ) -> dict[str, object] | None:
                candidates = sorted(
                    enumerate(find_charts(scan_id, requested_hash)),
                    key=lambda entry: (entry[1].get("scan_order", entry[0]), entry[0]),
                )
                return next((
                    chart for _, chart in candidates
                    if chart.get("source") == replay_source
                    or (
                        replay_source == "malody"
                        and replay_format in {"mrv", "mr"}
                        and chart.get("source") == "osu"
                        and chart.get("mode") == 3
                        and chart.get("key_count") == 4
                    )
                ), None)

            def put_files(scan_id: str, records: list[dict[str, object]]) -> None:
                file_batch_sizes.append(len(records))
                inventories[scan_id]["files"].extend(dict(record) for record in records)

            def put_items(scan_id: str, records: list[dict[str, object]]) -> None:
                item_batch_sizes.append(len(records))
                inventories[scan_id]["items"].extend(dict(record) for record in records)

            store.clear_scan_inventory = clear_inventory
            store.put_scan_charts = put_charts
            store.find_scan_charts = find_charts
            store.find_first_scan_chart = find_first_chart
            store.put_scan_files = put_files
            store.put_scan_items = put_items
            try:
                result = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    scan_id="complete-scan",
                )
                self.assertEqual(result["files"], [])
                self.assertEqual(result["items"], [])
                self.assertEqual(result["inventory_storage_id"], "complete-scan")
                self.assertEqual(result["eligible_count"], 257)
                self.assertEqual(result["rejected_chart_count"], 1)
                self.assertEqual(chart_lookup_calls[0], 1)
                self.assertEqual(
                    [Path(item["chart_path"]).name for item in inventories["complete-scan"]["items"][:1]],
                    ["chart-000.mc"],
                )
                self.assertEqual(len(inventories["complete-scan"]["files"]), 259)
                self.assertEqual(chart_batch_sizes, [256, 1])
                self.assertEqual(file_batch_sizes, [256, 3])
                self.assertEqual(item_batch_sizes, [256, 1])
                self.assertTrue(all(size <= 256 for size in chart_batch_sizes + file_batch_sizes + item_batch_sizes))

                replay_seen = False

                def observe_first_replay(activity: dict[str, object]) -> None:
                    nonlocal replay_seen
                    if activity.get("stage") == "replay_parse":
                        replay_seen = True

                with self.assertRaises(ScanCancelledError):
                    scan_directories(
                        store,
                        [str(replay_root)],
                        [str(chart_root)],
                        scan_id="cancelled-scan",
                        cancel_requested=lambda: replay_seen,
                        activity=observe_first_replay,
                    )
                self.assertEqual(len(inventories["cancelled-scan"]["charts"]), 257)
                self.assertEqual(len(inventories["cancelled-scan"]["files"]), 2)
                self.assertEqual(len(inventories["cancelled-scan"]["items"]), 1)
                self.assertEqual(chart_lookup_calls[0], 2)
            finally:
                store.close()

    def test_custom_osu_parser_hashes_must_match_original_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_root = root / "modules"
            module_root.mkdir()
            chart_path = root / "sample.osu"
            chart_bytes = b"osu file bytes whose exact MD5 is authoritative"
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path = root / "sample.osr"
            replay_bytes = _osr(chart_hash, mods=0)
            replay_path.write_bytes(replay_bytes)
            wrong_hash = "0" * 32

            chart_source = (
                "def run(payload):\n"
                "    return {\n"
                "        'source': payload['source'],\n"
                "        'chart_hash': payload['parameters']['result_hash'],\n"
                "        'mode': 3,\n"
                "        'key_count': 4,\n"
                "        'notes': [{'id': 'n1', 'lane': 0, 'start_ms': 0, 'end_ms': 0}],\n"
                "        'timing_points': [{'offset_ms': 0, 'bpm': 120}],\n"
                "        'overall_difficulty': 8,\n"
                "        'osu_text': 'normalized chart',\n"
                "        'classifier_origin_ms': 0,\n"
                "    }\n"
            )
            replay_source = (
                "def run(payload):\n"
                "    return {\n"
                "        'source': payload['source'],\n"
                "        'format': payload['format'],\n"
                "        'chart_hash': payload['parameters']['result_hash'],\n"
                "        'player_name': 'Player',\n"
                "        'user_id': 1,\n"
                "        'mode': 3,\n"
                "        'mods': 0,\n"
                "    }\n"
            )
            mutating_replay_source = (
                "def run(payload):\n"
                "    payload['source'] = 'malody'\n"
                "    return {\n"
                "        'source': 'osu',\n"
                "        'format': 'osr',\n"
                "        'chart_hash': payload['parameters']['result_hash'],\n"
                "        'player_name': 'Player',\n"
                "        'user_id': 1,\n"
                "        'mode': 3,\n"
                "        'mods': 0,\n"
                "    }\n"
            )
            parameter_schema = {
                "result_hash": {"type": "string", "default": ""},
            }
            _write_python_module(
                module_root,
                "custom-osu-chart",
                "chart_parser",
                chart_source,
                parameter_schema,
            )
            _write_python_module(
                module_root,
                "custom-osu-replay",
                "replay_parser",
                replay_source,
                parameter_schema,
            )
            _write_python_module(
                module_root,
                "custom-osu-replay-mutating-source",
                "replay_parser",
                mutating_replay_source,
                parameter_schema,
            )
            registry = ModuleRegistry(module_root)
            trusted = {
                module_id: registry.create_trust_record(module_id)
                for module_id in (
                    "custom-osu-chart",
                    "custom-osu-replay",
                    "custom-osu-replay-mutating-source",
                )
            }

            def parser_payload(path: Path, content: bytes) -> dict[str, str]:
                file_format = path.suffix.casefold().lstrip(".")
                return {
                    "path": str(path),
                    "format": file_format,
                    "file_sha256": hashlib.sha256(content).hexdigest(),
                    "content_base64": base64.b64encode(content).decode("ascii"),
                    "source": "osu",
                }

            cases = (
                (
                    "chart_parser",
                    "custom-osu-chart",
                    chart_path,
                    chart_bytes,
                    "osu",
                    "与谱面文件 MD5 不匹配",
                ),
                (
                    "replay_parser",
                    "custom-osu-replay",
                    replay_path,
                    replay_bytes,
                    "osr",
                    "与 .osr 文件头中的谱面 MD5 不匹配",
                ),
            )
            for stage, module_id, path, content, file_format, error_text in cases:
                with self.subTest(stage=stage):
                    payload = parser_payload(path, content)
                    self.assertEqual(payload["format"], file_format)
                    wrong_parser = resolve_stage_module(
                        registry,
                        trusted,
                        None,
                        stage,
                        module_id,
                        {"result_hash": wrong_hash},
                    )
                    with self.assertRaisesRegex(ValueError, error_text):
                        wrong_parser["run"](payload)

                    correct_parser = resolve_stage_module(
                        registry,
                        trusted,
                        None,
                        stage,
                        module_id,
                        {"result_hash": chart_hash},
                    )
                    parsed = correct_parser["run"](payload)
                    self.assertEqual(parsed["chart_hash"], chart_hash)

            invalid_mode_bytes = b"\x00" + replay_bytes[1:]
            invalid_mode_parser = resolve_stage_module(
                registry,
                trusted,
                None,
                "replay_parser",
                "custom-osu-replay",
                {"result_hash": chart_hash},
            )
            with self.assertRaisesRegex(ValueError, r"\.osr 文件头 mode 必须为 3"):
                invalid_mode_parser["run"](parser_payload(replay_path, invalid_mode_bytes))

            mutating_parser = resolve_stage_module(
                registry,
                trusted,
                None,
                "replay_parser",
                "custom-osu-replay-mutating-source",
                {"result_hash": wrong_hash},
            )
            with self.assertRaisesRegex(ValueError, r"与 \.osr 文件头中的谱面 MD5 不匹配"):
                mutating_parser["run"](parser_payload(replay_path, replay_bytes))

    def test_scan_separates_rejected_replays_from_failed_chart_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            (replay_root / "broken.mrv").write_bytes(b"\xff")
            (chart_root / "broken.mc").write_text("{broken", encoding="utf-8")
            store = Store(root / "metrics.sqlite3")
            try:
                result = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        self.assertEqual(result["rejected_replay_count"], 1)
        self.assertEqual(result["rejected_chart_count"], 1)
        self.assertEqual(result["rejected_count"], 2)
        self.assertTrue(all(unit in {"回放文件", "谱面文件"} for unit in result["exclusion_units"].values()))

    def test_structurally_invalid_mc_isolated_from_other_scan_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            (chart_root / "malformed.mc").write_text("[]", encoding="utf-8")
            valid_chart = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }
            chart_bytes = json.dumps(valid_chart, separators=(",", ":")).encode("utf-8")
            (chart_root / "valid.mc").write_bytes(chart_bytes)
            (replay_root / "valid.mrv").write_bytes(
                _mrv(hashlib.md5(chart_bytes).hexdigest(), "Player", 1)
            )
            store = Store(root / "metrics.sqlite3")
            try:
                result = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        self.assertEqual(result["rejected_chart_count"], 1)
        self.assertEqual(result["matched_count"], 1)
        self.assertEqual(result["eligible_count"], 1)
        rejected_chart = next(item for item in result["files"] if item.get("chart_name") == "malformed.mc")
        self.assertEqual(rejected_chart["status"], "rejected")
        self.assertIn("Malody .mc root must be an object", rejected_chart["reason"])

    def test_scan_reuses_deterministic_parse_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            for name in ("malformed-a.mc", "malformed-b.mc"):
                (chart_root / name).write_bytes(b"{")
            non_four_key_chart = (
                b"osu file format v14\n[General]\nMode:3\n"
                b"[Difficulty]\nCircleSize:7\nOverallDifficulty:8\n[HitObjects]\n"
                b"64,192,1000,1,0,0:0:0:0:\n"
            )
            for name in ("non-four-key-a.osu", "non-four-key-b.osu"):
                (chart_root / name).write_bytes(non_four_key_chart)
            for name in ("malformed-a.mrv", "malformed-b.mrv"):
                (replay_root / name).write_bytes(b"\xff")

            store = Store(root / "metrics.sqlite3")
            try:
                with (
                    patch(
                        "backend.app.scanner.execute_chart_parser",
                        wraps=scanner_module.execute_chart_parser,
                    ) as chart_parser,
                    patch(
                        "backend.app.scanner.parse_replay_metadata_dict",
                        wraps=scanner_module.parse_replay_metadata_dict,
                    ) as replay_parser,
                ):
                    first_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
                    first_chart_parser_calls = chart_parser.call_count
                    first_replay_parser_calls = replay_parser.call_count
                    second_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])

                self.assertGreater(first_chart_parser_calls, 0)
                self.assertGreater(first_replay_parser_calls, 0)
                self.assertEqual(chart_parser.call_count, first_chart_parser_calls)
                self.assertEqual(replay_parser.call_count, first_replay_parser_calls)
            finally:
                store.close()

        self.assertEqual(first_scan["chart_count"], 4)
        self.assertEqual(first_scan["replay_count"], 2)
        self.assertEqual(first_scan["rejected_chart_count"], 4)
        self.assertEqual(first_scan["rejected_replay_count"], 2)
        self.assertEqual(first_scan["rejected_count"], 6)
        self.assertEqual(first_scan["exclusions"], second_scan["exclusions"])
        self.assertEqual(first_scan["rejected_chart_count"], second_scan["rejected_chart_count"])
        self.assertEqual(first_scan["rejected_replay_count"], second_scan["rejected_replay_count"])
        self.assertEqual(
            sum(reason.startswith("谱面解析失败：") for reason in first_scan["exclusions"]),
            2,
        )
        self.assertTrue(any("Only 4K osu!mania charts are supported" in reason for reason in first_scan["exclusions"]))
        self.assertTrue(any("not valid JSON" in reason for reason in first_scan["exclusions"]))
        self.assertTrue(any("Invalid .mrv protobuf" in reason for reason in first_scan["exclusions"]))

    def test_scan_prefetches_legacy_file_index_key_only_on_path_miss(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "sample.mc"
            chart_path.write_bytes(b"chart")
            store = Store(root / "metrics.sqlite3")
            module = {"identity": {"stage": "chart_parser"}}
            path_key = os.path.normcase(str(chart_path.resolve()))
            fingerprint = "a" * 64

            try:
                store.put_cache("file_index", path_key, {"format_version": 2})
                batch_store = _ScanCacheWriteBatch(store)
                with (
                    patch("backend.app.scanner.content_fingerprint_with_revision", return_value=(fingerprint, (1, 2, 3, 4), True)),
                    patch(
                        "backend.app.scanner._legacy_file_index_cache_key",
                        side_effect=AssertionError("legacy key should not be calculated on path-key hit"),
                    ),
                ):
                    _prefetch_scan_cache_batch(
                        batch_store,
                        [chart_path.resolve()],
                        module,
                        replay_metadata=False,
                    )

                with store._lock, store._connection:
                    store._connection.execute(
                        "DELETE FROM stage_cache WHERE stage=? AND cache_key=?",
                        ("file_index", path_key),
                    )
                legacy_key = hashlib.sha256(path_key.encode("utf-8")).hexdigest()
                store.put_cache("file_index", legacy_key, {"format_version": 2})
                batch_store = _ScanCacheWriteBatch(store)
                with (
                    patch("backend.app.scanner.content_fingerprint_with_revision", return_value=(fingerprint, (1, 2, 3, 4), True)),
                    patch(
                        "backend.app.scanner._legacy_file_index_cache_key",
                        wraps=scanner_module._legacy_file_index_cache_key,
                    ) as legacy_key_builder,
                ):
                    _prefetch_scan_cache_batch(
                        batch_store,
                        [chart_path.resolve()],
                        module,
                        replay_metadata=False,
                    )

                self.assertEqual(legacy_key_builder.call_count, 1)
                self.assertEqual(
                    batch_store.get_cache("file_index", legacy_key),
                    {"format_version": 2},
                )
            finally:
                store.close()

    def test_transient_parse_errors_are_not_cached_as_rejections(self) -> None:
        from backend.app.fingerprints import FileChangedDuringReadError

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "sample.mc"
            chart_path.write_bytes(b"chart")
            store = Store(root / "metrics.sqlite3")
            module = resolve_stage_module(ModuleRegistry(), {}, None, "chart_parser", "auto-chart-parser", {})
            payload = {
                "path": str(chart_path.resolve()),
                "format": "mc",
                "file_sha256": hashlib.sha256(b"chart").hexdigest(),
                "source": "malody",
            }
            cache_key = parser_cache_key(module, payload)
            try:
                for error in (
                    OSError("temporary read failure"),
                    FileChangedDuringReadError("file changed"),
                    NodeWorkerTransportError("worker disconnected"),
                ):
                    with self.subTest(error=type(error).__name__):
                        scanner_module._cache_parse_rejection(
                            store,
                            "chart_parse",
                            cache_key,
                            chart_path.resolve(),
                            (1, 2, 3, 4),
                            module,
                            error,
                        )
                        self.assertIs(store.get_cache("chart_parse", cache_key), CACHE_MISS)

                scanner_module._cache_parse_rejection(
                    store,
                    "chart_parse",
                    cache_key,
                    chart_path.resolve(),
                    (1, 2, 3, 4),
                    {"builtin": False},
                    ValueError("custom parser error can depend on external state"),
                )
                self.assertIs(store.get_cache("chart_parse", cache_key), CACHE_MISS)
            finally:
                store.close()

    def test_scan_reports_directory_enumeration_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            second_replay_root = root / "more-replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            second_replay_root.mkdir()
            chart_root.mkdir()
            for index in range(1100):
                (replay_root / f"ignore-{index}.dat").touch()
            for index in range(130):
                (second_replay_root / f"more-ignore-{index}.dat").touch()
            store = Store(root / "scan.sqlite3")
            progress: list[tuple[float, str]] = []
            try:
                scan_directories(
                    store,
                    [str(replay_root), str(second_replay_root)],
                    [str(chart_root)],
                    lambda percent, stage: progress.append((percent, stage)),
                )
            finally:
                store.close()

        enumeration_updates = [item for item in progress if "枚举" in item[1]]
        self.assertGreaterEqual(len(enumeration_updates), 2)
        self.assertTrue(any(percent == 5 for percent, _ in enumeration_updates))
        self.assertIn("已检查约 1230 个文件", enumeration_updates[-1][1])
        self.assertEqual(progress[-1], (100, "扫描完成"))
        self.assertTrue(all(
            current[0] >= previous[0]
            for previous, current in zip(progress, progress[1:])
        ))

    def test_scan_reports_fractional_processing_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            for index in range(3):
                (chart_root / f"malformed-{index}.mc").write_text("{", encoding="utf-8")
            store = Store(root / "scan.sqlite3")
            progress: list[tuple[float, str]] = []
            try:
                scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    lambda percent, stage: progress.append((percent, stage)),
                )
            finally:
                store.close()

        chart_updates = [percent for percent, stage in progress if stage.startswith("解析谱面")]
        self.assertEqual(len(chart_updates), 3)
        self.assertAlmostEqual(chart_updates[0], 6.0 + 88.0 / 3.0)
        self.assertNotEqual(chart_updates[0], round(chart_updates[0]))

    def test_player_identity_distinguishes_aliases_for_same_user_id(self) -> None:
        first = {"source": "malody", "player_name": "Alias One", "user_id": 1}
        second = {"source": "malody", "player_name": "Alias Two", "user_id": 1}
        self.assertNotEqual(_player_key(first), _player_key(second))

    def test_player_identity_groups_case_insensitive_alias_for_same_user_id(self) -> None:
        first = {"source": "malody", "player_name": "Same Name", "user_id": 1}
        second = {"source": "malody", "player_name": " same name ", "user_id": 1}
        self.assertEqual(_player_key(first), _player_key(second))

    def test_player_identity_distinguishes_same_names_by_user_id(self) -> None:
        first = {"source": "malody", "player_name": "Same Name", "user_id": 1}
        second = {"source": "malody", "player_name": "same name", "user_id": 2}
        self.assertNotEqual(_player_key(first), _player_key(second))

    def test_scan_pairs_chart_hash_and_excludes_unknown_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "sample.mc"
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()

            replay_files = {
                "first.mrv": _mrv(chart_hash, "Same Name", 1),
                "second.mrv": _mrv(chart_hash, "same name", 2),
                "unsupported.mrv": _mrv(chart_hash, "Modded", 3, mods=1 << 20),
                "unmatched.mrv": _mrv("0" * 32, "No Chart", 4),
            }
            for filename, data in replay_files.items():
                (replay_root / filename).write_bytes(data)

            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                )
            finally:
                store.close()

        self.assertEqual(scan["replay_count"], 4)
        self.assertEqual(scan["matched_count"], 3)
        self.assertEqual(scan["eligible_count"], 2)
        self.assertEqual(len(scan["items"]), 3)
        self.assertEqual(
            len({player["key"] for player in scan["players"] if player["name"].casefold() == "same name"}),
            2,
        )
        self.assertNotIn("Modded", {player["name"] for player in scan["players"]})
        eligible = [item for item in scan["items"] if item["eligible"]]
        self.assertEqual({Path(item["replay_path"]).name for item in eligible}, {"first.mrv", "second.mrv"})
        self.assertEqual(
            sum(not item["eligible"] and item["player_name"] == "Modded" for item in scan["items"]),
            1,
        )
        self.assertIn("包含不支持的 Mod", scan["exclusions"])
        self.assertFalse(any(Path(item["replay_path"]).name == "unmatched.mrv" for item in scan["items"]))
        self.assertEqual(
            scan["module_config"]["module_selection"],
            {
                "replay_parser": "auto-replay-parser",
                "chart_parser": "auto-chart-parser",
            },
        )

    def test_scan_reuses_canonical_paths_after_directory_enumeration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "sample.mc"
            replay_path = replay_root / "sample.mrv"
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            replay_path.write_bytes(_mrv(hashlib.md5(chart_bytes).hexdigest(), "Player", 1))

            store = Store(root / "metrics.sqlite3")
            try:
                with (
                    patch("backend.app.scanner._read_chart", wraps=_read_chart) as chart_reader,
                    patch(
                        "backend.app.scanner._read_replay_metadata",
                        wraps=_read_replay_metadata,
                    ) as replay_reader,
                ):
                    first_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
                    second_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

            expected_chart_path = str(chart_path.resolve())
            expected_replay_path = str(replay_path.resolve())
            self.assertEqual(chart_reader.call_count, 2)
            self.assertTrue(all(call.kwargs["path_is_resolved"] for call in chart_reader.call_args_list))
            self.assertEqual(replay_reader.call_count, 2)
            self.assertTrue(all(call.kwargs["path_is_resolved"] for call in replay_reader.call_args_list))
            self.assertEqual(first_scan, second_scan)
            self.assertEqual(first_scan["files"][0]["replay_path"], expected_replay_path)
            self.assertEqual(first_scan["files"][0]["chart_path"], expected_chart_path)
            self.assertEqual(first_scan["items"][0]["replay_path"], expected_replay_path)

    def test_scan_pairs_malody_replay_with_exact_hash_matched_four_key_osu_chart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_bytes = (
                b"osu file format v14\n"
                b"[General]\nMode:3\n"
                b"[Difficulty]\nCircleSize:4\nOverallDifficulty:8\n"
                b"[TimingPoints]\n0,500,4,1,0,100,1,0\n"
                b"[HitObjects]\n"
                b"64,192,1000,1,0,0:0:0:0:\n"
            )
            chart_path = chart_root / "imported-mania.osu"
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            (replay_root / "imported-mania.mrv").write_bytes(
                _mrv(chart_hash, "TestPlayer", 1693832)
            )

            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        self.assertEqual(scan["matched_count"], 1)
        self.assertEqual(scan["eligible_count"], 1)
        self.assertEqual(scan["players"][0]["key"], "malody:id:1693832:name:TestPlayerB")
        self.assertEqual(scan["players"][0]["user_id"], 1693832)
        self.assertEqual(scan["items"][0]["source"], "malody")
        self.assertEqual(Path(scan["items"][0]["chart_path"]).suffix, ".osu")

    def test_custom_mc_archive_chart_hash_is_inner_file_md5(self) -> None:
        chart_bytes = json.dumps({
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 1}],
        }, separators=(",", ":")).encode("utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "cached.mc_"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("cached.mc", chart_bytes)
            archive_bytes = archive_path.read_bytes()
        result = {
            "source": "malody",
            "mode": 0,
            "key_count": 4,
            "chart_hash": hashlib.md5(chart_bytes).hexdigest(),
            "notes": [{"id": "note-1", "lane": 1, "start_ms": 0, "end_ms": 0, "kind": "tap"}],
            "timing_points": [{"offset_ms": 0, "bpm": 120}],
            "overall_difficulty": 8,
            "osu_text": "osu file format v14\n",
            "classifier_origin_ms": 0,
        }
        payload = {
            "format": "mc_",
            "source": "malody",
            "path": str(archive_path),
            "file_sha256": hashlib.sha256(archive_bytes).hexdigest(),
        }

        validated = _validate_chart_result(result, payload, archive_bytes)

        self.assertEqual(validated["chart_hash"], hashlib.md5(chart_bytes).hexdigest())

    def test_scan_pairs_malody_replay_with_exact_hash_matched_mc_archive(self) -> None:
        chart_bytes = json.dumps({
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 1}],
        }, separators=(",", ":")).encode("utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            with zipfile.ZipFile(chart_root / "cached.mc_", "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("cached.mc", chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            (replay_root / "cached-chart.mrv").write_bytes(
                _mrv(chart_hash, "TestPlayer", 1693832)
            )
            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        self.assertEqual(scan["matched_count"], 1)
        self.assertEqual(scan["eligible_count"], 1)
        self.assertEqual(scan["items"][0]["chart_hash"], chart_hash)
        self.assertEqual(Path(scan["items"][0]["chart_path"]).suffix, ".mc_")

    def test_scan_uses_mrv_metadata_without_normalizing_replay_cells(self) -> None:
        chart_bytes = json.dumps({
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 1}],
        }, separators=(",", ":")).encode("utf-8")
        chart_hash = hashlib.md5(chart_bytes).hexdigest()
        hit_cell = _proto_bytes(31, _proto_int(1, 0) + _proto_int(2, 1) + _proto_int(3, 12))
        records = b"".join(
            _proto_bytes(9, _proto_int(1, index * 16) + _proto_int(2, index) + _proto_bytes(3, hit_cell))
            for index in range(500)
        )
        replay_bytes = (
            _proto_bytes(5, chart_hash.encode("ascii"))
            + _proto_bytes(6, b"Metadata Player")
            + _proto_int(7, 42)
            + _proto_bytes(8, _proto_int(1, 0) + _proto_int(2, 0))
            + records
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "chart.mc"
            replay_path = replay_root / "replay.mrv"
            chart_path.write_bytes(chart_bytes)
            replay_path.write_bytes(replay_bytes)
            store = Store(root / "metrics.sqlite3")
            try:
                with patch(
                    "backend.formats._normalize_mrv_proto_cell",
                    side_effect=AssertionError("scan metadata path must not expand cells"),
                ):
                    scan = scan_directories(store, [str(replay_root)], [str(chart_root)])

                module = resolve_stage_module(ModuleRegistry(), {}, None, "replay_parser", "auto-replay-parser", {})
                metadata = _read_replay_metadata(replay_path, store, module)
                self.assertEqual(metadata["player_name"], "Metadata Player")
                self.assertEqual(metadata["chart_hash"], chart_hash)
                self.assertEqual(metadata["records"], [])

                complete = _read_replay(replay_path, store, module)
                self.assertEqual(len(complete["records"]), 500)
                self.assertEqual(complete["records"][0]["cells"][0]["kind"], "hit_note")
            finally:
                store.close()

        self.assertEqual(scan["matched_count"], 1)
        self.assertEqual(scan["eligible_count"], 1)
        self.assertEqual(scan["players"][0]["name"], "Metadata Player")

    def test_scan_batches_metadata_cache_reads_and_invalidates_changed_replay(self) -> None:
        chart_bytes = json.dumps({
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 1}],
        }, separators=(",", ":")).encode("utf-8")
        chart_hash = hashlib.md5(chart_bytes).hexdigest()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            (chart_root / "chart.mc").write_bytes(chart_bytes)
            (replay_root / "first.mrv").write_bytes(_mrv(chart_hash, "First Player", 1))
            changed_replay = replay_root / "second.mrv"
            changed_replay.write_bytes(_mrv(chart_hash, "Second Player", 2))

            store = Store(root / "metrics.sqlite3")
            try:
                with (
                    patch.object(store, "get_cache_many", wraps=store.get_cache_many) as get_cache_many,
                    patch.object(
                        scanner_module,
                        "parse_replay_metadata_dict",
                        wraps=scanner_module.parse_replay_metadata_dict,
                    ) as parse_metadata,
                ):
                    first_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
                    cached_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])

                    metadata_batches = [
                        call.args[1]
                        for call in get_cache_many.call_args_list
                        if call.args[0] == "replay_metadata_parse"
                    ]
                    self.assertEqual([len(batch) for batch in metadata_batches], [2, 2])
                    self.assertEqual(parse_metadata.call_count, 2)
                    self.assertEqual(first_scan, cached_scan)

                    changed_replay.write_bytes(_mrv(chart_hash, "Updated Player", 3))
                    updated_scan = scan_directories(store, [str(replay_root)], [str(chart_root)])

                    self.assertEqual(parse_metadata.call_count, 3)
            finally:
                store.close()

        player_names = {player["name"] for player in updated_scan["players"]}
        self.assertEqual(player_names, {"First Player", "Updated Player"})
        self.assertEqual(updated_scan["eligible_count"], 2)

    def test_scan_allows_timing_neutral_malody_speed_and_death_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            (chart_root / "sample.mc").write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            for index, mods in enumerate((1 << 4, 1 << 5, 1 << 8, 1 << 9)):
                (replay_root / f"mod-{index}.mrv").write_bytes(
                    _mrv(chart_hash, "TestPlayer", 1693832, mods=mods)
                )
            (replay_root / "randomized.mrv").write_bytes(
                _mrv(chart_hash, "TestPlayer", 1693832, mods=1 << 1)
            )

            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        eligible = [item for item in scan["items"] if item["eligible"]]
        self.assertEqual(scan["eligible_count"], 4)
        self.assertEqual(len(eligible), 4)
        self.assertEqual(
            sum(item["reason"] == "包含不支持的 Mod" for item in scan["files"]),
            1,
        )

    def test_scan_allows_reproducible_mrv_note_transform_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path = chart_root / "sample.mc"
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()

            for mod_name, mod_bit in (
                ("taps", 1 << 14),
                ("holds", 1 << 15),
                ("luck", 1 << 1),
                ("thumb", 1 << 12),
                ("less", 1 << 13),
            ):
                (replay_root / f"{mod_name}.mrv").write_bytes(
                    _mrv(
                        chart_hash,
                        "TestPlayer",
                        1693832,
                        mods=mod_bit,
                        random_seed=4 if mod_name == "luck" else None,
                    )
                )

            legacy_path = replay_root / "legacy-taps.mr"
            legacy_path.write_bytes(_legacy_mr(chart_hash, mods_mask=1 << 14))
            legacy_confirmation = {
                "file_sha256": hashlib.sha256(legacy_path.read_bytes()).hexdigest(),
                "player_name": "Manual Legacy Player",
                "user_id": None,
                "identity_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            store = Store(root / "metrics.sqlite3")
            try:
                without_confirmation = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                )
                confirmed_scan = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={str(legacy_path.resolve()): legacy_confirmation},
                )
            finally:
                store.close()

        initial_files = {
            Path(item["replay_path"]).name: item
            for item in without_confirmation["files"]
        }
        confirmed_files = {
            Path(item["replay_path"]).name: item
            for item in confirmed_scan["files"]
        }
        self.assertTrue(initial_files["taps.mrv"]["eligible"])
        self.assertTrue(initial_files["holds.mrv"]["eligible"])
        self.assertEqual(
            initial_files["legacy-taps.mr"]["reason"],
            "旧 .mr 缺少玩家身份，需人工确认身份、Mod 与按键映射",
        )
        self.assertFalse(confirmed_files["legacy-taps.mr"]["eligible"])
        self.assertEqual(confirmed_files["legacy-taps.mr"]["reason"], "包含不支持的 Mod")
        for mod_name in ("luck", "thumb", "less"):
            with self.subTest(mod=mod_name):
                self.assertTrue(confirmed_files[f"{mod_name}.mrv"]["eligible"])

    def test_scan_eligibility_ignores_malody_client_versions_and_judgement_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            (chart_root / "sample.mc").write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            unusual_judgement = {
                "judge_level": 9,
                "pro_judge": True,
                "custom_judge": "custom-window",
                "judge_settings": _proto_int(2, 1) + _proto_int(3, 1) + _proto_int(4, 1),
            }
            versions = {
                "old.mrv": 0x06070B,
                "current.mrv": 0x060720,
                "new.mrv": 0x06072B,
            }
            for index, (filename, client_version) in enumerate(versions.items(), start=1):
                (replay_root / filename).write_bytes(
                    _mrv(
                        chart_hash,
                        f"Player {index}",
                        index,
                        client_version=client_version,
                        **unusual_judgement,
                    )
                )

            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        self.assertEqual(scan["matched_count"], 3)
        self.assertEqual(scan["eligible_count"], 3)
        self.assertEqual(scan["rejected_replay_count"], 0)
        self.assertEqual(scan["exclusions"], {})
        self.assertTrue(all(item["eligible"] for item in scan["items"]))

    def test_scan_accepts_unmodded_osr_and_counts_unsupported_osu_mod(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_bytes = (
                b"osu file format v14\n[General]\nMode:3\n[Difficulty]\nCircleSize:4\n"
                b"[HitObjects]\n64,192,1000,1,0,\n"
            )
            (chart_root / "sample.osu").write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            hidden_mod = 1 << 3
            (replay_root / "nomod.osr").write_bytes(_osr(chart_hash, mods=0))
            (replay_root / "hidden.osr").write_bytes(_osr(chart_hash, mods=hidden_mod))

            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        reason = "包含暂不支持的 osu! Mod"
        self.assertEqual(scan["matched_count"], 2)
        self.assertEqual(scan["eligible_count"], 1)
        self.assertEqual(scan["rejected_replay_count"], 1)
        self.assertEqual(
            {
                Path(item["replay_path"]).name: (item["eligible"], item["exclusion_reason"])
                for item in scan["items"]
            },
            {"nomod.osr": (True, None), "hidden.osr": (False, reason)},
        )
        self.assertEqual(scan["exclusions"], {reason: 1})
        self.assertEqual(scan["exclusion_units"], {reason: "回放文件"})

    def test_scan_excludes_blank_player_names_from_mrv_and_osr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            malody_chart = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [0, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            osu_chart = (
                b"osu file format v14\n[General]\nMode:3\n[Difficulty]\nCircleSize:4\n"
                b"[HitObjects]\n64,192,1000,1,0,\n"
            )
            (chart_root / "malody.mc").write_bytes(malody_chart)
            (chart_root / "osu.osu").write_bytes(osu_chart)
            (replay_root / "blank.mrv").write_bytes(
                _mrv(hashlib.md5(malody_chart).hexdigest(), "", 1)
            )
            (replay_root / "blank.osr").write_bytes(
                _osr(hashlib.md5(osu_chart).hexdigest(), mods=0, player_name="")
            )
            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(store, [str(replay_root)], [str(chart_root)])
            finally:
                store.close()

        reason = "回放缺少玩家名称"
        self.assertEqual(scan["matched_count"], 2)
        self.assertEqual(scan["eligible_count"], 0)
        self.assertEqual(scan["rejected_count"], 2)
        self.assertEqual(scan["rejected_replay_count"], 2)
        self.assertEqual(scan["exclusions"], {reason: 2})
        self.assertEqual(scan["exclusion_units"], {reason: "回放文件"})
        self.assertEqual(
            {
                Path(item["replay_path"]).suffix: (
                    item["eligible"],
                    item["player_key"],
                    item["exclusion_reason"],
                )
                for item in scan["items"]
            },
            {".mrv": (False, None, reason), ".osr": (False, None, reason)},
        )
        self.assertEqual(scan["players"], [])

    def test_scan_runs_trusted_custom_parsers_with_canonical_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            module_root = root / "modules"
            replay_root.mkdir()
            chart_root.mkdir()
            module_root.mkdir()
            chart_path = chart_root / "sample.mc"
            chart_bytes = b"custom chart content"
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            parser_calls = root / "chart-parser-calls.txt"
            (replay_root / "sample.mrv").write_bytes(b"custom replay content")

            chart_source = (
                "import base64\n"
                "import hashlib\n"
                "from pathlib import Path\n"
                "def run(payload):\n"
                f"    marker = Path({str(parser_calls)!r})\n"
                "    marker.write_text(marker.read_text() + 'x' if marker.exists() else 'x')\n"
                "    content = base64.b64decode(payload['content_base64'])\n"
                "    assert payload['parameters']['label'] == 'custom label'\n"
                "    return {\n"
                "        'source': payload['source'],\n"
                "        'chart_hash': hashlib.md5(content).hexdigest(),\n"
                "        'mode': 0,\n"
                "        'key_count': 4,\n"
                "        'notes': [{'id': 'custom-1', 'lane': 2, 'start_ms': 10, 'end_ms': 10, 'kind': 'tap'}],\n"
                "        'timing_points': [{'offset_ms': 0, 'bpm': 120}],\n"
                "        'overall_difficulty': 8,\n"
                "        'osu_text': 'custom osu chart',\n"
                "        'classifier_origin_ms': 10,\n"
                "    }\n"
            )
            replay_source = (
                "def run(payload):\n"
                "    assert payload['parameters']['player'] == 'trusted player'\n"
                "    return {\n"
                "        'source': payload['source'],\n"
                "        'format': payload['format'],\n"
                f"        'chart_hash': {chart_hash!r},\n"
                "        'player_name': payload['parameters']['player'],\n"
                "        'user_id': 52,\n"
                "        'mode': 0,\n"
                "        'mods': [],\n"
                "        'client_version': 0x06070C,\n"
                "        'score_summary': {'judge_level': 2, 'pro_judge': False, 'custom_judge': ''},\n"
                "        'judge_settings': None,\n"
                "    }\n"
            )
            _write_python_module(
                module_root,
                "custom-chart",
                "chart_parser",
                chart_source,
                {"label": {"type": "string", "default": "unset"}},
            )
            _write_python_module(
                module_root,
                "custom-replay",
                "replay_parser",
                replay_source,
                {"player": {"type": "string", "default": "unset"}},
            )
            registry = ModuleRegistry(module_root)
            trusted = {
                module_id: registry.create_trust_record(module_id)
                for module_id in ("custom-chart", "custom-replay")
            }
            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    module_registry=registry,
                    trusted_modules=trusted,
                    module_selection={
                        "replay_parser": "custom-replay",
                        "chart_parser": "custom-chart",
                    },
                    module_parameters={
                        "custom-chart": {"label": "custom label"},
                        "custom-replay": {"player": "trusted player"},
                    },
                )
                parser_module = resolve_stage_module(
                    registry,
                    trusted,
                    None,
                    "chart_parser",
                    "custom-chart",
                    {"label": "custom label"},
                )
                self.assertTrue(parser_calls.exists(), scan)
                parsed_again, _, _ = _load_chart(store, chart_path, parser_module)
                self.assertEqual(parser_calls.read_text(encoding="utf-8"), "x")
                self.assertEqual(parsed_again["chart_hash"], chart_hash)

                updated_chart_bytes = b"updated custom chart content"
                old_parser_payload = {
                    "path": str(chart_path.resolve()),
                    "format": "mc",
                    "file_sha256": parsed_again["file_fingerprint"],
                    "source": "malody",
                }
                old_parser_key = parser_cache_key(parser_module, old_parser_payload)
                chart_path.write_bytes(updated_chart_bytes)
                with store._lock, store._connection:
                    store._connection.execute(
                        "DELETE FROM stage_cache WHERE stage=? AND cache_key=?",
                        ("chart_parse", old_parser_key),
                    )

                from backend.app.fingerprints import FileChangedDuringReadError
                from backend.app.scanner import execute_chart_parser

                racing_chart_bytes = b"chart changed during parser read"
                parser_races = []

                def mutate_before_parse(module, payload, **kwargs):
                    parser_races.append(payload["file_sha256"])
                    chart_path.write_bytes(racing_chart_bytes)
                    return execute_chart_parser(module, payload, **kwargs)

                with (
                    patch("backend.app.scanner.execute_chart_parser", side_effect=mutate_before_parse),
                    self.assertRaises(FileChangedDuringReadError),
                ):
                    _read_chart(chart_path, store, parser_module)
                self.assertEqual(len(parser_races), 1)

                chart_path.write_bytes(updated_chart_bytes)
                reparsed = _read_chart(chart_path, store, parser_module)
                self.assertEqual(reparsed["file_fingerprint"], hashlib.sha256(updated_chart_bytes).hexdigest())
                self.assertEqual(reparsed["chart_hash"], hashlib.md5(updated_chart_bytes).hexdigest())
                self.assertEqual(parser_calls.read_text(encoding="utf-8"), "xxx")

                cold_chart_bytes = b"cold chart data"
                chart_path.write_bytes(cold_chart_bytes)
                cold_parser_key = parser_cache_key(parser_module, {
                    "path": str(chart_path.resolve()),
                    "format": "mc",
                    "file_sha256": hashlib.sha256(cold_chart_bytes).hexdigest(),
                    "source": "malody",
                })
                file_index_key = str(chart_path.resolve()).casefold()
                with store._lock, store._connection:
                    store._connection.execute(
                        "DELETE FROM stage_cache WHERE (stage=? AND cache_key=?) OR (stage=? AND cache_key=?)",
                        ("file_index", file_index_key, "chart_parse", cold_parser_key),
                    )

                with (
                    patch("backend.app.scanner.execute_chart_parser", side_effect=mutate_before_parse),
                    self.assertRaises(FileChangedDuringReadError),
                ):
                    _read_chart(chart_path, store, parser_module)
                self.assertIs(store.get_cache("chart_parse", cold_parser_key), CACHE_MISS)

                chart_path.write_bytes(cold_chart_bytes)
                cold_reparsed = _read_chart(chart_path, store, parser_module)
                self.assertEqual(cold_reparsed["file_fingerprint"], hashlib.sha256(cold_chart_bytes).hexdigest())
                self.assertEqual(cold_reparsed["chart_hash"], hashlib.md5(cold_chart_bytes).hexdigest())
            finally:
                store.close()

        self.assertEqual(scan["matched_count"], 1)
        self.assertEqual(scan["items"][0]["player_name"], "trusted player")
        self.assertEqual(
            scan["module_config"]["module_selection"]["chart_parser"],
            "custom-chart",
        )
        self.assertEqual(
            scan["module_config"]["module_parameters"]["custom-chart"],
            {"label": "custom label"},
        )
        self.assertEqual(
            scan["module_config"]["modules"]["chart_parser"]["identity"]["source_sha256"],
            trusted["custom-chart"]["source_sha256"],
        )

    def test_old_mr_requires_manual_identity_and_structure_then_becomes_a_player_sample(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "single-tap.mc"
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [2, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            replay_path = replay_root / "legacy.mr"
            replay_path.write_bytes(_legacy_mr(hashlib.md5(chart_bytes).hexdigest()))
            store = Store(root / "metrics.sqlite3")
            confirmation = {
                "file_sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest(),
                "player_name": "Manual Player",
                "user_id": None,
                "identity_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            try:
                initial = scan_directories(store, [str(replay_root)], [str(chart_root)])
                confirmed = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={str(replay_path.resolve()): confirmation},
                )
            finally:
                store.close()

        self.assertFalse(initial["items"][0]["eligible"])
        self.assertEqual(initial["players"], [])
        self.assertTrue(confirmed["items"][0]["eligible"])
        self.assertEqual(confirmed["players"][0]["name"], "Manual Player")
        self.assertEqual(confirmed["players"][0]["identity_source"], "manual")

    def test_old_mr_6_3_32_needs_no_judgement_window_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "single-tap.mc"
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [2, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            replay_path = replay_root / "ambiguous-6.3.32.mr"
            replay_path.write_bytes(_legacy_mr(
                hashlib.md5(chart_bytes).hexdigest(),
                client_version=0x060320,
            ))
            file_sha256 = hashlib.sha256(replay_path.read_bytes()).hexdigest()
            confirmation = {
                "file_sha256": file_sha256,
                "player_name": "Manual Player",
                "user_id": None,
                "identity_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            store = Store(root / "metrics.sqlite3")
            try:
                missing_choice = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={str(replay_path.resolve()): confirmation},
                )
                selected_rule = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={
                        str(replay_path.resolve()): {
                            **confirmation,
                            "miss_window_rule": "pre_fix",
                        },
                    },
                )
                selected_post_fix_rule = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={
                        str(replay_path.resolve()): {
                            **confirmation,
                            "miss_window_rule": "post_fix",
                        },
                    },
                )
                replay_path.write_bytes(_legacy_mr(
                    hashlib.md5(chart_bytes).hexdigest(),
                    key_code=20,
                    client_version=0x060320,
                ))
                changed_after_confirmation = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={
                        str(replay_path.resolve()): {
                            **confirmation,
                            "miss_window_rule": "pre_fix",
                        },
                    },
                )
            finally:
                store.close()

        self.assertTrue(missing_choice["files"][0]["eligible"])
        self.assertEqual(missing_choice["files"][0]["reason"], None)
        self.assertNotIn(
            "miss_window_rule",
            missing_choice["files"][0]["legacy_metadata"]["confirmation"],
        )
        self.assertTrue(selected_rule["files"][0]["eligible"])
        saved_confirmation = selected_rule["files"][0]["legacy_metadata"]["confirmation"]
        self.assertEqual(saved_confirmation["file_sha256"], file_sha256)
        self.assertEqual(saved_confirmation["miss_window_rule"], "pre_fix")
        self.assertTrue(selected_post_fix_rule["files"][0]["eligible"])
        self.assertEqual(
            selected_post_fix_rule["files"][0]["legacy_metadata"]["confirmation"]["miss_window_rule"],
            "post_fix",
        )
        self.assertFalse(changed_after_confirmation["files"][0]["eligible"])
        self.assertIn("文件内容已变化", changed_after_confirmation["files"][0]["reason"])

    def test_javascript_chart_request_error_rejects_only_that_chart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            module_root = root / "modules"
            replay_root.mkdir()
            chart_root.mkdir()
            module_root.mkdir()
            (chart_root / "sample.mc").write_bytes(b"javascript chart")
            (chart_root / "bad-chart.mc").write_bytes(b"invalid chart for plugin")
            module_dir = module_root / "javascript-chart"
            module_dir.mkdir()
            (module_dir / "manifest.json").write_text(
                json.dumps({
                    "id": "javascript-chart",
                    "name": "JavaScript chart parser",
                    "stage": "chart_parser",
                    "version": "1.0",
                    "input_type": "ChartFilePayload",
                    "output_type": "CanonicalChart",
                    "language": "JavaScript",
                    "entrypoint": "plugin.mjs",
                }),
                encoding="utf-8",
            )
            (module_dir / "plugin.mjs").write_text(
                "import { createHash } from 'node:crypto';\n"
                "export function run(payload) {\n"
                "  if (payload.path.endsWith('bad-chart.mc')) throw new Error('Stacked note at 29743, column 2, coincides with 3');\n"
                "  const content = Buffer.from(payload.content_base64, 'base64');\n"
                "  return {\n"
                "    source: payload.source,\n"
                "    chart_hash: createHash('md5').update(content).digest('hex'),\n"
                "    mode: 0,\n"
                "    key_count: 4,\n"
                "    notes: [{ id: 'js-1', lane: 0, start_ms: 0, end_ms: 0, kind: 'tap' }],\n"
                "    timing_points: [{ offset_ms: 0, bpm: 120 }],\n"
                "    overall_difficulty: 8,\n"
                "    osu_text: 'javascript chart',\n"
                "    classifier_origin_ms: 0,\n"
                "  };\n"
                "}\n",
                encoding="utf-8",
            )
            registry = ModuleRegistry(module_root)
            trusted = {
                "javascript-chart": registry.create_trust_record("javascript-chart"),
            }
            worker = NodeAlgorithmWorker()
            worker.modules_root = module_root
            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    module_registry=registry,
                    trusted_modules=trusted,
                    module_selection={"chart_parser": "javascript-chart"},
                    node_worker=worker,
                )
            finally:
                worker.stop()
                store.close()

        self.assertEqual(scan["chart_count"], 2)
        self.assertEqual(scan["rejected_chart_count"], 1)
        self.assertEqual(len(scan["files"]), 1)
        bad_chart = next(item for item in scan["files"] if item.get("chart_name") == "bad-chart.mc")
        self.assertEqual(bad_chart["status"], "rejected")
        self.assertIn("Stacked note at 29743", bad_chart["reason"])
        self.assertEqual(
            scan["module_config"]["modules"]["chart_parser"]["id"],
            "javascript-chart",
        )

    def test_parser_source_change_invalidates_parse_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            module_root = root / "modules"
            replay_root.mkdir()
            chart_root.mkdir()
            module_root.mkdir()
            chart_path = chart_root / "sample.mc"
            chart_path.write_bytes(b"same chart content")
            marker = root / "calls.txt"

            def parser_source(overall_difficulty: int) -> str:
                return (
                    "import base64\n"
                    "import hashlib\n"
                    "from pathlib import Path\n"
                    f"marker = Path({str(marker)!r})\n"
                    "def run(payload):\n"
                    "    marker.write_text(marker.read_text() + 'x' if marker.exists() else 'x')\n"
                    "    content = base64.b64decode(payload['content_base64'])\n"
                    "    return {\n"
                    "        'source': payload['source'],\n"
                    "        'chart_hash': hashlib.md5(content).hexdigest(),\n"
                    "        'mode': 0,\n"
                    "        'key_count': 4,\n"
                    "        'notes': [{'id': 'n1', 'lane': 0, 'start_ms': 0, 'end_ms': 0}],\n"
                    "        'timing_points': [{'offset_ms': 0, 'bpm': 120}],\n"
                    f"        'overall_difficulty': {overall_difficulty},\n"
                    "        'osu_text': 'chart',\n"
                    "        'classifier_origin_ms': 0,\n"
                    "    }\n"
                )

            module_dir = _write_python_module(
                module_root,
                "changing-chart",
                "chart_parser",
                parser_source(8),
            )
            registry = ModuleRegistry(module_root)
            store = Store(root / "metrics.sqlite3")

            def scan_with_trust(trust_record: dict[str, str]) -> None:
                scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    module_registry=registry,
                    trusted_modules={"changing-chart": trust_record},
                    module_selection={"chart_parser": "changing-chart"},
                )

            try:
                first_trust = registry.create_trust_record("changing-chart")
                scan_with_trust(first_trust)
                scan_with_trust(first_trust)
                self.assertEqual(marker.read_text(encoding="utf-8"), "x")

                (module_dir / "plugin.py").write_text(parser_source(9), encoding="utf-8")
                changed_trust = registry.create_trust_record("changing-chart")
                scan_with_trust(changed_trust)
                self.assertEqual(marker.read_text(encoding="utf-8"), "xx")
            finally:
                store.close()

    def test_old_mr_requires_manual_assignment_and_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "single-tap.mc"
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [2, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            replay_path = replay_root / "legacy.mr"
            replay_path.write_bytes(_legacy_mr(hashlib.md5(chart_bytes).hexdigest()))
            store = Store(root / "metrics.sqlite3")
            confirmation = {
                "file_sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest(),
                "player_name": "Manual Player",
                "user_id": None,
                "identity_confirmed": True,
                "judge_level_c_confirmed": True,
                "pro_judge": False,
                "no_custom_judge_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            try:
                initial = scan_directories(store, [str(replay_root)], [str(chart_root)])
                confirmed = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={str(replay_path.resolve()): confirmation},
                )
            finally:
                store.close()

        self.assertFalse(initial["items"][0]["eligible"])
        self.assertEqual(initial["players"], [])
        self.assertTrue(confirmed["items"][0]["eligible"])
        self.assertEqual(confirmed["players"][0]["name"], "Manual Player")
        self.assertEqual(confirmed["players"][0]["identity_source"], "manual")

    def test_old_mr_confirmation_is_bound_to_replay_file_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_root = root / "replays"
            chart_root = root / "charts"
            replay_root.mkdir()
            chart_root.mkdir()
            chart_path = chart_root / "single-tap.mc"
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [2, 0, 1], "column": 0}],
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            replay_path = replay_root / "legacy.mr"
            replay_path.write_bytes(_legacy_mr(hashlib.md5(chart_bytes).hexdigest()))
            confirmation = {
                "file_sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest(),
                "player_name": "Manual Player",
                "user_id": None,
                "identity_confirmed": True,
                "judge_level_c_confirmed": True,
                "pro_judge": False,
                "no_custom_judge_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            replay_path.write_bytes(_legacy_mr(hashlib.md5(chart_bytes).hexdigest(), key_code=20))
            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(
                    store,
                    [str(replay_root)],
                    [str(chart_root)],
                    legacy_confirmations={str(replay_path.resolve()): confirmation},
                )
            finally:
                store.close()

        self.assertFalse(scan["items"][0]["eligible"])
        self.assertIn("文件内容已变化", scan["files"][0]["reason"])
        self.assertEqual(scan["players"], [])


if __name__ == "__main__":
    unittest.main()
