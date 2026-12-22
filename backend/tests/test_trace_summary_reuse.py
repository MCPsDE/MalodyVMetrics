from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.app import pipeline
from backend.app.algorithms import TimeInterval
from backend.app.modules import ModuleRegistry
from backend.app.store import Store
from backend.app.pipeline import run_player_analysis
from backend.tests.test_pipeline import _custom_test_replay


class TraceSummaryReuseTests(unittest.TestCase):
    def test_trace_observation_summary_is_reused_across_miss_windows(self) -> None:
        marker = "trace-summary-reuse"

        class TestRegistry:
            @staticmethod
            def list_modules(_: dict[str, object]) -> list[dict[str, object]]:
                return ModuleRegistry().list_modules() + [
                    {
                        "id": "trace-test-classifier",
                        "stage": "classifier",
                        "language": "Python",
                        "version": "test-1",
                        "parameters": {},
                    },
                    {
                        "id": "trace-test-alignment",
                        "stage": "alignment",
                        "language": "Python",
                        "version": "test-1",
                        "parameters": {},
                    },
                    {
                        "id": "trace-test-difficulty",
                        "stage": "difficulty",
                        "language": "Python",
                        "version": "test-1",
                        "parameters": {},
                    },
                    {
                        "id": "trace-test-accuracy",
                        "stage": "rc_accuracy",
                        "language": "Python",
                        "version": "test-1",
                        "parameters": {},
                    },
                ]

            @staticmethod
            def load_module(module_id: str, _: dict[str, object]) -> SimpleNamespace:
                if module_id == "trace-test-classifier":
                    return SimpleNamespace(run=lambda _: [{
                        "family": "Stream",
                        "subtype": None,
                        "start_ms": 0.0,
                        "end_ms": 6400.0,
                    }])
                if module_id == "trace-test-alignment":
                    def align(payload: dict[str, object]) -> dict[str, object]:
                        chart = payload["chart"]
                        return {
                            "source": payload["source"],
                            "observations": [{
                                "note_id": note["id"],
                                "lane": note["lane"],
                                "time_ms": note["start_ms"],
                                "event_time_ms": note["start_ms"],
                                "delta_ms": 0.0,
                                "kind": "tap",
                                "matched": True,
                                "category": "best",
                                "trace_marker": marker,
                            } for note in chart["notes"]],
                            "hold_tails": [],
                        }

                    return SimpleNamespace(run=align)
                if module_id == "trace-test-difficulty":
                    return SimpleNamespace(run=lambda _: {"rcValue": 8.0, "lnValue": 0.0})
                if module_id == "trace-test-accuracy":
                    return SimpleNamespace(run=lambda _: 0.95)
                raise KeyError(module_id)

        class FakeToolkit:
            @staticmethod
            def scoring_fingerprint(include_osu_parser: bool = True) -> str:
                return "trace-test-scoring"

        def single_dimension(_: list[dict[str, object]]) -> dict[str, dict[str, object]]:
            return {
                "rc-test": {
                    "id": "rc-test",
                    "label": "Trace Test",
                    "level": "total",
                    "scope": "RC",
                    "parent_id": None,
                    "intervals": [TimeInterval(0.0, 6400.0)],
                },
            }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "sample.mc"
            notes = [
                {"beat": [beat, 0, 1], "column": index % 4}
                for index, beat in enumerate(range(0, 17, 2))
            ]
            chart_bytes = json.dumps({
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 150}],
                "note": notes,
            }, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path = root / "sample.mrv"
            replay_path.write_bytes(_custom_test_replay(chart_hash, len(notes)))
            replay_hash = hashlib.sha256(replay_path.read_bytes()).hexdigest()
            store = Store(root / "metrics.sqlite3")
            summary_calls: Counter[int] = Counter()
            original_summary = pipeline._trace_observation_summary

            def track_summary(observations: list[dict[str, object]]) -> dict[str, object]:
                if any(item.get("trace_marker") == marker for item in observations):
                    summary_calls[id(observations)] += 1
                return original_summary(observations)

            try:
                with (
                    patch.object(pipeline, "BakaToolkit", FakeToolkit),
                    patch.object(pipeline, "_build_dimension_layout", single_dimension),
                    patch.object(pipeline, "_trace_observation_summary", side_effect=track_summary),
                ):
                    result = run_player_analysis(
                        store=store,
                        node_worker=SimpleNamespace(),
                        module_registry=TestRegistry(),
                        trusted_modules={
                            module_id: {
                                "source_sha256": f"{module_id}-source",
                                "manifest_sha256": f"{module_id}-manifest",
                            }
                            for module_id in (
                                "trace-test-classifier",
                                "trace-test-alignment",
                                "trace-test-difficulty",
                                "trace-test-accuracy",
                            )
                        },
                        scan={
                            "module_config": {
                                "module_selection": {
                                    "replay_parser": "auto-replay-parser",
                                    "chart_parser": "auto-chart-parser",
                                },
                            },
                            "items": [{
                                "eligible": True,
                                "source": "malody",
                                "player_key": "malody:id:42:name:pipeline player",
                                "replay_hash": replay_hash,
                                "replay_path": str(replay_path),
                                "chart_path": str(chart_path),
                                "chart_hash": chart_hash,
                            }],
                        },
                        player={
                            "key": "malody:id:42:name:pipeline player",
                            "name": "Pipeline Player",
                            "replay_count": 1,
                        },
                        configuration={
                            "module_selection": {
                                "classifier": "trace-test-classifier",
                                "alignment": "trace-test-alignment",
                                "difficulty": "trace-test-difficulty",
                                "rc_accuracy": "trace-test-accuracy",
                            },
                            "parameters": {"miss_windows_ms": [50, 100]},
                        },
                    )
            finally:
                store.close()

        self.assertEqual(result["alignment"]["validated_replays"], 1)
        self.assertEqual(
            {segment["window_ms"] for segment in result["segments"]},
            {50, 100},
        )
        self.assertEqual(sorted(summary_calls.values()), [1, 2])


if __name__ == "__main__":
    unittest.main()
