from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app.adapters.osu import ReplayFormatError, render_osu_chart
from backend.app.node_worker import (
    NodeAlgorithmWorker,
    NodeWorkerInitializationError,
    NodeWorkerRequestError,
    NodeWorkerTransportError,
)

_REWORK_SOURCE_ROOT = NodeAlgorithmWorker().source_root


class NodeWorkerLifecycleTests(unittest.TestCase):
    def test_worker_stdin_uses_default_buffering_for_batch_writes(self) -> None:
        worker = NodeAlgorithmWorker()
        with patch(
            "backend.app.node_worker.subprocess.Popen",
            return_value=Mock(),
        ) as popen:
            worker._start_process(require_algorithm_source=False)

        self.assertEqual(popen.call_args.kwargs["bufsize"], -1)

    def test_parallel_batches_split_by_utf8_byte_budget_in_input_order(self) -> None:
        requests = [("classify", "谱" * 100, None) for _ in range(10)]
        encoded_request = json.dumps(
            {
                "id": "0" * 32,
                "op": "classify",
                "options": {},
                "osuText": "谱" * 100,
            },
            ensure_ascii=False,
            allow_nan=False,
        ) + "\n"
        byte_limit = len(encoded_request.encode("utf-8")) * 2
        worker = NodeAlgorithmWorker()
        worker.parallel_batch_character_limit = byte_limit
        partitions: list[list[int]] = []

        def run_partition(
            partition: list[tuple[int, str, int, bool]],
            partition_requests: list[tuple[str, str, dict[str, object] | None]],
            request_ids: list[str],
        ) -> list[int]:
            indexes = [index for index, _, _, _ in partition]
            partitions.append(indexes)
            sizes = [size for _, _, size, _ in partition]
            self.assertLessEqual(sum(sizes), byte_limit)
            self.assertEqual(
                sizes,
                [
                    len(encoded_request.encode("utf-8"))
                    for _, encoded_request, _, oversized in partition
                    if not oversized
                ],
            )
            self.assertEqual(sum(sizes), byte_limit)
            self.assertTrue(all(not oversized for _, _, _, oversized in partition))
            return indexes

        worker._request_parallel_partition = Mock(side_effect=run_partition)
        worker.request_batch = Mock(side_effect=AssertionError("Unexpected batch fallback"))
        with patch(
            "backend.app.node_worker.uuid.uuid4",
            side_effect=[Mock(hex=f"{index:032x}") for index in range(len(requests))],
        ):
            results = worker.request_batch_parallel(requests)

        self.assertEqual(partitions, [list(range(index, index + 2)) for index in range(0, 10, 2)])
        self.assertEqual(results, list(range(len(requests))))
        worker.request_batch.assert_not_called()

    def test_parallel_batch_marks_oversized_single_request_as_own_block(self) -> None:
        worker = NodeAlgorithmWorker()
        worker.parallel_batch_character_limit = 256
        worker._request_parallel_partition = Mock(return_value=["oversized-result"])
        worker.request_batch = Mock(side_effect=AssertionError("Unexpected batch fallback"))

        with patch(
            "backend.app.node_worker.uuid.uuid4",
            return_value=Mock(hex="oversized-request"),
        ):
            result = worker.request_batch_parallel([("classify", "谱" * 100, None)])

        self.assertEqual(result, ["oversized-result"])
        partition = worker._request_parallel_partition.call_args.args[0]
        self.assertEqual(len(partition), 1)
        self.assertTrue(partition[0][3])
        self.assertGreater(partition[0][2], worker.parallel_batch_character_limit)
        worker.request_batch.assert_not_called()
        worker._request_parallel_partition.assert_called_once()

    def test_parallel_custom_module_transport_failure_is_not_retried(self) -> None:
        worker = NodeAlgorithmWorker()
        requests = [
            ("customModule", "", {"modulePath": f"module-{index}.mjs"})
            for index in range(4)
        ]
        worker._ensure_process = Mock(return_value=Mock())
        worker._ensure_parallel_process = Mock(return_value=Mock())

        def exchange(
            worker_index: int,
            process: object,
            encoded_requests: list[str],
            request_ids: list[str],
        ) -> list[dict[str, object]]:
            if worker_index == 1:
                raise NodeWorkerTransportError("worker exited")
            return [
                {"id": request_id, "ok": True, "result": None}
                for request_id in request_ids
            ]

        worker._exchange_parallel_batch = Mock(side_effect=exchange)
        worker.request_batch = Mock(side_effect=AssertionError("Custom module retry attempted"))
        try:
            with self.assertRaisesRegex(NodeWorkerTransportError, "worker exited"):
                worker.request_batch_parallel(requests)
        finally:
            worker.stop()

        worker.request_batch.assert_not_called()

    def test_parallel_batch_boundary_flushes_before_oversized_single_request(self) -> None:
        requests = [
            ("classify", "chart", None),
            ("classify", "谱" * 100, None),
            ("classify", "chart", None),
        ]
        worker = NodeAlgorithmWorker()
        worker.parallel_batch_character_limit = 256
        sent_partitions: list[list[tuple[int, str, int, bool]]] = []

        def run_partition(
            partition: list[tuple[int, str, int, bool]],
            partition_requests: list[tuple[str, str, dict[str, object] | None]],
            request_ids: list[str],
        ) -> list[int]:
            sent_partitions.append(partition)
            return [index for index, _, _, _ in partition]

        worker._request_parallel_partition = Mock(side_effect=run_partition)

        result = worker.request_batch_parallel(requests)

        self.assertEqual(result, [0, 1, 2])
        self.assertEqual(
            [[index for index, _, _, _ in partition] for partition in sent_partitions],
            [[0], [1], [2]],
        )
        self.assertTrue(sent_partitions[1][0][3])
        self.assertFalse(sent_partitions[0][0][3])
        self.assertFalse(sent_partitions[2][0][3])

    def test_parallel_failure_retries_only_failed_worker_partition(self) -> None:
        worker = NodeAlgorithmWorker()
        requests = [("classify", f"chart-{index}", None) for index in range(4)]
        computed: list[str] = []
        worker._ensure_process = Mock(return_value=Mock())
        worker._ensure_parallel_process = Mock(return_value=Mock())

        def exchange(
            worker_index: int,
            process: object,
            encoded_requests: list[str],
            request_ids: list[str],
        ) -> list[dict[str, object]]:
            if worker_index == 1:
                raise NodeWorkerTransportError("worker exited")
            responses = []
            for encoded_request, request_id in zip(encoded_requests, request_ids):
                chart = json.loads(encoded_request)["osuText"]
                computed.append(chart)
                responses.append({"id": request_id, "ok": True, "result": chart})
            return responses

        worker._exchange_parallel_batch = Mock(side_effect=exchange)
        worker.request_batch = Mock(
            side_effect=lambda retry_requests: [
                osu_text for _, osu_text, _ in retry_requests
            ]
        )
        try:
            results = worker.request_batch_parallel(requests)
        finally:
            worker.stop()

        self.assertCountEqual(computed, ["chart-0", "chart-2"])
        worker.request_batch.assert_called_once_with([requests[1], requests[3]])
        self.assertEqual(results, [request[1] for request in requests])

    def test_dead_main_process_handles_close_before_replacement(self) -> None:
        worker = NodeAlgorithmWorker()
        dead_process = Mock()
        dead_process.poll.return_value = 1
        replacement = Mock()
        worker._process = dead_process

        def start_process(require_algorithm_source: bool) -> Mock:
            self.assertIsNone(worker._process)
            dead_process.stdin.close.assert_called_once_with()
            dead_process.stdout.close.assert_called_once_with()
            dead_process.stderr.close.assert_called_once_with()
            dead_process.wait.assert_called_once_with(timeout=3)
            return replacement

        worker._start_process = Mock(side_effect=start_process)

        process = worker._ensure_process()

        self.assertIs(process, replacement)
        self.assertIs(worker._process, replacement)

    def test_request_batch_writes_once_and_reads_matching_responses(self) -> None:
        worker = NodeAlgorithmWorker()
        process = Mock()
        process.stdin = Mock()
        process.stdout = Mock()
        process.stderr = None
        process.stdout.readline.side_effect = [
            '{"id":"request-1","ok":true,"result":{"count":3}}\n',
            '{"id":"request-2","ok":true,"result":{"count":7}}\n',
        ]
        worker._ensure_process = Mock(return_value=process)

        with patch(
            "backend.app.node_worker.uuid.uuid4",
            side_effect=[Mock(hex="request-1"), Mock(hex="request-2")],
        ):
            results = worker.request_batch(
                [
                    ("classify", "chart-a", None),
                    ("difficulty", "chart-b", {"mode": "rc"}),
                ]
            )

        written_lines = [call.args[0].strip() for call in process.stdin.write.call_args_list]
        written_requests = [json.loads(line) for line in written_lines]
        self.assertEqual(
            [request["id"] for request in written_requests],
            ["request-1", "request-2"],
        )
        self.assertEqual(
            [request["op"] for request in written_requests],
            ["classify", "difficulty"],
        )
        self.assertEqual(results, [{"count": 3}, {"count": 7}])
        self.assertEqual(process.stdin.write.call_count, 2)
        process.stdin.flush.assert_called_once_with()
        self.assertEqual(process.stdout.readline.call_count, 2)

    def test_source_fingerprint_change_restarts_loaded_worker(self) -> None:
        worker = NodeAlgorithmWorker()
        worker.ensure_source_fingerprint("source-v1")
        process = Mock()
        process.stdin = Mock()
        process.stdout = Mock()
        process.stderr = None
        worker._process = process

        worker.ensure_source_fingerprint("source-v1")
        self.assertIs(worker._process, process)

        worker.ensure_source_fingerprint("source-v2")
        self.assertIsNone(worker._process)
        self.assertEqual(worker._source_fingerprint, "source-v2")
        process.stdin.close.assert_called_once()
        process.wait.assert_called_once_with(timeout=3)


