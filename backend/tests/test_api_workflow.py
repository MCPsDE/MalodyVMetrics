from __future__ import annotations

import queue
import re
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app import __main__ as production_entrypoint
from backend.app.main import FRONTEND_DIST, app
from backend.app.store import Store


class ObservedLock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.attempts: queue.Queue[None] = queue.Queue()

    def acquire(self) -> None:
        self._lock.acquire()

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> ObservedLock:
        self.attempts.put(None)
        self._lock.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self._lock.release()


class ProductionLaunchTests(unittest.TestCase):
    def test_entrypoint_runs_on_fixed_loopback_address_and_port(self) -> None:
        with patch.object(production_entrypoint.uvicorn, "run") as run_server:
            production_entrypoint.main()

        run_server.assert_called_once_with(
            app,
            host="127.0.0.1",
            port=8000,
        )

    def test_built_frontend_and_spa_are_served_without_api_fallback(self) -> None:
        client = TestClient(app)
        response = client.get("/")
        if not FRONTEND_DIST.is_dir():
            self.assertEqual(response.status_code, 404)
            self.assertEqual(client.get("/some/client/route").status_code, 404)
            return

        self.assertEqual(response.status_code, 200)
        self.assertIn("MalodyV Metrics", response.text)
        self.assertEqual(client.get("/analysis/history").text, response.text)

        asset = re.search(r'(?:src|href)="(/assets/[^"]+)"', response.text)
        self.assertIsNotNone(asset)
        self.assertEqual(client.get(asset.group(1)).status_code, 200)
        self.assertEqual(client.get("/api/not-a-real-route").status_code, 404)
        self.assertEqual(client.get("/assets/not-a-real-asset.js").status_code, 404)


class ApiWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary.name) / "metrics.sqlite3"
        self.previous_store = app.state.store
        self.previous_executor = app.state.executor
        self.previous_analysis_lock = app.state.analysis_lock
        self.store = Store(self.database_path)
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="api-workflow-test")
        self.analysis_lock = ObservedLock()
        self.initial_lock_held = False
        app.state.store = self.store
        app.state.executor = self.executor
        app.state.analysis_lock = self.analysis_lock
        self.client = TestClient(app)
        self.stage_started: queue.Queue[str] = queue.Queue()
        self.stage_releases = {key: threading.Event() for key in ("user-a", "user-b", "user-empty")}

        self.scan = {
            "scan_id": "workflow-scan",
            "status": "completed",
            "players": [
                {"key": "player-a", "name": "SharedName", "user_id": "user-a"},
                {"key": "player-b", "name": "SharedName", "user_id": "user-b"},
                {"key": "player-empty", "name": "EmptyPlayer", "user_id": "user-empty"},
            ],
            "items": [
                {
                    "player_key": "player-a",
                    "eligible": True,
                    "source_marker": "replay-a",
                },
                {
                    "player_key": "player-b",
                    "eligible": True,
                    "source_marker": "replay-b",
                },
                {
                    "player_key": "player-empty",
                    "eligible": True,
                    "source_marker": "replay-empty",
                },
            ],
            "module_config": {"module_selection": {}, "module_parameters": {}},
        }
        self.store.put_record("scans", self.scan["scan_id"], self.scan)

    def tearDown(self) -> None:
        for release in self.stage_releases.values():
            release.set()
        self._release_initial_lock()
        self.executor.shutdown(wait=True, cancel_futures=True)
        if app.state.store is not self.previous_store:
            app.state.store.close()
        app.state.store = self.previous_store
        app.state.executor = self.previous_executor
        app.state.analysis_lock = self.previous_analysis_lock
        self.temporary.cleanup()

    def _release_initial_lock(self) -> None:
        if self.initial_lock_held:
            self.analysis_lock.release()
            self.initial_lock_held = False

    def _wait_for(self, predicate, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.01)
        self.fail("Timed out waiting for background API workflow state.")

    def test_settings_progress_queue_player_isolation_failure_and_history_persist(self) -> None:
        settings = {
            "replay_dir": "synthetic/replays",
            "chart_dir": "synthetic/charts",
            "parameters": {"accuracy_threshold": 91.5, "miss_windows": [50, 100]},
            "module_selection": {"fusion": "weighted-mean"},
            "module_parameters": {"weighted-mean": {"weight_by": "notes"}},
            "compare_fusion": True,
        }
        saved_settings = self.client.put("/api/settings", json=settings)
        self.assertEqual(saved_settings.status_code, 200)
        self.assertEqual(
            {key: self.client.get("/api/settings").json()[key] for key in settings},
            settings,
        )

        def fake_analysis(*, scan, player, progress, **_):
            selected_items = [
                item for item in scan["items"]
                if item["player_key"] == player["key"] and item["eligible"]
            ]
            if len(selected_items) != 1:
                raise AssertionError("Analysis received another player's replay data.")

            progress(46, f"API integration stage: {selected_items[0]['source_marker']}")
            self.stage_started.put(player["user_id"])
            if not self.stage_releases[player["user_id"]].wait(timeout=5):
                raise TimeoutError("Test-controlled analysis stage was not released.")

            if player["user_id"] == "user-empty":
                raise ValueError("没有回放通过逐 note 对齐和判定校验；详情见排除原因。")

            marker = selected_items[0]["source_marker"]
            return {
                "player_marker": marker,
                "summary": {
                    "coverage": 0.5,
                    "effective_seconds": 500.0,
                    "target_seconds": 1000.0,
                    "segment_count": 1,
                    "replay_count": 1,
                    "chart_count": 1,
                },
                "dimensions": [{
                    "id": "rc-total",
                    "label": "RC",
                    "scope": "RC",
                    "level": "total",
                    "score": 12.0 if player["user_id"] == "user-a" else 34.0,
                }],
                "segments": [],
                "source_types": ["malody"],
                "configuration_snapshot": {
                    "source_types": ["malody"],
                    "source_rules": {"malody": {"timing_delta_rule": "test-v1"}},
                    "selected_fusion": "weighted-mean",
                    "compare_fusion": True,
                    "parameters": {
                        "weight_by": "notes",
                        "miss_windows": [50, 100],
                    },
                },
            }

        self.analysis_lock.acquire()
        self.initial_lock_held = True
        job_ids: dict[str, str] = {}
        try:
            with patch("backend.app.pipeline.run_player_analysis", side_effect=fake_analysis):
                for player_key, user_id in (
                    ("player-a", "user-a"),
                    ("player-b", "user-b"),
                    ("player-empty", "user-empty"),
                ):
                    response = self.client.post("/api/analyses", json={
                        "scan_id": self.scan["scan_id"],
                        "player_key": player_key,
                        "parameters": {"miss_windows": [50, 100]},
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    job_ids[user_id] = response.json()["job_id"]

                for _ in range(2):
                    self.analysis_lock.attempts.get(timeout=3)
                self.assertEqual(
                    {user_id: self.client.get(f"/api/jobs/{job_id}").json()["status"]
                     for user_id, job_id in job_ids.items()},
                    {user_id: "queued" for user_id in job_ids},
                )

                self._release_initial_lock()
                successful_analyses: dict[str, str] = {}
                failed_job: dict[str, object] | None = None
                queued_while_running = False
                for _ in range(3):
                    user_id = self.stage_started.get(timeout=3)
                    job_id = job_ids[user_id]
                    intermediate = self._wait_for(
                        lambda: (
                            job
                            if (job := self.client.get(f"/api/jobs/{job_id}").json()).get("progress") == 46
                            else None
                        )
                    )
                    self.assertEqual(intermediate["status"], "running")
                    self.assertIn("API integration stage", intermediate["message"])

                    queued_users = set(job_ids) - {user_id}
                    other_statuses = {
                        queued_user: self.client.get(f"/api/jobs/{job_ids[queued_user]}").json()["status"]
                        for queued_user in queued_users
                    }
                    queued_while_running |= any(
                        status == "queued" for status in other_statuses.values()
                    )

                    self.stage_releases[user_id].set()
                    terminal = self._wait_for(
                        lambda: (
                            job
                            if (job := self.client.get(f"/api/jobs/{job_id}").json()).get("status")
                            in {"completed", "failed"}
                            else None
                        )
                    )
                    if user_id == "user-empty":
                        failed_job = terminal
                    else:
                        self.assertEqual(terminal["status"], "completed")
                        successful_analyses[user_id] = terminal["analysis_id"]

                self.assertEqual(set(successful_analyses), {"user-a", "user-b"})
                self.assertTrue(queued_while_running)
                self.assertIsNotNone(failed_job)
                self.assertEqual(failed_job["status"], "failed")
                self.assertIn("没有回放通过逐 note 对齐", failed_job["error"])
                self.assertIn("没有回放通过逐 note 对齐", failed_job["message"])

            self.store.close()
            app.state.store = Store(self.database_path)

            restored_settings = self.client.get("/api/settings")
            self.assertEqual(restored_settings.status_code, 200)
            self.assertEqual(
                {key: restored_settings.json()[key] for key in settings},
                settings,
            )

            history = self.client.get("/api/analyses?limit=20&offset=0")
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual(history.json()["total"], 2)
            self.assertEqual(
                {item["player_name"] for item in history.json()["items"]},
                {"SharedName"},
            )
            self.assertEqual(
                {item["analysis_id"] for item in history.json()["items"]},
                set(successful_analyses.values()),
            )

            for user_id, marker in (("user-a", "replay-a"), ("user-b", "replay-b")):
                detail = self.client.get(f"/api/analyses/{successful_analyses[user_id]}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["player_marker"], marker)
                expected_score = 12.0 if user_id == "user-a" else 34.0
                self.assertEqual(detail.json()["dimensions"][0]["score"], expected_score)

            self.assertEqual(
                self.client.get(f"/api/jobs/{job_ids['user-empty']}").json()["status"],
                "failed",
            )
        finally:
            for release in self.stage_releases.values():
                release.set()
            self._release_initial_lock()
