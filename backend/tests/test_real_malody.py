from __future__ import annotations

import math
import os
import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.adapters.malody import parse_mc_chart
from backend.app.alignment import align_malody_key_replay
from backend.app.modules import ModuleRegistry
from backend.app.node_worker import NodeAlgorithmWorker
from backend.app.pipeline import run_player_analysis
from backend.app.scanner import scan_directories
from backend.app.store import Store
from backend.formats import parse_replay


class RealMalodyAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        sample_root = os.environ.get("MALODY_METRICS_REAL_TEST_ROOT")
        if not sample_root:
            self.skipTest("Set MALODY_METRICS_REAL_TEST_ROOT to opt into the local real-file fixture.")
        root = Path(sample_root)
        self.chart_path = root / "chart" / "_song_1030" / "0" / "1795786214.mc"
        self.replay_path = root / "replay" / "20261128_1629_Adularia.mrv"
        self.assertTrue(self.chart_path.is_file(), self.chart_path)
        self.assertTrue(self.replay_path.is_file(), self.replay_path)

    def test_steam_recording_matches_game_note_times_and_counts(self) -> None:
        chart = parse_mc_chart(self.chart_path)
        replay = parse_replay(self.replay_path).to_dict()
        self.assertEqual(chart["chart_hash"], "67a4f65fec226f1f59863b7537007d32")
        self.assertEqual(replay["chart_hash"], chart["chart_hash"])
        self.assertEqual(replay["client_version"], 0x060720)

        aligned = align_malody_key_replay(chart, replay)
        self.assertTrue(aligned["validated"])
        self.assertEqual(aligned["note_count"], 38)
        self.assertEqual(aligned["category_counts"], {"best": 37, "cool": 1, "good": 0, "miss": 0})
        heads = {head["note_id"]: head for head in aligned["observations"]}
        self.assertEqual(heads["mc-1"]["delta_ms"], 31)
        self.assertEqual(heads["mc-4"]["delta_ms"], -9)
        self.assertEqual(
            [(tail["lane"], tail["delta_ms"], tail["matched"]) for tail in aligned["hold_tails"]],
            [(0, 18, True), (2, 18, True)],
        )

    def test_large_tap_only_record_reconciles_all_notes_and_score_counts(self) -> None:
        root = Path(os.environ["MALODY_METRICS_REAL_TEST_ROOT"])
        chart_path = root / "chart" / "_song_5011" / "0" / "Various Artists - Malody 4K Regular Dan v3-Jack (10dan).mc"
        replay_path = root / "replay" / "20261125_2045_Malody_4K_Regular_Dan_v3-Jack.mrv"
        self.assertTrue(chart_path.is_file(), chart_path)
        self.assertTrue(replay_path.is_file(), replay_path)

        chart = parse_mc_chart(chart_path)
        replay = parse_replay(replay_path).to_dict()
        self.assertEqual(chart["chart_hash"], "251aeb134dfbaf476d7d32c88b68a951")
        self.assertEqual(replay["chart_hash"], chart["chart_hash"])
        self.assertEqual(len(chart["notes"]), 2034)
        self.assertTrue(all(note["kind"] == "tap" for note in chart["notes"]))

        aligned = align_malody_key_replay(chart, replay)
        self.assertTrue(aligned["validated"])
        self.assertEqual(aligned["note_count"], len(chart["notes"]))
        self.assertEqual(len(aligned["observations"]), len(chart["notes"]))
        self.assertEqual(aligned["category_counts"], {
            "best": 1404,
            "cool": 464,
            "good": 126,
            "miss": 40,
        })

    def test_real_pair_scans_and_scores_with_authorized_modules(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mvm-real-fixture-") as temporary:
            root = Path(temporary)
            replays = root / "replays"
            charts = root / "charts"
            replays.mkdir()
            charts.mkdir()
            shutil.copyfile(self.replay_path, replays / self.replay_path.name)
            shutil.copyfile(self.chart_path, charts / self.chart_path.name)
            worker = NodeAlgorithmWorker()
            store = Store(root / "metrics.sqlite3")
            registry = ModuleRegistry()
            try:
                scan = scan_directories(store, [str(replays)], [str(charts)], module_registry=registry)
                self.assertEqual((scan["replay_count"], scan["matched_count"], scan["eligible_count"]), (1, 1, 1))
                self.assertEqual(len(scan["players"]), 1)
                arguments = {
                    "store": store,
                    "node_worker": worker,
                    "module_registry": registry,
                    "trusted_modules": {},
                    "scan": scan,
                    "player": scan["players"][0],
                }
                default_result = run_player_analysis(**arguments, configuration={})
                self.assertEqual(default_result["summary"]["aligned_replay_count"], 1)
                self.assertEqual(default_result["segments"], [])

                progress = []
                short_fragment_result = run_player_analysis(
                    **arguments,
                    configuration={"parameters": {"min_segment_seconds": 0.5}, "compare_fusion": True},
                    progress=lambda percent, stage: progress.append((percent, stage)),
                )
                self.assertTrue(progress)
                self.assertEqual(short_fragment_result["summary"]["aligned_replay_count"], 1)
                self.assertFalse(short_fragment_result["exclusions"].get("回放"))
                total_rc = next(item for item in short_fragment_result["dimensions"] if item["id"] == "rc-total")
                self.assertTrue(math.isfinite(total_rc["values"]["burst"]["100"]["weighted"]))
                self.assertTrue(math.isfinite(total_rc["values"]["burst"]["100"]["recomputed"]))
                self.assertGreater(total_rc["quality"]["burst"]["100"]["effective_seconds"], 0)
                self.assertTrue(total_rc["quality"]["burst"]["100"]["insufficient_data"])
                self.assertTrue(short_fragment_result["segments"])
            finally:
                worker.stop()
                store.close()

    def test_real_pair_runs_through_scan_player_analysis_and_history_api(self) -> None:
        from backend.app.main import app

        with tempfile.TemporaryDirectory(prefix="mvm-real-api-") as temporary:
            root = Path(temporary)
            replay_dir = root / "replays"
            chart_dir = root / "charts"
            replay_dir.mkdir()
            chart_dir.mkdir()
            shutil.copyfile(self.replay_path, replay_dir / self.replay_path.name)
            shutil.copyfile(self.chart_path, chart_dir / self.chart_path.name)

            previous = {
                "store": app.state.store,
                "executor": app.state.executor,
                "node_worker": app.state.node_worker,
                "registry": app.state.registry,
                "analysis_lock": app.state.analysis_lock,
            }
            store = Store(root / "metrics.sqlite3")
            executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="real-api-test")
            node_worker = NodeAlgorithmWorker()
            app.state.store = store
            app.state.executor = executor
            app.state.node_worker = node_worker
            app.state.registry = ModuleRegistry()
            app.state.analysis_lock = threading.Lock()
            try:
                with TestClient(app) as client:
                    scan_response = client.post("/api/scans", json={
                        "replay_dir": str(replay_dir),
                        "chart_dir": str(chart_dir),
                    })
                    self.assertEqual(scan_response.status_code, 200, scan_response.text)
                    scan_id = scan_response.json()["scan_id"]
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline:
                        scan_job = client.get(f"/api/jobs/{scan_id}").json()
                        if scan_job["status"] in {"completed", "failed"}:
                            break
                        time.sleep(0.02)
                    self.assertEqual(scan_job["status"], "completed", scan_job)
                    scan = client.get(f"/api/scans/{scan_id}").json()
                    self.assertEqual(
                        (scan["replay_count"], scan["matched_count"], scan["eligible_count"]),
                        (1, 1, 1),
                    )
                    self.assertEqual(len(scan["players"]), 1)
                    self.assertEqual(scan["players"][0]["user_id"], 1693832)

                    analysis_response = client.post("/api/analyses", json={
                        "scan_id": scan_id,
                        "player_key": scan["players"][0]["key"],
                        "compare_fusion": True,
                    })
                    self.assertEqual(analysis_response.status_code, 200, analysis_response.text)
                    job_id = analysis_response.json()["job_id"]
                    deadline = time.monotonic() + 90
                    while time.monotonic() < deadline:
                        analysis_job = client.get(f"/api/jobs/{job_id}").json()
                        if analysis_job["status"] in {"completed", "failed"}:
                            break
                        time.sleep(0.02)
                    self.assertEqual(analysis_job["status"], "completed", analysis_job)
                    result = client.get(f"/api/analyses/{analysis_job['analysis_id']}")
                    self.assertEqual(result.status_code, 200, result.text)
                    analysis = result.json()
                    self.assertEqual(analysis["summary"]["aligned_replay_count"], 1)
                    self.assertEqual(
                        analysis["configuration_snapshot"]["source_rules"]["malody"]["timing_delta_rule"],
                        "malody-key-ordered-indexed-release-v2",
                    )
                    history = client.get("/api/analyses?limit=20&offset=0")
                    self.assertEqual(history.status_code, 200, history.text)
                    self.assertEqual(history.json()["total"], 1)
                    self.assertEqual(history.json()["items"][0]["analysis_id"], analysis_job["analysis_id"])
            finally:
                app.state.store = previous["store"]
                app.state.executor = previous["executor"]
                app.state.node_worker = previous["node_worker"]
                app.state.registry = previous["registry"]
                app.state.analysis_lock = previous["analysis_lock"]


if __name__ == "__main__":
    unittest.main()