@unittest.skipUnless(
    shutil.which("node")
    and _REWORK_SOURCE_ROOT.is_dir(),
    "Node.js and the authorized pattern parser source are required.",
)
class NodePatternParserRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.worker = NodeAlgorithmWorker()

    def tearDown(self) -> None:
        self.worker.stop()

    @staticmethod
    def _chart(hit_objects: str) -> str:
        return "\n".join([
            "osu file format v14",
            "[General]",
            "Mode:3",
            "[Difficulty]",
            "CircleSize:4",
            "OverallDifficulty:8",
            "[TimingPoints]",
            "0,500,4,2,0,100,1,0",
            "[HitObjects]",
            hit_objects,
        ])

    def test_touching_same_lane_holds_at_57140_match_one_continuous_hold(self) -> None:
        touching_holds = self._chart(
            "192,192,57000,128,0,57140:0:0:0:0:\n"
            "192,192,57140,128,0,58000:0:0:0:0:"
        )
        continuous_hold = self._chart(
            "192,192,57000,128,0,58000:0:0:0:0:"
        )

        actual = self.worker.request("classify", touching_holds)
        expected = self.worker.request("classify", continuous_hold)

        self.assertEqual(actual, expected)

    def test_parallel_difficulty_batches_preserve_result_order_and_stop_workers(self) -> None:
        requests = [
            ("difficulty", self._chart(f"{x},{x},1000,1,0,0:0:0:0:"), {"rate": 1.0})
            for x in (64, 192, 320)
        ]
        expected = self.worker.request_batch(requests)

        actual = self.worker.request_batch_parallel(requests)

        self.assertEqual(actual, expected)
        self.assertIsNotNone(self.worker._process)
        self.assertIsNotNone(self.worker._parallel_processes[0])
        processes = [self.worker._process, *self.worker._parallel_processes]
        self.worker.stop()
        self.assertTrue(all(process is None or process.poll() is not None for process in processes))
        self.assertIsNone(self.worker._process)
        self.assertTrue(all(process is None for process in self.worker._parallel_processes))

    def test_genuine_same_lane_hold_overlap_remains_rejected(self) -> None:
        overlapping_holds = self._chart(
            "192,192,57000,128,0,57141:0:0:0:0:\n"
            "192,192,57140,128,0,58000:0:0:0:0:"
        )

        with self.assertRaises(NodeWorkerRequestError) as error:
            self.worker.request("classify", overlapping_holds)

        self.assertEqual(
            str(error.exception),
            "Stacked LN at 57140, column 2, head coincides with 3",
        )

    def test_fractional_tap_is_not_rendered_as_a_zero_length_hold(self) -> None:
        note = {
            "id": "fractional-tap",
            "lane": 1,
            "start_ms": 9956.331877729257,
            "end_ms": 9956.331877729257,
            "kind": "tap",
        }
        original_note = note.copy()

        osu_text = render_osu_chart([note])
        hit_object = osu_text.split("[HitObjects]\n", 1)[1].strip()

        self.assertEqual(hit_object.split(",")[3], "1")
        self.assertEqual(note, original_note)
        result = self.worker.request("difficulty", osu_text)
        self.assertIsInstance(result, dict)

    def test_submillisecond_hold_remains_a_positive_length_hold(self) -> None:
        note = {
            "id": "submillisecond-hold",
            "lane": 2,
            "start_ms": 1000.25,
            "end_ms": 1000.5,
            "kind": "hold",
        }
        original_note = note.copy()

        osu_text = render_osu_chart([note])
        hit_object = osu_text.split("[HitObjects]\n", 1)[1].strip()
        columns = hit_object.split(",")
        start_ms = int(columns[2])
        end_ms = int(columns[5].split(":", 1)[0])

        self.assertEqual(columns[3], "128")
        self.assertGreater(end_ms, start_ms)
        self.assertEqual(note, original_note)
        result = self.worker.request("difficulty", osu_text)
        self.assertIsInstance(result, dict)

    def test_invalid_hold_is_rejected_instead_of_rendered_as_a_tap(self) -> None:
        note = {
            "id": "invalid-hold",
            "lane": 0,
            "start_ms": 1000.25,
            "end_ms": 1000.25,
            "kind": "hold",
        }

        with self.assertRaisesRegex(ReplayFormatError, "greater than its start time"):
            render_osu_chart([note])

    def test_algorithm_module_initialization_error_is_not_a_chart_request_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worker = NodeAlgorithmWorker()
            worker.source_root = Path(temporary)
            try:
                with self.assertRaises(NodeWorkerInitializationError):
                    worker.request("classify", self._chart("192,192,1000,1,0,0:0:0:0:"))
            finally:
                worker.stop()


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed.")
class NodeCustomModuleTests(unittest.TestCase):
    def test_custom_module_executes_only_from_configured_module_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_path = root / "example.mjs"
            module_path.write_text(
                "export function run(payload) { return { total: payload.values.reduce((a, b) => a + b, 0) }; }\n",
                encoding="utf-8",
            )
            previous_root = os.environ.get("MALODY_METRICS_MODULES_ROOT")
            os.environ["MALODY_METRICS_MODULES_ROOT"] = str(root)
            worker = NodeAlgorithmWorker()
            try:
                result = worker.request_custom_module(
                    str(module_path.resolve()),
                    {"values": [2, 3, 5]},
                    "test-fingerprint",
                )
            finally:
                worker.stop()
                if previous_root is None:
                    os.environ.pop("MALODY_METRICS_MODULES_ROOT", None)
                else:
                    os.environ["MALODY_METRICS_MODULES_ROOT"] = previous_root

        self.assertEqual(result, {"total": 10})

    def test_custom_module_source_change_restarts_worker_for_relative_imports(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            entrypoint = root / "plugin.mjs"
            helper = root / "helper.mjs"
            entrypoint.write_text(
                "import { value } from './helper.mjs';\n"
                "export function run() { return { value }; }\n",
                encoding="utf-8",
            )
            helper.write_text("export const value = 1;\n", encoding="utf-8")
            previous_root = os.environ.get("MALODY_METRICS_MODULES_ROOT")
            os.environ["MALODY_METRICS_MODULES_ROOT"] = str(root)
            worker = NodeAlgorithmWorker()
            try:
                first = worker.request_custom_module(str(entrypoint), {}, "source-v1")
                helper.write_text("export const value = 2;\n", encoding="utf-8")
                second = worker.request_custom_module(str(entrypoint), {}, "source-v2")
            finally:
                worker.stop()
                if previous_root is None:
                    os.environ.pop("MALODY_METRICS_MODULES_ROOT", None)
                else:
                    os.environ["MALODY_METRICS_MODULES_ROOT"] = previous_root

        self.assertEqual(first, {"value": 1})
        self.assertEqual(second, {"value": 2})

    def test_custom_module_cannot_import_outside_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root.parent / f"{root.name}-outside.mjs"
            outside.write_text("export function run() { return {}; }\n", encoding="utf-8")
            previous_root = os.environ.get("MALODY_METRICS_MODULES_ROOT")
            os.environ["MALODY_METRICS_MODULES_ROOT"] = str(root)
            worker = NodeAlgorithmWorker()
            try:
                with self.assertRaisesRegex(RuntimeError, "inside the trusted module root"):
                    worker.request_custom_module(str(outside.resolve()), {}, "test-fingerprint")
            finally:
                worker.stop()
                outside.unlink(missing_ok=True)
                if previous_root is None:
                    os.environ.pop("MALODY_METRICS_MODULES_ROOT", None)
                else:
                    os.environ["MALODY_METRICS_MODULES_ROOT"] = previous_root

    def test_worker_request_timeout_terminates_stuck_module(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module_path = root / "stuck.mjs"
            module_path.write_text("export function run() { while (true) {} }\n", encoding="utf-8")
            previous_root = os.environ.get("MALODY_METRICS_MODULES_ROOT")
            os.environ["MALODY_METRICS_MODULES_ROOT"] = str(root)
            worker = NodeAlgorithmWorker()
            worker.request_timeout_seconds = 0.2
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(RuntimeError, "exited before"):
                    worker.request_custom_module(
                        str(module_path.resolve()),
                        {},
                        "stuck-module",
                    )
            finally:
                worker.stop()
                if previous_root is None:
                    os.environ.pop("MALODY_METRICS_MODULES_ROOT", None)
                else:
                    os.environ["MALODY_METRICS_MODULES_ROOT"] = previous_root

        self.assertLess(time.monotonic() - started, 3.0)


if __name__ == "__main__":
    unittest.main()
