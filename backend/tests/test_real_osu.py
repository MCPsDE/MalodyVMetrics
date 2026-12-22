from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from backend.app.adapters.osu import parse_osr, parse_osu_chart
from backend.app.adapters.osu_stable import (
    OSU_STABLE_ALIGNMENT_RULE_VERSION,
    align_osu_stable_replay,
)
from backend.app.baka_toolkit import BakaToolkit
from backend.app.modules import ModuleRegistry
from backend.app.node_worker import NodeAlgorithmWorker
from backend.app.pipeline import run_player_analysis
from backend.app.scanner import scan_directories
from backend.app.store import Store


class RealOsuAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        configured_root = os.environ.get("OSU_METRICS_REAL_TEST_ROOT")
        if not configured_root:
            self.skipTest("Set OSU_METRICS_REAL_TEST_ROOT to opt into the local osu! fixture.")
        self.root = Path(configured_root)
        self.chart_path = (
            self.root
            / "Songs"
            / "1015169 Thaehan - Insert Coin"
            / "Thaehan - Insert Coin (Nepuri) [New Game].osu"
        )
        if not self.chart_path.is_file():
            self.skipTest(f"Local osu! fixture chart is missing: {self.chart_path.name}")
        self.chart_hash = hashlib.md5(self.chart_path.read_bytes()).hexdigest()
        replay_paths = sorted((self.root / "Data" / "r").glob(f"{self.chart_hash}-*.osr"))
        if not replay_paths:
            self.skipTest("No local replay is available for the osu! fixture chart.")
        self.replay_path = next(
            (
                path
                for path in replay_paths
                if parse_osr(path).get("mods") == 0
            ),
            None,
        )
        if self.replay_path is None:
            self.skipTest("No NoMod local replay is available for the osu! fixture chart.")

    def test_real_chart_and_replay_rebuild_input_deltas_without_score_header(self) -> None:
        chart = parse_osu_chart(self.chart_path)
        replay = parse_osr(self.replay_path)
        raw_match = BakaToolkit().align_osu_replay(
            self.chart_path,
            self.replay_path,
        )
        aligned = align_osu_stable_replay(
            chart,
            {**replay, "judgement_counts": None},
            raw_match,
        )

        self.assertEqual(chart["chart_hash"], self.chart_hash)
        self.assertEqual(replay["chart_hash"], self.chart_hash)
        self.assertTrue(aligned["validated"])
        self.assertEqual(aligned["note_count"], 450)
        self.assertEqual(len(aligned["hold_tails"]), 45)
        self.assertEqual(len(aligned["observations"]), 450)
        for observation in aligned["observations"] + aligned["hold_tails"]:
            if observation["matched"]:
                self.assertAlmostEqual(
                    observation["delta_ms"],
                    observation["time_ms"] - observation["event_time_ms"],
                )
            else:
                self.assertIsNone(observation["delta_ms"])

    def test_real_tap_only_pair_matches_stable_window_boundaries(self) -> None:
        chart_path = (
            self.root
            / "Songs"
            / "2303164 KORDHELL - MURDER IN MY MIND"
            / "KORDHELL - MURDER IN MY MIND (EliasGoku_zk) [hallucination].osu"
        )
        if not chart_path.is_file():
            self.skipTest(f"Local osu! tap-only fixture chart is missing: {chart_path.name}")
        chart = parse_osu_chart(chart_path)
        replay_path = next(
            (
                path
                for path in sorted(
                    (self.root / "Data" / "r").glob(f"{chart['chart_hash']}-*.osr")
                )
                if parse_osr(path).get("mods") == 0
            ),
            None,
        )
        if replay_path is None:
            self.skipTest("No NoMod replay is available for the local osu! tap-only fixture.")
        replay = parse_osr(replay_path)
        raw_match = BakaToolkit().align_osu_replay(
            chart_path,
            replay_path,
        )
        aligned = align_osu_stable_replay(
            chart,
            {**replay, "judgement_counts": [0, 0, 0, 0, 0, 0]},
            raw_match,
        )

        self.assertTrue(all(note["kind"] == "tap" for note in chart["notes"]))
        self.assertEqual(len(chart["notes"]), 1646)
        self.assertEqual(replay["game_version"], 20260312)
        self.assertEqual(aligned["note_count"], 1646)

    def test_real_pair_scans_and_runs_through_analysis(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mvm-real-osu-") as temporary:
            root = Path(temporary)
            replay_dir = root / "replays"
            chart_dir = root / "charts"
            replay_dir.mkdir()
            chart_dir.mkdir()
            shutil.copyfile(self.chart_path, chart_dir / self.chart_path.name)
            shutil.copyfile(self.replay_path, replay_dir / self.replay_path.name)
            store = Store(root / "metrics.sqlite3")
            node_worker = NodeAlgorithmWorker()
            registry = ModuleRegistry()
            try:
                scan = scan_directories(
                    store,
                    [str(replay_dir)],
                    [str(chart_dir)],
                    module_registry=registry,
                )
                self.assertEqual(
                    (scan["replay_count"], scan["matched_count"], scan["eligible_count"]),
                    (1, 1, 1),
                )
                self.assertEqual(len(scan["players"]), 1)
                result = run_player_analysis(
                    store=store,
                    node_worker=node_worker,
                    module_registry=registry,
                    trusted_modules={},
                    scan=scan,
                    player=scan["players"][0],
                    configuration={
                        "parameters": {
                            "miss_windows_ms": [100],
                            "min_segment_seconds": 0.5,
                        },
                    },
                )
            finally:
                node_worker.stop()
                store.close()

        self.assertEqual(result["alignment"]["validated_replays"], 1)
        self.assertEqual(result["alignment"]["rejected_replays"], 0)
        self.assertEqual(
            result["configuration_snapshot"]["source_rules"]["osu"]["timing_delta_rule"],
            OSU_STABLE_ALIGNMENT_RULE_VERSION,
        )
        self.assertEqual(
            result["configuration_snapshot"]["source_rules"]["osu"]["game_versions"],
            [parse_osr(self.replay_path)["game_version"]],
        )
