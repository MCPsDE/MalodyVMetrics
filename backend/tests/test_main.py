from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from typing import Callable
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.requests import Request

from backend.app.main import (
    ReplayBlacklistRequest,
    _available_sources,
    _analysis_scan_with_items,
    _detect_osu_root,
    _resume_checkpoint,
    _run_analysis,
    _run_scan,
    app,
    delete_replay_blacklist,
    get_segment_lifecycle,
    list_replay_blacklist,
    put_replay_blacklist,
)
from backend.app.modules import ModuleRegistry
from backend.app.store import Store


class RecordingExecutor:
    def __init__(self) -> None:
        self.submissions: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

    def submit(self, function: object, *args: object, **kwargs: object) -> None:
        self.submissions.append((function, args, kwargs))


class ScanApiTests(unittest.TestCase):
    def test_resume_checkpoint_uses_last_completed_phase_counts(self) -> None:
        stage_order = (
            "input_filter", "chart_parse", "replay_parse", "alignment", "classification",
            "labels", "segmentation", "accuracy", "difficulty", "selection", "fusion",
        )
        saved_stages = [
            {"stage": "input_filter", "status": "completed", "processed": 9877, "total": 9922, "rejected": 45},
            {"stage": "chart_parse", "status": "failed", "processed": 9877, "total": 9877, "rejected": 0},
            {"stage": "replay_parse", "status": "failed", "processed": 9820, "total": 9877, "rejected": 57},
            {"stage": "alignment", "status": "failed", "processed": 9711, "total": 9877, "rejected": 128},
            {"stage": "classification", "status": "failed", "processed": 4179, "total": 4179, "rejected": 44},
            {"stage": "labels", "status": "reused", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "segmentation", "status": "reused", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "accuracy", "status": "pending", "processed": 0, "total": None, "rejected": 0},
        ]
        failed_checkpoint = {"status": "failed", "current_stage": "alignment", "stages": saved_stages}
        current_attempt = {
            "status": "running",
            "current_stage": "alignment",
            "stages": [
                {"stage": stage, "status": "running", "processed": 0, "total": 9922, "rejected": 0}
                for stage in stage_order[:5]
            ] + saved_stages[5:],
        }

        checkpoint = _resume_checkpoint({
            "progress": 83.1,
            "resume_history": [{"progress": 89.5, "workflow": failed_checkpoint}],
            "workflow": current_attempt,
        })

        self.assertIsNotNone(checkpoint)
        self.assertEqual(checkpoint["resume_checkpoint_stage"], "accuracy")
        self.assertEqual(checkpoint["resume_progress"], 83.1)
        statuses = {stage["stage"]: stage["status"] for stage in checkpoint["stages"]}
        self.assertTrue(all(statuses[stage] == "reused" for stage in stage_order[:7]))
        self.assertEqual(statuses["accuracy"], "pending")

    def test_resume_checkpoint_prefers_current_workflow_over_older_resume_workflow(self) -> None:
        stage_order = (
            "input_filter", "chart_parse", "replay_parse", "alignment", "classification",
            "labels", "segmentation", "accuracy", "difficulty", "selection", "fusion",
        )
        current_stages = [
            {"stage": "input_filter", "status": "completed", "processed": 9877, "total": 9922, "rejected": 45},
            {"stage": "chart_parse", "status": "completed", "processed": 9877, "total": 9877, "rejected": 0},
            {"stage": "replay_parse", "status": "completed", "processed": 9820, "total": 9877, "rejected": 57},
            {"stage": "alignment", "status": "completed", "processed": 9711, "total": 9877, "rejected": 128},
            {"stage": "classification", "status": "completed", "processed": 4179, "total": 4179, "rejected": 44},
            {"stage": "labels", "status": "completed", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "segmentation", "status": "completed", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "accuracy", "status": "completed", "processed": 793443, "total": 810986, "rejected": 17543},
            {"stage": "difficulty", "status": "completed", "processed": 264480, "total": 265324, "rejected": 844},
            {"stage": "selection", "status": "failed", "processed": 164295, "total": None, "rejected": 163976},
            {"stage": "fusion", "status": "failed", "processed": 18, "total": None, "rejected": 0},
        ]
        older_stages = [
            {"stage": stage, "status": "completed", "processed": 300000, "total": 300000, "rejected": 0}
            for stage in stage_order
        ]
        current_workflow = {
            "status": "failed",
            "current_stage": "selection",
            "stages": current_stages,
        }
        older_resume_workflow = {
            "status": "completed",
            "current_stage": "fusion",
            "stages": older_stages,
        }

        checkpoint = _resume_checkpoint({
            "workflow": current_workflow,
            "resume_workflow": older_resume_workflow,
        })

        self.assertIsNotNone(checkpoint)
        self.assertEqual(checkpoint["current_stage"], "selection")
        self.assertEqual(checkpoint["resume_checkpoint_stage"], "selection")
        stages = {stage["stage"]: stage for stage in checkpoint["stages"]}
        self.assertEqual(stages["selection"]["processed"], 164295)
        self.assertEqual(stages["fusion"]["processed"], 18)

    def test_resume_checkpoint_keeps_current_stage_when_no_phase_is_complete(self) -> None:
        current_workflow = {
            "status": "failed",
            "current_stage": "alignment",
            "stages": [
                {"stage": "input_filter", "status": "pending", "processed": 0, "total": 9},
                {"stage": "alignment", "status": "cancelled", "processed": 4, "total": 9},
            ],
        }
        older_workflow = {
            "status": "failed",
            "current_stage": "selection",
            "stages": [
                {"stage": "selection", "status": "completed", "processed": 100, "total": 100},
            ],
        }

        checkpoint = _resume_checkpoint({
            "progress": 98.374,
            "workflow": current_workflow,
            "resume_workflow": older_workflow,
        })

        self.assertIsNotNone(checkpoint)
        self.assertEqual(checkpoint["resume_checkpoint_stage"], "alignment")
        self.assertEqual(checkpoint["resume_progress"], 98.374)
        stages = {stage["stage"]: stage for stage in checkpoint["stages"]}
        self.assertEqual(stages["alignment"]["processed"], 4)
        self.assertEqual(stages["alignment"]["status"], "pending")

    def test_resume_checkpoint_does_not_replace_current_workflow_without_stage_list(self) -> None:
        current_workflow = {"status": "failed", "current_stage": "accuracy"}
        older_workflow = {
            "status": "completed",
            "current_stage": "fusion",
            "stages": [{"stage": "fusion", "status": "completed", "processed": 1}],
        }

        checkpoint = _resume_checkpoint({
            "workflow": current_workflow,
            "resume_workflow": older_workflow,
        })

        self.assertIsNotNone(checkpoint)
        self.assertEqual(checkpoint["resume_checkpoint_stage"], "accuracy")
        self.assertEqual(checkpoint["stages"], [])

    def test_resume_checkpoint_uses_latest_attempt_not_older_higher_progress(self) -> None:
        latest_stages = [
            {"stage": "input_filter", "status": "reused", "processed": 9877, "total": 9922, "rejected": 45},
            {"stage": "chart_parse", "status": "reused", "processed": 9877, "total": 9877, "rejected": 0},
            {"stage": "replay_parse", "status": "reused", "processed": 9820, "total": 9877, "rejected": 57},
            {"stage": "alignment", "status": "reused", "processed": 9711, "total": 9877, "rejected": 128},
            {"stage": "classification", "status": "reused", "processed": 4179, "total": 4179, "rejected": 44},
            {"stage": "labels", "status": "reused", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "segmentation", "status": "reused", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "accuracy", "status": "reused", "processed": 793443, "total": 810986, "rejected": 17543},
            {"stage": "difficulty", "status": "reused", "processed": 264480, "total": 265324, "rejected": 844},
            {"stage": "selection", "status": "failed", "processed": 164295, "total": None, "rejected": 163976},
            {"stage": "fusion", "status": "failed", "processed": 18, "total": None, "rejected": 0},
        ]
        older_stages = [
            {**stage, "status": "completed", "processed": stage.get("total") or stage.get("processed", 0)}
            for stage in latest_stages
        ]
        older_stages[-2]["processed"] = 300000
        older_workflow = {
            "status": "completed",
            "current_stage": "complete",
            "stages": older_stages,
        }
        latest_failure = {
            "status": "failed",
            "current_stage": "fusion",
            "stages": latest_stages,
        }
        resumed_cache_reuse = {
            "status": "running",
            "current_stage": "alignment",
            "stages": [
                {
                    **stage,
                    "status": "reused" if stage["stage"] not in {"selection", "fusion"} else "failed",
                }
                for stage in latest_stages
            ],
        }

        checkpoint = _resume_checkpoint({
            "progress": 100,
            "resume_history": [{"progress": 99.9, "workflow": older_workflow}],
            "workflow": resumed_cache_reuse,
            "resume_workflow": latest_failure,
        })

        self.assertIsNotNone(checkpoint)
        self.assertEqual(checkpoint["current_stage"], "selection")
        self.assertEqual(checkpoint["resume_checkpoint_stage"], "selection")
        self.assertEqual(checkpoint["resume_progress"], 99.0)
        stages = {stage["stage"]: stage for stage in checkpoint["stages"]}
        self.assertEqual(stages["selection"]["processed"], 164295)
        self.assertEqual(stages["fusion"]["processed"], 18)

    def test_scan_endpoint_passes_selected_parser_modules_to_background_scan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_dir = root / "replays"
            chart_dir = root / "charts"
            replay_dir.mkdir()
            chart_dir.mkdir()

            previous_store = app.state.store
            previous_registry = app.state.registry
            store = Store(root / "metrics.sqlite3")
            app.state.store = store
            app.state.registry = ModuleRegistry(root / "modules")
            try:
                client = TestClient(app)
                response = client.post("/api/scans", json={
                    "replay_dir": str(replay_dir),
                    "chart_dir": str(chart_dir),
                    "module_selection": {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                    "module_parameters": {},
                })
                self.assertEqual(response.status_code, 200)
                scan_id = response.json()["scan_id"]
                result = None
                for _ in range(100):
                    candidate = client.get(f"/api/scans/{scan_id}").json()
                    if candidate.get("status") in {"completed", "failed"}:
                        result = candidate
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(result)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(
                    result["module_config"]["module_selection"],
                    {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                )
            finally:
                app.state.store = previous_store
                app.state.registry = previous_registry
                store.close()


class ScanHistoryApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.previous_store = app.state.store
        self.store = Store(self.root / "metrics.sqlite3")
        app.state.store = self.store
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.state.store = self.previous_store
        self.store.close()
        self.temporary.cleanup()

    def test_scan_parse_flow_resolves_database_inventory_file(self) -> None:
        scan_id = "scan-parse-inventory"
        replay_path = str(self.root / "Replay.mrv")
        self.store.put_record("scans", scan_id, {
            "scan_id": scan_id,
            "status": "completed",
            "inventory_storage_id": scan_id,
            "module_config": {},
        })
        self.store.put_scan_files(scan_id, [{
            "replay_path": replay_path,
            "replay_name": "Replay.mrv",
            "status": "matched",
            "reason": None,
        }])

        response = self.client.get(
            f"/api/scans/{scan_id}/parse-flow",
            params={"replay_path": replay_path},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["file"]["replay_path"], replay_path)
        self.assertEqual(response.json()["nodes"][-1]["data"]["matched"], True)

    def test_legacy_scan_file_api_pages_without_returning_full_inventory(self) -> None:
        scan_id = "scan-legacy-paged"
        files = [
            {
                "replay_path": str(self.root / f"Replay-{index:03}.mrv"),
                "replay_name": f"Replay-{index:03}.mrv",
                "player_name": "Player",
                "status": "matched",
            }
            for index in range(120)
        ]
        self.store.put_record("scans", scan_id, {
            "scan_id": scan_id,
            "status": "completed",
            "inventory_storage_id": scan_id,
            "files": files,
            "items": [{"large": "aligned payload"}],
        })

        page = self.client.get(f"/api/scans/{scan_id}/files?offset=80&limit=20")
        metadata = self.client.get(f"/api/scans/{scan_id}")

        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(page.json()["total"], 120)
        self.assertEqual(len(page.json()["items"]), 20)
        self.assertEqual(page.json()["items"][0]["replay_name"], "Replay-080.mrv")
        latest = self.client.get(f"/api/scans/{scan_id}/files?limit=1&newest_first=true")
        self.assertEqual(latest.json()["items"][0]["replay_name"], "Replay-119.mrv")
        searched = self.client.get(f"/api/scans/{scan_id}/files?limit=20&q=Replay-08")
        self.assertEqual(searched.json()["total"], 10)
        self.assertEqual(metadata.status_code, 200, metadata.text)
        self.assertNotIn("files", metadata.json())
        self.assertNotIn("items", metadata.json())
        self.assertNotIn("inventory_storage_id", metadata.json())

    def test_scan_history_summarizes_jobs_in_creation_order(self) -> None:
        self.store.put_record("scans", "scan-completed", {
            "scan_id": "scan-completed",
            "status": "scanning",
            "progress": 1,
            "message": "初始化",
            "replay_count": 8,
            "matched_count": 6,
            "eligible_count": 5,
            "rejected_count": 3,
        })
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE scans SET created_at = ? WHERE id = ?",
                ("2026-01-01T00:00:00+00:00", "scan-completed"),
            )
        self.store.put_record("jobs", "scan-completed", {
            "status": "completed",
            "progress": 100,
            "message": "扫描完成",
            "replay_count": 8,
            "matched_count": 6,
            "eligible_count": 5,
            "rejected_count": 3,
        })
        self.store.put_record("scans", "scan-completed", {
            "scan_id": "scan-completed",
            "status": "completed",
            "progress": 100,
            "message": "扫描完成",
            "replay_count": 8,
            "matched_count": 6,
            "eligible_count": 5,
            "rejected_count": 3,
        })

        self.store.put_record("scans", "scan-running", {
            "scan_id": "scan-running",
            "status": "scanning",
            "progress": 1,
            "message": "正在排队扫描…",
            "replay_count": 0,
            "matched_count": 0,
            "eligible_count": 0,
            "rejected_count": 0,
        })
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE scans SET created_at = ? WHERE id = ?",
                ("2026-01-02T00:00:00+00:00", "scan-running"),
            )
        self.store.put_record("jobs", "scan-running", {
            "status": "scanning",
            "progress": 53.125,
            "message": "已检查约 1024 个文件…",
            "replay_count": 0,
            "matched_count": 0,
            "eligible_count": 0,
            "rejected_count": 0,
        })

        response = self.client.get("/api/scans")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"items", "total", "limit", "offset"})
        self.assertEqual((body["total"], body["limit"], body["offset"]), (2, 20, 0))
        self.assertEqual(
            [item["scan_id"] for item in body["items"]],
            ["scan-running", "scan-completed"],
        )
        running, completed = body["items"]
        required_fields = {
            "scan_id",
            "status",
            "progress",
            "message",
            "created_at",
            "replay_count",
            "matched_count",
            "eligible_count",
            "rejected_count",
        }
        self.assertTrue(all(required_fields <= set(item) for item in body["items"]))
        self.assertEqual(
            {key: running[key] for key in ("status", "progress", "message")},
            {
                "status": "scanning",
                "progress": 53.125,
                "message": "已检查约 1024 个文件…",
            },
        )
        self.assertEqual(
            {key: completed[key] for key in ("status", "progress", "message")},
            {
                "status": "completed",
                "progress": 100,
                "message": "扫描完成",
            },
        )
        self.assertEqual(
            {key: completed[key] for key in (
                "replay_count",
                "matched_count",
                "eligible_count",
                "rejected_count",
            )},
            {
                "replay_count": 8,
                "matched_count": 6,
                "eligible_count": 5,
                "rejected_count": 3,
            },
        )
        self.assertEqual(completed["created_at"], "2026-01-01T00:00:00+00:00")
        index_names = {
            row["name"]
            for row in self.store._connection.execute("PRAGMA index_list(scans)")
        }
        self.assertIn("scans_created_at_idx", index_names)

        page_response = self.client.get("/api/scans?limit=1&offset=1")
        self.assertEqual(page_response.status_code, 200)
        page = page_response.json()
        self.assertEqual((page["total"], page["limit"], page["offset"]), (2, 1, 1))
        self.assertEqual([item["scan_id"] for item in page["items"]], ["scan-completed"])

    def test_scan_file_api_returns_paged_inventory_records(self) -> None:
        self.store.put_record("scans", "scan-paged", {
            "scan_id": "scan-paged",
            "inventory_storage_id": "scan-paged",
            "status": "completed",
            "players": [],
        })
        self.store.put_scan_files("scan-paged", [
            {
                "replay_path": f"C:\\replays\\Replay-{index:03}.mrv",
                "replay_name": f"Replay-{index:03}.mrv",
                "player_name": "Player",
                "status": "matched",
                "eligible": True,
            }
            for index in range(5)
        ])

        response = self.client.get("/api/scans/scan-paged/files?offset=2&limit=2&q=Replay-00")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 5)
        self.assertEqual([item["replay_name"] for item in response.json()["items"]], [
            "Replay-002.mrv", "Replay-003.mrv",
        ])

    def test_vite_preview_origin_can_use_local_mutation_api(self) -> None:
        response = self.client.put(
            "/api/settings",
            json={},
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(response.status_code, 200)

        non_raising_client = TestClient(app, raise_server_exceptions=False)
        rejected = non_raising_client.get(
            "/api/analyses",
            headers={"Origin": "http://127.0.0.1:5175"},
        )
        self.assertEqual(rejected.status_code, 403)


class TaskManagementApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.previous_store = app.state.store
        self.previous_scan_events = app.state.scan_cancel_events
        self.previous_scan_futures = app.state.scan_futures
        self.previous_analysis_events = app.state.analysis_cancel_events
        self.previous_analysis_futures = app.state.analysis_futures
        self.store = Store(Path(self.temporary.name) / "metrics.sqlite3")
        app.state.store = self.store
        app.state.scan_cancel_events = {}
        app.state.scan_futures = {}
        app.state.analysis_cancel_events = {}
        app.state.analysis_futures = {}
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.state.store = self.previous_store
        app.state.scan_cancel_events = self.previous_scan_events
        app.state.scan_futures = self.previous_scan_futures
        app.state.analysis_cancel_events = self.previous_analysis_events
        app.state.analysis_futures = self.previous_analysis_futures
        self.store.close()
        self.temporary.cleanup()

    def test_job_history_lists_running_scan_and_queued_analysis_details(self) -> None:
        self.store.put_record("scans", "scan-running", {
            "scan_id": "scan-running",
            "status": "scanning",
            "replay_count": 4,
        })
        self.store.put_record("jobs", "scan-running", {
            "id": "scan-running",
            "task_type": "scan",
            "status": "scanning",
            "progress": 42.5,
            "message": "解析回放",
            "replay_count": 4,
        })
        self.store.put_record("jobs", "analysis-queued", {
            "id": "analysis-queued",
            "task_type": "analysis",
            "scan_id": "scan-running",
            "player_name": "Test player",
            "status": "queued",
            "progress": 0,
            "message": "分析任务已排队…",
            "error": None,
        })
        event = threading.Event()
        app.state.analysis_cancel_events["analysis-queued"] = event
        app.state.analysis_futures["analysis-queued"] = Future()

        response = self.client.get("/api/jobs?limit=20&offset=0")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total"], 2)
        self.assertEqual({item["id"] for item in body["items"]}, {"analysis-queued", "scan-running"})
        analysis = next(item for item in body["items"] if item["id"] == "analysis-queued")
        scan = next(item for item in body["items"] if item["id"] == "scan-running")
        self.assertEqual(analysis["task_type"], "analysis")
        self.assertEqual(analysis["player_name"], "Test player")
        self.assertTrue(analysis["cancelable"])
        self.assertFalse(analysis["deletable"])
        self.assertEqual(scan["progress"], 42.5)
        self.assertEqual(
            scan["cancel_reason"],
            "此任务由其他服务实例启动，当前服务无法取消。",
        )

    def test_job_progress_endpoint_returns_compact_workflow(self) -> None:
        job_id = "analysis-progress"
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "running",
            "progress": 92.5,
            "message": "计算 ACC",
            "configuration": {"large": "configuration" * 1000},
            "workflow": {
                "status": "running",
                "current_stage": "accuracy",
                "current_item": {
                    "file_name": "active.mrv",
                    "player_name": "Player",
                    "status": "scored",
                    "stage": "accuracy",
                    "data": {"observations": ["large payload"] * 500},
                },
                "stages": [{
                    "stage": "accuracy",
                    "status": "running",
                    "unit": "fragment_window",
                    "processed": 617000,
                    "total": 640000,
                    "rejected": 23,
                    "rejection_reasons": {},
                    "last_item": {"data": {"large": "stage payload" * 500}},
                }],
            },
        })

        response = self.client.get(f"/api/jobs/{job_id}/progress")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["progress"], 92.5)
        self.assertEqual(body["workflow"]["stages"][0]["processed"], 617000)
        self.assertNotIn("configuration", body)
        self.assertNotIn("data", body["workflow"]["current_item"])
        self.assertNotIn("last_item", body["workflow"]["stages"][0])

    def test_job_progress_endpoint_prefers_live_snapshot(self) -> None:
        job_id = "analysis-live-progress"
        app.state.live_job_progress[job_id] = {
            "id": job_id,
            "status": "running",
            "progress": 94.5,
            "message": "正在复用缓存",
            "error": None,
            "analysis_id": None,
            "workflow": {"current_stage": "accuracy", "stages": []},
        }
        try:
            with patch.object(
                self.store,
                "get_job_progress",
                side_effect=AssertionError("live progress should not query SQLite"),
            ):
                response = self.client.get(f"/api/jobs/{job_id}/progress")
        finally:
            app.state.live_job_progress.pop(job_id, None)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["progress"], 94.5)
        self.assertEqual(response.json()["workflow"]["current_stage"], "accuracy")

    def test_queued_analysis_can_be_cancelled_from_generic_task_api(self) -> None:
        job_id = "analysis-queued"
        event = threading.Event()
        future = Future()
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "queued",
            "progress": 0,
            "message": "分析任务已排队…",
        })
        app.state.analysis_cancel_events[job_id] = event
        app.state.analysis_futures[job_id] = future

        response = self.client.post(f"/api/jobs/{job_id}/cancel")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "job_id": job_id,
            "status": "cancelled",
            "cancelled": True,
        })
        self.assertTrue(event.is_set())
        self.assertTrue(future.cancelled())
        self.assertEqual(self.store.get_record("jobs", job_id)["status"], "cancelled")

    def test_running_analysis_stops_cooperatively_and_keeps_cancelled_status(self) -> None:
        job_id = "analysis-running"
        cancel_event = threading.Event()
        future = Future()
        future.set_running_or_notify_cancel()
        started = threading.Event()
        release = threading.Event()
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "running",
            "progress": 10,
            "message": "开始分析",
        })
        app.state.analysis_cancel_events[job_id] = cancel_event
        app.state.analysis_futures[job_id] = future

        def fake_analysis(*, progress: Callable[[int, str], None], **_object: object) -> dict[str, object]:
            progress(20, "处理中")
            started.set()
            if not release.wait(timeout=3):
                raise TimeoutError("Test-controlled analysis stage was not released.")
            return {}

        with patch("backend.app.pipeline.run_player_analysis", side_effect=fake_analysis):
            worker = threading.Thread(
                target=_run_analysis,
                args=(job_id, {}, {"name": "Test player"}, {}, cancel_event),
            )
            worker.start()
            self.assertTrue(started.wait(timeout=2))

            response = self.client.post(f"/api/jobs/{job_id}/cancel")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "cancelling")

            release.set()
            worker.join(timeout=3)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.store.get_record("jobs", job_id)["status"], "cancelled")
        self.assertIsNone(self.store.get_record("jobs", job_id).get("analysis_id"))
        self.assertEqual(self.store.list_analysis_summaries(10, 0)[1], 0)

    def test_failed_analysis_preserves_last_reported_progress(self) -> None:
        job_id = "analysis-failure-progress"
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "running",
            "progress": 97.25,
            "message": "开始分析",
        })

        def fail_after_progress(*, progress: Callable[[float, str], None], **_kwargs: object) -> dict[str, object]:
            progress(98.374, "逐片段评分")
            raise RuntimeError("test failure")

        with (
            patch("backend.app.pipeline.run_player_analysis", side_effect=fail_after_progress),
            self.assertLogs("backend.app.main", level="ERROR"),
        ):
            _run_analysis(job_id, {}, {"name": "Test player"}, {})

        failed_job = self.store.get_record("jobs", job_id)
        self.assertEqual(failed_job["status"], "failed")
        self.assertEqual(failed_job["progress"], 98.374)

    def test_completed_analysis_cannot_be_changed_back_to_cancelling(self) -> None:
        job_id = "analysis-completed"
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "completed",
            "progress": 100,
        })

        response = self.client.post(f"/api/jobs/{job_id}/cancel")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "job_id": job_id,
            "status": "completed",
            "cancelled": False,
        })
        self.assertEqual(self.store.get_record("jobs", job_id)["status"], "completed")

    def test_scan_and_analysis_history_can_be_deleted(self) -> None:
        self.store.put_record("scans", "scan-done", {
            "scan_id": "scan-done",
            "status": "completed",
        })
        self.store.put_record("jobs", "scan-done", {
            "id": "scan-done",
            "task_type": "scan",
            "status": "completed",
        })
        self.store.put_record("analyses", "analysis-done", {
            "analysis_id": "analysis-done",
            "job_id": "analysis-job",
        })
        self.store.put_record("jobs", "analysis-job", {
            "id": "analysis-job",
            "task_type": "analysis",
            "status": "completed",
            "analysis_id": "analysis-done",
        })

        scan_response = self.client.delete("/api/jobs/scan-done")
        analysis_response = self.client.delete("/api/analyses/analysis-done")

        self.assertEqual(scan_response.status_code, 200, scan_response.text)
        self.assertEqual(analysis_response.status_code, 200, analysis_response.text)
        self.assertIsNone(self.store.get_record("scans", "scan-done"))
        self.assertIsNone(self.store.get_record("jobs", "scan-done"))
        self.assertIsNone(self.store.get_record("analyses", "analysis-done"))
        self.assertIsNone(self.store.get_record("jobs", "analysis-job"))

    def test_scan_cannot_be_deleted_while_analysis_is_active(self) -> None:
        self.store.put_record("scans", "scan-in-use", {"scan_id": "scan-in-use", "status": "completed"})
        self.store.put_record("jobs", "scan-in-use", {"id": "scan-in-use", "status": "completed"})
        self.store.put_record("jobs", "analysis-active", {
            "id": "analysis-active",
            "task_type": "analysis",
            "scan_id": "scan-in-use",
            "status": "running",
        })

        jobs_response = self.client.get("/api/jobs")
        response = self.client.delete("/api/jobs/scan-in-use")

        self.assertFalse(next(item for item in jobs_response.json()["items"] if item["id"] == "scan-in-use")["deletable"])
        self.assertEqual(response.status_code, 409)
        self.assertIsNotNone(self.store.get_record("scans", "scan-in-use"))


class ScanCancellationApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.previous_store = app.state.store
        self.previous_events = app.state.scan_cancel_events
        self.previous_futures = app.state.scan_futures
        self.store = Store(Path(self.temporary.name) / "metrics.sqlite3")
        app.state.store = self.store
        app.state.scan_cancel_events = {}
        app.state.scan_futures = {}
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.state.store = self.previous_store
        app.state.scan_cancel_events = self.previous_events
        app.state.scan_futures = self.previous_futures
        self.store.close()
        self.temporary.cleanup()

    def _put_running_scan(self, scan_id: str) -> None:
        self.store.put_record("scans", scan_id, {
            "scan_id": scan_id,
            "status": "scanning",
            "progress": 1,
            "players": [],
            "files": [],
            "replay_count": 0,
            "message": "正在排队扫描…",
        })
        self.store.put_record("jobs", scan_id, {
            "id": scan_id,
            "status": "scanning",
            "progress": 1,
            "message": "正在排队扫描…",
        })

    def test_cancels_queued_scan_and_marks_terminal_status(self) -> None:
        scan_id = "queued-scan"
        self._put_running_scan(scan_id)
        event = threading.Event()
        future = Future()
        app.state.scan_cancel_events[scan_id] = event
        app.state.scan_futures[scan_id] = future

        response = self.client.post(f"/api/scans/{scan_id}/cancel")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "scan_id": scan_id,
            "status": "cancelled",
            "cancelled": True,
        })
        self.assertTrue(event.is_set())
        self.assertTrue(future.cancelled())
        self.assertEqual(self.store.get_record("jobs", scan_id)["status"], "cancelled")
        self.assertEqual(self.store.get_record("scans", scan_id)["status"], "cancelled")
        self.assertNotIn(scan_id, app.state.scan_cancel_events)

    def test_running_task_checks_cancel_event_and_marks_cancelled(self) -> None:
        scan_id = "running-scan"
        self._put_running_scan(scan_id)
        event = threading.Event()
        event.set()
        app.state.scan_cancel_events[scan_id] = event

        _run_scan(scan_id, [], [], {}, {}, [], event)

        self.assertEqual(self.store.get_record("jobs", scan_id)["status"], "cancelled")
        self.assertEqual(self.store.get_record("scans", scan_id)["status"], "cancelled")
        self.assertNotIn(scan_id, app.state.scan_cancel_events)

    def test_cancel_during_scan_finalization_wins_over_completed_status(self) -> None:
        scan_id = "finalizing-scan"
        self._put_running_scan(scan_id)
        event = threading.Event()
        app.state.scan_cancel_events[scan_id] = event

        def finish_scan(*args: object, **kwargs: object) -> dict[str, object]:
            event.set()
            return {
                "status": "completed",
                "players": [],
                "files": [],
                "items": [],
                "replay_count": 0,
                "matched_count": 0,
                "eligible_count": 0,
                "rejected_count": 0,
                "message": "扫描完成",
            }

        with patch("backend.app.main.scan_directories", side_effect=finish_scan):
            _run_scan(scan_id, [], [], {}, {}, [], event)

        self.assertEqual(self.store.get_record("jobs", scan_id)["status"], "cancelled")
        self.assertEqual(self.store.get_record("scans", scan_id)["status"], "cancelled")

    def test_scan_progress_writes_are_throttled_and_final_progress_is_saved(self) -> None:
        from backend.app.main import _save_job

        scan_id = "throttled-scan"
        event = threading.Event()
        app.state.scan_cancel_events[scan_id] = event
        clock = [0.0]
        save_calls: list[dict[str, object]] = []
        save_job = _save_job

        def tracked_save_job(store: Store, job_id: str, **changes: object) -> dict[str, object]:
            save_calls.append(dict(changes))
            return save_job(store, job_id, **changes)

        def fake_scan(
            store: Store,
            replay_directories: list[str],
            chart_directories: list[str],
            progress: Callable[[float, str], None],
            **kwargs: object,
        ) -> dict[str, object]:
            for index in range(1000):
                progress(6.0 + index * 0.08, f"解析回放（{index + 1}/1000）")
                clock[0] += 0.001
            progress(100.0, "扫描完成")
            return {
                "status": "completed",
                "players": [],
                "files": [],
                "items": [],
                "replay_count": 0,
                "matched_count": 0,
                "eligible_count": 0,
                "rejected_count": 0,
                "message": "扫描完成",
            }

        with (
            patch("backend.app.main.monotonic", side_effect=lambda: clock[0]),
            patch("backend.app.main._save_job", side_effect=tracked_save_job),
            patch("backend.app.main.scan_directories", side_effect=fake_scan),
        ):
            _run_scan(scan_id, [], [], {}, {}, [], event)

        scanning_writes = [call for call in save_calls if call.get("status") == "scanning"]
        self.assertLessEqual(len(scanning_writes), 4)
        self.assertTrue(all(call.get("progress", 0) < 100 for call in scanning_writes))
        self.assertEqual(self.store.get_record("jobs", scan_id)["status"], "completed")
        self.assertEqual(self.store.get_record("jobs", scan_id)["progress"], 100)

    def test_legacy_task_from_another_service_cannot_be_cancelled(self) -> None:
        scan_id = "legacy-scan"
        self._put_running_scan(scan_id)

        response = self.client.post(f"/api/scans/{scan_id}/cancel")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.store.get_record("jobs", scan_id)["status"], "scanning")


class OsuSourceDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _make_install(self, install_root: Path) -> Path:
        install_root.mkdir(parents=True, exist_ok=True)
        (install_root / "osu!.exe").touch()
        (install_root / "Songs").mkdir(exist_ok=True)
        return install_root

    def test_detects_explicit_osu_root_before_common_drive_search(self) -> None:
        install_root = self._make_install(self.root / "custom-osu")

        with (
            patch.dict(os.environ, {
                "OSU_ROOT": str(install_root),
                "LOCALAPPDATA": str(self.root / "local"),
            }),
            patch("backend.app.main._osu_registry_roots", return_value=[]),
            patch("backend.app.main._local_drive_roots", return_value=[]),
        ):
            self.assertEqual(_detect_osu_root(), install_root.resolve())

    def test_detects_registered_osu_root_before_common_drive_search(self) -> None:
        install_root = self._make_install(self.root / "registered-osu")

        with (
            patch.dict(os.environ, {
                "OSU_ROOT": "",
                "LOCALAPPDATA": str(self.root / "local"),
            }),
            patch("backend.app.main._osu_registry_roots", return_value=[install_root]),
            patch("backend.app.main._local_drive_roots", return_value=[]),
        ):
            self.assertEqual(_detect_osu_root(), install_root.resolve())

    def test_detects_install_at_common_path_on_fixed_drive(self) -> None:
        drive_root = self.root / "E"
        install_root = self._make_install(drive_root / "osu!")

        with (
            patch.dict(os.environ, {
                "OSU_ROOT": "",
                "LOCALAPPDATA": str(self.root / "local"),
            }),
            patch("backend.app.main._osu_registry_roots", return_value=[]),
            patch("backend.app.main._local_drive_roots", return_value=[drive_root]),
        ):
            self.assertEqual(_detect_osu_root(), install_root.resolve())

    def test_uses_data_replays_and_configured_beatmap_directory(self) -> None:
        install_root = self._make_install(self.root / "osu")
        replay_dir = install_root / "Data" / "r"
        replay_dir.mkdir(parents=True)
        (install_root / "Replays").mkdir()
        configured_charts = install_root / "configured-beatmaps"
        configured_charts.mkdir()
        (install_root / "osu!.testuser.cfg").write_text(
            "BeatmapDirectory = configured-beatmaps\n",
            encoding="utf-8",
        )
        (install_root / "osu!.cfg").write_text(
            "BeatmapDirectory = Songs\n",
            encoding="utf-8",
        )

        with (
            patch.dict(os.environ, {
                "MALODY_V_ROOT": str(self.root / "missing-malody"),
                "USERNAME": "testuser",
            }),
            patch("backend.app.main._detect_osu_root", return_value=install_root),
        ):
            sources = _available_sources()

        osu_source = next(source for source in sources if source["id"] == "osu")
        self.assertEqual(osu_source["replay_dir"], str(replay_dir.resolve()))
        self.assertEqual(osu_source["chart_dir"], str(configured_charts.resolve()))

    def test_uses_export_directory_when_data_replays_is_missing(self) -> None:
        install_root = self._make_install(self.root / "osu")
        export_dir = install_root / "Exports"
        export_dir.mkdir()

        with (
            patch.dict(os.environ, {"MALODY_V_ROOT": str(self.root / "missing-malody")}),
            patch("backend.app.main._detect_osu_root", return_value=install_root),
        ):
            sources = _available_sources()

        osu_source = next(source for source in sources if source["id"] == "osu")
        self.assertEqual(osu_source["replay_dir"], str(export_dir.resolve()))

    def test_does_not_offer_install_root_as_replay_directory(self) -> None:
        install_root = self._make_install(self.root / "osu")
        (install_root / "sample.osr").touch()

        with (
            patch.dict(os.environ, {"MALODY_V_ROOT": str(self.root / "missing-malody")}),
            patch("backend.app.main._detect_osu_root", return_value=install_root),
        ):
            sources = _available_sources()

        self.assertFalse(any(source["id"] == "osu" for source in sources))

    def test_malody_quick_source_is_unchanged(self) -> None:
        malody_root = self.root / "MalodyV"
        replay_dir = malody_root / "replay"
        chart_dir = malody_root / "chart"
        replay_dir.mkdir(parents=True)
        chart_dir.mkdir()

        with (
            patch.dict(os.environ, {"MALODY_V_ROOT": str(malody_root)}),
            patch("backend.app.main._detect_osu_root", return_value=None),
        ):
            sources = _available_sources()

        self.assertEqual(sources, [{
            "id": "malodyv",
            "label": "MalodyV",
            "replay_dir": str(replay_dir.resolve()),
            "chart_dir": str(chart_dir.resolve()),
        }])


class AnalysisApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.previous_store = app.state.store
        self.previous_executor = app.state.executor
        self.store = Store(self.root / "metrics.sqlite3")
        self.executor = RecordingExecutor()
        app.state.store = self.store
        app.state.executor = self.executor
        self.scan = {
            "scan_id": "scan-1",
            "status": "completed",
            "players": [
                {"key": "player-1", "name": "Player", "source": "malody"},
                {"key": "player-2", "name": "Player Alias", "source": "malody"},
                {"key": "osu:name:player", "name": "Player", "source": "osu"},
            ],
            "items": [
                {"player_key": "player-1", "source": "malody", "eligible": True, "chart_hash": "chart-1"},
                {"player_key": "player-2", "source": "malody", "eligible": True, "chart_hash": "chart-2"},
                {"player_key": "osu:name:player", "source": "osu", "eligible": True},
            ],
            "module_config": {
                "module_selection": {
                    "replay_parser": "custom-replay-parser",
                    "chart_parser": "custom-chart-parser",
                },
                "module_parameters": {
                    "custom-replay-parser": {"mode": "strict", "offset": 5},
                    "custom-chart-parser": {"format": "extended"},
                },
            },
        }
        self.store.put_record("scans", "scan-1", self.scan)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.state.store = self.previous_store
        app.state.executor = self.previous_executor
        self.store.close()
        self.temporary.cleanup()

    def _put_analysis(
        self,
        analysis_id: str,
        created_at: str,
        player_name: str,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "analysis_id": analysis_id,
            "player_name": player_name,
            "created_at": created_at,
            "summary": {
                "coverage": 0.75,
                "effective_seconds": 750.0,
                "target_seconds": 1000.0,
                "segment_count": 12,
                "replay_count": 3,
                "chart_count": 2,
                "private_summary_detail": "must not be exposed",
            },
            "configuration_snapshot": {
                "source_types": ["malody", "osu"],
                "source_rules": {
                    "malody": {"timing_delta_rule": "malody-test-v1"},
                    "osu": {"timing_delta_rule": "osu-test-v1"},
                },
                "selected_fusion": "weighted-mean",
                "compare_fusion": True,
                "parameters": {
                    "weight_by": "duration",
                    "miss_windows": [50, 100, 200],
                },
            },
            "dimensions": [
                {
                    "id": "rc-total",
                    "label": "RC",
                    "scope": "RC",
                    "level": "total",
                    "score": 123.4,
                    "values": {
                        "burst": {
                            "50": {"weighted": 11.5, "recomputed": 12.5},
                            "100": {"weighted": 13.5},
                        },
                        "regular": {
                            "50": {"weighted": 21.5},
                            "100": {"weighted": 123.4, "recomputed": 223.4},
                        },
                        "endurance": {
                            "50": {"weighted": 31.5},
                            "100": {"weighted": 133.4, "recomputed": 143.4},
                        },
                    },
                },
            ],
            "segments": [{"private_segment_detail": "must not be exposed"}],
        }
        self.store.put_record("analyses", analysis_id, result)
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE analyses SET created_at = ? WHERE id = ?",
                (created_at, analysis_id),
            )
        return result

    def test_resume_analysis_reuses_original_job_and_saved_configuration(self) -> None:
        job_id = "failed-analysis"
        configuration = {
            "scan_id": "scan-1",
            "player_keys": ["player-1"],
            "player_selection": {"mode": "manual", "original_player_keys": ["player-1"]},
            "parameters": {"min_accuracy": 90},
            "module_selection": {"replay_parser": "custom-replay-parser", "chart_parser": "custom-chart-parser"},
            "module_parameters": {},
        }
        historical_stages = [
            {"stage": "input_filter", "status": "completed", "processed": 9877, "total": 9922, "rejected": 45},
            {"stage": "chart_parse", "status": "failed", "processed": 9877, "total": 9877, "rejected": 0},
            {"stage": "replay_parse", "status": "failed", "processed": 9820, "total": 9877, "rejected": 57},
            {"stage": "alignment", "status": "failed", "processed": 9711, "total": 9877, "rejected": 128},
            {"stage": "classification", "status": "failed", "processed": 4179, "total": 4179, "rejected": 44},
            {"stage": "labels", "status": "reused", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "segmentation", "status": "reused", "processed": 4179, "total": 4179, "rejected": 0},
            {"stage": "accuracy", "status": "pending", "processed": 0, "total": None, "rejected": 0},
        ]
        interrupted_stages = [
            {"stage": "input_filter", "status": "cancelled", "processed": 0, "total": 9922, "rejected": 0},
            {"stage": "chart_parse", "status": "cancelled", "processed": 4919, "total": 9922, "rejected": 0},
            {"stage": "replay_parse", "status": "cancelled", "processed": 4862, "total": 9922, "rejected": 57},
            {"stage": "alignment", "status": "cancelled", "processed": 4787, "total": 9922, "rejected": 91},
            {"stage": "classification", "status": "cancelled", "processed": 2435, "total": None, "rejected": 35},
            *historical_stages[5:],
        ]
        failed_job = {
            "id": job_id,
            "task_type": "analysis",
            "scan_id": "scan-1",
            "configuration": configuration,
            "status": "running",
            "progress": 83.1,
            "message": "分析已取消。",
            "resume_history": [{
                "status": "failed",
                "progress": 90,
                "workflow": {"status": "failed", "current_stage": "alignment", "stages": historical_stages},
            }],
            "workflow": {"status": "cancelled", "current_stage": "alignment", "stages": interrupted_stages},
        }
        self.store.put_record("jobs", job_id, failed_job)
        previous_lock = app.state.analysis_task_lock
        previous_events = app.state.analysis_cancel_events
        previous_futures = app.state.analysis_futures
        app.state.analysis_task_lock = threading.RLock()
        app.state.analysis_cancel_events = {}
        app.state.analysis_futures = {}
        try:
            response = self.client.post(f"/api/jobs/{job_id}/resume")
        finally:
            app.state.analysis_task_lock = previous_lock
            app.state.analysis_cancel_events = previous_events
            app.state.analysis_futures = previous_futures

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job_id"], job_id)
        self.assertEqual(len(self.executor.submissions), 1)
        function, args, _ = self.executor.submissions[0]
        self.assertIs(function, _run_analysis)
        self.assertEqual(args[0], job_id)
        self.assertEqual(args[1]["scan_id"], "scan-1")
        self.assertEqual(args[3], configuration)
        self.assertEqual(len(args), 6)
        self.assertEqual(args[5]["resume_checkpoint_stage"], "accuracy")
        self.assertEqual(args[5]["resume_progress"], 83.1)
        self.assertEqual(
            [stage["status"] for stage in args[5]["stages"][:7]],
            ["reused"] * 7,
        )
        self.assertEqual(args[5]["stages"][7]["status"], "pending")
        resumed = self.store.get_record("jobs", job_id)
        self.assertEqual(resumed["status"], "queued")
        self.assertEqual(resumed["progress"], 83.1)
        self.assertEqual(resumed["resume_workflow"], args[5])

    @staticmethod
    def _direct_request(method: str, path: str) -> Request:
        return Request({
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [],
            "server": ("testserver", 80),
            "client": ("testclient", 12345),
        })

    def test_analysis_list_is_paginated_compact_and_newest_first(self) -> None:
        first = self._put_analysis("analysis-old", "2026-01-01T00:00:00+00:00", "Old")
        self._put_analysis("analysis-middle", "2026-02-01T00:00:00+00:00", "Middle")
        self._put_analysis("analysis-new", "2026-03-01T00:00:00+00:00", "New")

        response = self.client.get("/api/analyses?limit=2&offset=1")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"items", "total", "limit", "offset"})
        self.assertEqual((body["total"], body["limit"], body["offset"]), (3, 2, 1))
        self.assertEqual(
            [item["analysis_id"] for item in body["items"]],
            ["analysis-middle", "analysis-old"],
        )
        card = body["items"][0]
        self.assertEqual(
            set(card),
            {
                "analysis_id",
                "player_name",
                "created_at",
                "summary",
                "configuration_snapshot",
            },
        )
        self.assertEqual(card["player_name"], "Middle")
        self.assertEqual(
            card["summary"],
            {
                "coverage": 0.75,
                "effective_seconds": 750.0,
                "target_seconds": 1000.0,
                "segment_count": 12,
                "replay_count": 3,
                "chart_count": 2,
            },
        )
        configuration_snapshot = card["configuration_snapshot"]
        self.assertEqual(configuration_snapshot["source_types"], ["malody", "osu"])
        self.assertEqual(
            configuration_snapshot["source_rules"]["malody"]["timing_delta_rule"],
            "malody-test-v1",
        )
        self.assertEqual(
            configuration_snapshot["dimension_summary"],
            [{
                "id": "rc-total",
                "label": "RC",
                "scope": "RC",
                "level": "total",
                "score": 123.4,
            }],
        )
        self.assertEqual(
            configuration_snapshot["label"],
            "片段级加权 · 按时长加权 · 判窗 50/100/200ms（并列比较）",
        )
        self.assertEqual(configuration_snapshot["selected_fusion"], "weighted-mean")
        self.assertTrue(configuration_snapshot["compare_fusion"])
        self.assertNotIn("segments", card)
        self.assertNotIn("private_segment_detail", response.text)
        self.assertNotIn("private_summary_detail", response.text)
        self.assertNotIn("must not be exposed", response.text)

        detail = self.client.get(f"/api/analyses/{first['analysis_id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["segments"], first["segments"])

    def test_analysis_list_validates_pagination(self) -> None:
        for query in (
            "limit=0",
            "limit=101",
            "limit=1.5",
            "offset=-1",
            "offset=9223372036854775808",
        ):
            with self.subTest(query=query):
                response = self.client.get(f"/api/analyses?{query}")
                self.assertEqual(response.status_code, 422)

    def test_analysis_list_rejects_untrusted_origin(self) -> None:
        response = self.client.get(
            "/api/analyses",
            headers={"Origin": "https://untrusted.example"},
        )

        self.assertEqual(response.status_code, 403)

    def test_analysis_detail_rejects_untrusted_origin(self) -> None:
        self._put_analysis("analysis-private", "2026-03-01T00:00:00+00:00", "Private")

        response = self.client.get(
            "/api/analyses/analysis-private",
            headers={"Origin": "https://untrusted.example"},
        )

        self.assertEqual(response.status_code, 403)

    def test_segment_lifecycle_returns_saved_values_and_marks_missing_stages(self) -> None:
        replay_sha = "a" * 64
        self._put_analysis("analysis-lifecycle", "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", "analysis-lifecycle")
        analysis["segments"] = [{
            "id": "segment-1:100",
            "dimension_id": "rc-total",
            "scope": "RC",
            "category": "RC Total",
            "difficulty": 5.0,
            "accuracy": 95.0,
            "score": 5.0,
            "window_ms": 50,
            "replay_id": "replay.mrv",
            "replay_sha256": replay_sha,
            "chart_hash": "chart-hash",
            "chart_name": "chart.mc",
            "selected_for_budgets": ["regular", "endurance"],
        }]
        self.store.put_record("analyses", "analysis-lifecycle", analysis)
        self.store.set_replay_blacklist(replay_sha, "人工排除")

        body = get_segment_lifecycle(
            "analysis-lifecycle",
            "segment-1:100",
            self._direct_request(
                "GET",
                "/api/analyses/analysis-lifecycle/segments/segment-1:100/lifecycle",
            ),
        )

        self.assertEqual(body["replay_sha256"], replay_sha)
        self.assertTrue(body["blacklist"]["blocked"])
        self.assertFalse(body["blacklist"]["affects_existing_analysis"])
        nodes = {node["stage"]: node for node in body["nodes"]}
        self.assertEqual(nodes["segment"]["data"]["score"], 5.0)
        self.assertFalse(nodes["alignment"]["available"])
        self.assertIn("未保存", nodes["alignment"]["missing_reason"])
        self.assertTrue(nodes["dimension_score"]["available"])
        self.assertEqual(nodes["dimension_score"]["data"], {
            "dimension_id": "rc-total",
            "label": "RC",
            "contributions": [
                {
                    "bucket": "regular",
                    "window_ms": 50,
                    "fusion": "weighted",
                    "score": 21.5,
                    "available": True,
                    "missing_reason": None,
                },
                {
                    "bucket": "endurance",
                    "window_ms": 50,
                    "fusion": "weighted",
                    "score": 31.5,
                    "available": True,
                    "missing_reason": None,
                },
            ],
        })

    def test_analysis_flow_pages_sqlite_backed_trace_records(self) -> None:
        analysis_id = "analysis-disk-trace"
        storage_id = "job-disk-trace"
        replay_key = "00000000:replay-key"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", analysis_id)
        analysis["trace"] = {"schema_version": 1, "storage_id": storage_id}
        analysis["segments"] = [{
            "id": "segment-disk-trace:100",
            "dimension_id": "rc-total",
            "replay_sha256": "a" * 64,
            "trace_replay_ref": replay_key,
            "selected_for_budgets": ["regular"],
        }]
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_analysis_segments(storage_id, [{
            "id": "segment-disk-trace:100",
            "scope": "RC",
            "dimension_id": "rc-total",
            "dimension_level": "total",
            "duration_class": "regular",
            "window_ms": 100,
            "accuracy": 98.0,
            "score": 8.0,
            "difficulty": 8.0,
            "replay_name": "source.mrv",
            "chart_name": "source.mc",
            "trace_replay_ref": replay_key,
            "selected_for_budgets": ["regular"],
        }, {
            "id": "segment-second:100",
            "scope": "RC",
            "dimension_id": "rc-total",
            "dimension_level": "total",
            "duration_class": "regular",
            "window_ms": 100,
            "accuracy": 96.0,
            "score": 7.0,
            "difficulty": 7.0,
            "replay_name": "second.mrv",
            "chart_name": "second.mc",
            "trace_replay_ref": "00000001:second",
            "selected_for_budgets": [],
        }])
        self.store.put_analysis_trace_record(storage_id, "replay", replay_key, {
            "trace_key": replay_key,
            "replay_sha256": "a" * 64,
            "file_name": "source.mrv",
            "player_name": "Player",
            "chart_ref": "chart-key",
            "status": "completed",
            "stages": {"alignment": {"available": True}},
        })
        self.store.put_analysis_trace_record(storage_id, "chart", "chart-key", {
            "chart_ref": "chart-key",
            "stages": {"classification": {"available": True}},
            "dimensions": {},
        })
        self.store.put_analysis_trace_record(storage_id, "replay", "00000001:second", {
            "trace_key": "00000001:second",
            "replay_sha256": "b" * 64,
            "file_name": "second.mrv",
            "player_name": "Player",
            "chart_ref": "chart-key",
            "status": "completed",
            "stages": {"alignment": {"available": True}},
        })
        self.store.put_analysis_trace_record(storage_id, "replay", "00000000:rejected", {
            "trace_key": "00000000:rejected",
            "replay_sha256": "c" * 64,
            "file_name": "rejected.mrv",
            "player_name": "Player",
            "status": "rejected",
            "stages": {},
        })

        flow = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=0&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(flow.status_code, 200, flow.text)
        self.assertEqual(flow.json()["total"], 3)
        self.assertEqual(flow.json()["items"][0]["replay_sha256"], replay_key)
        self.assertEqual(flow.json()["items"][0]["selected_count"], 1)
        next_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=1&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(next_page.status_code, 200, next_page.text)
        self.assertEqual(next_page.json()["items"][0]["replay_sha256"], "00000001:second")
        self.assertEqual(next_page.json()["items"][0]["segment_count"], 1)
        last_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=2&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(last_page.status_code, 200, last_page.text)
        self.assertEqual(last_page.json()["items"][0]["status"], "rejected")

        replay_flow = self.client.get(
            f"/api/analyses/{analysis_id}/replays/{replay_key}/flow",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(replay_flow.status_code, 200, replay_flow.text)
        self.assertEqual(replay_flow.json()["replay"]["file_name"], "source.mrv")
        self.assertIn("classification", [node["stage"] for node in replay_flow.json()["nodes"]])

    def test_live_job_flow_lists_newest_replays_and_opens_full_trace(self) -> None:
        job_id = "analysis-live-flow"
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "running",
            "workflow": {"current_stage": "alignment", "stages": []},
        })
        self.store.put_analysis_trace_records(job_id, "replay", [
            ("00000000:older", {
                "trace_key": "00000000:older",
                "replay_sha256": "a" * 64,
                "file_name": "older.mrv",
                "player_name": "Player",
                "chart_ref": "chart-a",
                "status": "completed",
                "stages": {"alignment": {"available": True}},
            }),
            ("00000001:latest", {
                "trace_key": "00000001:latest",
                "replay_sha256": "b" * 64,
                "file_name": "latest.mrv",
                "player_name": "Player",
                "chart_ref": "chart-b",
                "status": "aligned",
                "stages": {"alignment": {"available": True}},
            }),
        ])
        self.store.put_analysis_trace_record(job_id, "chart", "chart-b", {
            "chart_ref": "chart-b",
            "stages": {"classification": {"available": True}},
            "dimensions": {},
        })

        flow = self.client.get(
            f"/api/jobs/{job_id}/flow?limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(flow.status_code, 200, flow.text)
        self.assertEqual(flow.json()["total"], 2)
        self.assertEqual(flow.json()["items"][0]["replay_ref"], "00000001:latest")
        self.assertEqual(flow.json()["status_counts"], {"aligned": 1, "completed": 1})

        replay_flow = self.client.get(
            f"/api/jobs/{job_id}/replays/00000001%3Alatest/flow",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(replay_flow.status_code, 200, replay_flow.text)
        self.assertEqual(replay_flow.json()["replay"]["file_name"], "latest.mrv")
        self.assertEqual(
            [node["stage"] for node in replay_flow.json()["nodes"]],
            ["classification", "alignment"],
        )

    def test_live_replay_fragment_flow_pages_saved_stage_summaries(self) -> None:
        job_id = "analysis-fragment-flow"
        replay_ref = "00000001:replay"
        self.store.put_record("jobs", job_id, {
            "id": job_id,
            "task_type": "analysis",
            "status": "completed",
        })
        self.store.put_analysis_trace_record(job_id, "replay", replay_ref, {
            "status": "completed",
            "fragment_refs": ["fragment-a", "fragment-b", "fragment-c"],
        })
        for fragment_ref, dimension_id in (("fragment-a", "rc-stream"), ("fragment-b", "ln-density"), ("fragment-c", "rc-jacks")):
            self.store.put_analysis_trace_record(job_id, "fragment", fragment_ref, {
                "dimension_id": dimension_id,
                "template_id": f"{dimension_id}:regular",
                "status": "scored",
                "input": {"note_count": 12, "duration_seconds": 8.5},
                "stages": {
                    "difficulty": {"value": 12.5},
                    "accuracy": {"100": 96.0},
                    "selection": {"selected_for_budgets": ["regular"]},
                    "fusion": {"contributions": [{"bucket": "regular"}]},
                    "alignment": {"alignment_key": "hidden-from-fragment-summary"},
                },
            })

        first_page = self.client.get(
            f"/api/jobs/{job_id}/replays/{replay_ref.replace(':', '%3A')}/fragments?offset=0&limit=2",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertEqual(first_page.json()["job_status"], "completed")
        self.assertEqual(first_page.json()["total"], 3)
        self.assertEqual(first_page.json()["offset"], 0)
        self.assertEqual(first_page.json()["limit"], 2)
        self.assertEqual(
            [item["fragment_ref"] for item in first_page.json()["items"]],
            ["fragment-a", "fragment-b"],
        )
        self.assertEqual(first_page.json()["items"][0]["dimension_id"], "rc-stream")
        self.assertEqual(first_page.json()["items"][0]["template_id"], "rc-stream:regular")
        self.assertEqual(first_page.json()["items"][0]["input"]["note_count"], 12)
        self.assertEqual(
            set(first_page.json()["items"][0]["stages"]),
            {"difficulty", "accuracy", "selection", "fusion"},
        )

        second_page = self.client.get(
            f"/api/jobs/{job_id}/replays/{replay_ref.replace(':', '%3A')}/fragments?offset=2&limit=2",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(second_page.status_code, 200, second_page.text)
        self.assertEqual([item["fragment_ref"] for item in second_page.json()["items"]], ["fragment-c"])

        self.store.put_analysis_trace_record(job_id, "replay", "replay-without-fragments", {
            "status": "completed",
        })
        empty_page = self.client.get(
            f"/api/jobs/{job_id}/replays/replay-without-fragments/fragments",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(empty_page.status_code, 200, empty_page.text)
        self.assertEqual(empty_page.json()["items"], [])
        self.assertEqual(empty_page.json()["total"], 0)

        missing_replay = self.client.get(
            f"/api/jobs/{job_id}/replays/missing/fragments",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(missing_replay.status_code, 404)
        self.store.put_record("jobs", "scan-not-analysis", {
            "task_type": "scan",
            "status": "completed",
        })
        wrong_job = self.client.get(
            "/api/jobs/scan-not-analysis/replays/replay/fragments",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(wrong_job.status_code, 404)

    def test_analysis_flow_legacy_segments_are_paged_in_sql(self) -> None:
        analysis_id = "analysis-legacy-flow"
        analysis = self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis["segments"] = [{
            "id": "legacy-segment-a:100",
            "scope": "RC",
            "dimension_id": "rc-total",
            "dimension_level": "total",
            "duration_class": "regular",
            "window_ms": 100,
            "accuracy": 98.0,
            "score": 8.0,
            "difficulty": 8.0,
            "replay_name": "legacy-a.mrv",
            "chart_name": "legacy-a.mc",
            "replay_sha256": "legacy-a",
            "selected_for_budgets": ["regular"],
        }, {
            "id": "legacy-segment-a-extra:100",
            "scope": "RC",
            "dimension_id": "rc-total",
            "dimension_level": "total",
            "duration_class": "regular",
            "window_ms": 100,
            "accuracy": 94.0,
            "score": 5.0,
            "difficulty": 5.0,
            "replay_name": "alternate.mrv",
            "chart_name": "alternate.mc",
            "replay_sha256": "legacy-a",
            "selected_for_budgets": [],
        }, {
            "id": "legacy-segment-b:100",
            "scope": "RC",
            "dimension_id": "rc-total",
            "dimension_level": "total",
            "duration_class": "regular",
            "window_ms": 100,
            "accuracy": 96.0,
            "score": 7.0,
            "difficulty": 7.0,
            "replay_name": "legacy-b.mrv",
            "chart_name": "legacy-b.mc",
            "replay_sha256": "legacy-b",
            "selected_for_budgets": [],
        }]
        self.store.put_record("analyses", analysis_id, analysis)

        first_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=0&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertEqual(first_page.json()["total"], 2)
        self.assertEqual(first_page.json()["items"][0]["replay_sha256"], "legacy-a")
        self.assertEqual(first_page.json()["items"][0]["segment_count"], 2)

        filtered_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=0&limit=1&q=alternate.mrv",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(filtered_page.status_code, 200, filtered_page.text)
        self.assertEqual(filtered_page.json()["total"], 1)
        self.assertEqual(filtered_page.json()["items"][0]["replay_sha256"], "legacy-a")
        self.assertEqual(filtered_page.json()["items"][0]["segment_count"], 2)

        second_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=1&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(second_page.status_code, 200, second_page.text)
        self.assertEqual(second_page.json()["items"][0]["replay_sha256"], "legacy-b")
        indexed_count = self.store._connection.execute(
            "SELECT COUNT(*) FROM analysis_segments WHERE storage_id=?",
            (analysis_id,),
        ).fetchone()[0]
        self.assertEqual(indexed_count, 0)

    def test_analysis_flow_indexed_segments_returns_has_more_without_exact_total(self) -> None:
        analysis_id = "analysis-indexed-flow"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        self.store.put_analysis_segments(analysis_id, [
            {
                "id": f"indexed-{replay}-{part}",
                "scope": "RC",
                "dimension_id": "rc-total",
                "duration_class": "regular",
                "window_ms": 100,
                "accuracy": 96.0,
                "score": 8.0,
                "difficulty": 8.0,
                "replay_name": f"{replay}.mrv",
                "chart_name": "chart.mc",
                "trace_replay_ref": replay,
                "selected_for_budgets": ["regular"] if part == 0 else [],
            }
            for replay in ("indexed-a", "indexed-b", "indexed-c")
            for part in range(2)
        ])

        first_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=0&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertIsNone(first_page.json()["total"])
        self.assertTrue(first_page.json()["has_more"])
        self.assertEqual(first_page.json()["items"][0]["replay_sha256"], "indexed-a")

        last_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=2&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(last_page.status_code, 200, last_page.text)
        self.assertEqual(last_page.json()["total"], 3)
        self.assertFalse(last_page.json()["has_more"])
        self.assertEqual(last_page.json()["items"][0]["replay_sha256"], "indexed-c")

    def test_analysis_flow_trace_records_returns_has_more(self) -> None:
        analysis_id = "analysis-trace-flow"
        storage_id = "trace-analysis-flow"
        analysis = self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis["trace"] = {"storage_id": storage_id}
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_analysis_trace_records(storage_id, "replay", [
            (f"replay-{index}", {
                "status": "completed",
                "file_name": f"replay-{index}.mrv",
            })
            for index in range(2)
        ])

        first_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=0&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        last_page = self.client.get(
            f"/api/analyses/{analysis_id}/flow?offset=1&limit=1",
            headers={"Origin": "http://127.0.0.1:5174"},
        )

        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertEqual(first_page.json()["total"], 2)
        self.assertTrue(first_page.json()["has_more"])
        self.assertEqual(last_page.status_code, 200, last_page.text)
        self.assertFalse(last_page.json()["has_more"])

    def test_analysis_segment_listing_reads_persisted_pages(self) -> None:
        analysis_id = "analysis-segment-pages"
        storage_id = "job-segment-pages"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", analysis_id)
        analysis["trace"] = {"schema_version": 1, "storage_id": storage_id}
        analysis["segments"] = []
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_analysis_segments(storage_id, [
            {
                "id": f"segment-{index}", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                "accuracy": 96.0, "score": float(index), "difficulty": float(index),
                "category": f"category-{4 - index}", "duration_seconds": 10.0 + index,
                "replay_name": f"replay-{index}.mrv", "chart_name": "stream.mc",
                "trace_replay_ref": f"replay-key-{index}", "selected_for_budgets": ["regular"],
                "replay_id": f"C:/replay-{index}.mrv", "chart_hash": f"chart-{index}",
            }
            for index in range(5)
        ])

        response = self.client.get(
            f"/api/analyses/{analysis_id}/segments?offset=1&limit=2&scope=RC&dimension_id=rc-stream&window_ms=100",
            headers={"Origin": "http://127.0.0.1:5174"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()["total"])
        self.assertTrue(response.json()["has_more"])
        self.assertEqual([item["id"] for item in response.json()["items"]], ["segment-3", "segment-2"])

        sorted_response = self.client.get(
            f"/api/analyses/{analysis_id}/segments?limit=2&sort_by=category&sort_direction=asc",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(sorted_response.status_code, 200, sorted_response.text)
        self.assertEqual(
            [item["id"] for item in sorted_response.json()["items"]],
            ["segment-4", "segment-3"],
        )
        self.assertEqual(sorted_response.json()["sort_direction"], "asc")

        invalid_sort = self.client.get(
            f"/api/analyses/{analysis_id}/segments?sort_direction=sideways",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(invalid_sort.status_code, 422)
        invalid_sort_key = self.client.get(
            f"/api/analyses/{analysis_id}/segments?sort_by=payload",
            headers={"Origin": "http://127.0.0.1:5174"},
        )
        self.assertEqual(invalid_sort_key.status_code, 422)

    def test_analysis_segment_listing_uses_task_index_without_migrating_inline_history(self) -> None:
        analysis_id = "analysis-task-segment-index"
        storage_id = "job-task-segment-index"
        analysis = self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis["segments"] = [
            {
                "id": f"legacy-inline-{index}", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                "accuracy": 99.0, "score": 1000.0 - index, "difficulty": 10.0,
                "category": f"legacy-{index}", "duration_seconds": 10.0,
            }
            for index in range(25)
        ]
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_record("jobs", storage_id, {
            "id": storage_id,
            "task_type": "analysis",
            "analysis_id": analysis_id,
        })
        self.store.put_analysis_segments(storage_id, [
            {
                "id": f"indexed-{index}", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                "accuracy": 96.0, "score": 20.0 - index, "difficulty": 8.0,
                "category": f"indexed-{index}", "duration_seconds": 12.0,
            }
            for index in range(2)
        ])

        with (
            patch.object(
                self.store,
                "get_analysis_segment_storage_ids",
                wraps=self.store.get_analysis_segment_storage_ids,
            ) as get_storage_ids,
            patch.object(
                self.store,
                "has_analysis_segments",
                wraps=self.store.has_analysis_segments,
            ) as has_indexed_segments,
            patch.object(
                self.store,
                "migrate_analysis_segments_payload",
                wraps=self.store.migrate_analysis_segments_payload,
            ) as migrate_inline_segments,
        ):
            response = self.client.get(
                f"/api/analyses/{analysis_id}/segments?offset=0&limit=2",
                headers={"Origin": "http://127.0.0.1:5174"},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["id"] for item in response.json()["items"]], ["indexed-0", "indexed-1"])
        get_storage_ids.assert_called_once_with(analysis_id)
        has_indexed_segments.assert_any_call(storage_id)
        migrate_inline_segments.assert_not_called()
        self.assertIsNone(self.store._connection.execute(
            "SELECT 1 FROM analysis_segment_imports WHERE storage_id=?", (analysis_id,),
        ).fetchone())

    def test_analysis_segment_listing_falls_back_to_trace_storage_when_task_index_is_empty(self) -> None:
        analysis_id = "analysis-trace-segment-index"
        task_id = "job-trace-segment-index"
        storage_id = "trace-segment-index"
        analysis = self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis["trace"] = {"schema_version": 1, "storage_id": storage_id}
        analysis["segments"] = []
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_record("jobs", task_id, {
            "id": task_id,
            "task_type": "analysis",
            "analysis_id": analysis_id,
        })
        self.store.put_analysis_segments(storage_id, [{
            "id": "trace-indexed-segment", "scope": "RC", "dimension_id": "rc-stream",
            "dimension_level": "major", "duration_class": "regular", "window_ms": 100,
            "accuracy": 96.0, "score": 9.0, "difficulty": 10.0,
            "category": "Stream", "duration_seconds": 12.0,
        }])

        response = self.client.get(
            f"/api/analyses/{analysis_id}/segments?level=major&duration_class=regular&window_ms=100&min_accuracy=90",
            headers={"Origin": "http://127.0.0.1:5174"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["id"] for item in response.json()["items"]], ["trace-indexed-segment"])

    def test_analysis_segment_listing_pages_legacy_inline_segments_without_migrating(self) -> None:
        analysis_id = "analysis-legacy-segment-pages"
        analysis = self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis["segments"] = [
            {
                "id": f"legacy-segment-{index}", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                "accuracy": 95.0, "score": float(index), "difficulty": float(index),
                "category": f"category-{index}", "duration_seconds": 10.0 + index,
            }
            for index in range(5)
        ]
        self.store.put_record("analyses", analysis_id, analysis)

        with (
            patch.object(
                self.store,
                "list_legacy_analysis_segments",
                wraps=self.store.list_legacy_analysis_segments,
            ) as list_legacy_segments,
            patch.object(
                self.store,
                "migrate_analysis_segments_payload",
                wraps=self.store.migrate_analysis_segments_payload,
            ) as migrate_inline_segments,
        ):
            pages = [
                self.client.get(
                    f"/api/analyses/{analysis_id}/segments?offset={offset}&limit=2",
                    headers={"Origin": "http://127.0.0.1:5174"},
                )
                for offset in (0, 2, 4)
            ]

        self.assertTrue(all(response.status_code == 200 for response in pages))
        self.assertEqual(
            [[item["id"] for item in response.json()["items"]] for response in pages],
            [
                ["legacy-segment-4", "legacy-segment-3"],
                ["legacy-segment-2", "legacy-segment-1"],
                ["legacy-segment-0"],
            ],
        )
        self.assertEqual([response.json()["has_more"] for response in pages], [True, True, False])
        self.assertEqual(list_legacy_segments.call_count, 3)
        migrate_inline_segments.assert_not_called()
        self.assertEqual(self.store._connection.execute(
            "SELECT COUNT(*) FROM analysis_segments WHERE storage_id=?", (analysis_id,),
        ).fetchone()[0], 0)
        self.assertIsNone(self.store._connection.execute(
            "SELECT 1 FROM analysis_segment_imports WHERE storage_id=?", (analysis_id,),
        ).fetchone())

    def test_segment_chart_data_returns_bounded_read_only_aggregates(self) -> None:
        analysis_id = "analysis-chart-data"
        storage_id = "job-chart-data"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", analysis_id)
        analysis["trace"] = {"schema_version": 1, "storage_id": storage_id}
        analysis["segments"] = []
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_analysis_segment_batch(storage_id, [
            {
                "id": "chart-burst:100", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "burst", "duration_seconds": 8.0,
                "window_ms": 100, "accuracy": 94.0, "score": 5.0, "difficulty": 6.0,
                "chart_hash": "chart-a", "chart_name": "a.mc", "trace_replay_ref": "replay-a",
                "selected_for_budgets": ["burst"],
            },
            {
                "id": "chart-regular:100", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 14.0,
                "window_ms": 100, "accuracy": 96.0, "score": 6.0, "difficulty": 8.0,
                "chart_hash": "chart-b", "chart_name": "b.mc", "trace_replay_ref": "replay-b",
                "selected_for_budgets": [],
            },
            {
                "id": "chart-endurance:100", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "endurance", "duration_seconds": 36.0,
                "window_ms": 100, "accuracy": 99.0, "score": 9.0, "difficulty": 10.0,
                "chart_hash": "chart-b", "chart_name": "b.mc", "trace_replay_ref": "replay-b",
                "selected_for_budgets": ["regular"],
            },
            {
                "id": "chart-low-accuracy:100", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 10.0,
                "window_ms": 100, "accuracy": 85.0, "score": 2.0, "difficulty": 3.0,
                "chart_hash": "chart-low", "chart_name": "low.mc", "trace_replay_ref": "replay-low",
                "selected_for_budgets": [],
            },
            {
                "id": "chart-other-scope:100", "scope": "LN", "dimension_id": "ln-density",
                "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 12.0,
                "window_ms": 100, "accuracy": 97.0, "score": 7.0, "difficulty": 7.0,
                "chart_hash": "chart-c", "chart_name": "c.mc", "trace_replay_ref": "replay-c",
                "selected_for_budgets": ["regular"],
            },
        ], [
            {
                "segment_id": "chart-burst:100", "dimension_id": "rc-stream",
                "window_ms": 100, "bucket": "burst", "difficulty_rank": 1, "selected": True,
            },
            {
                "segment_id": "chart-regular:100", "dimension_id": "rc-stream",
                "window_ms": 100, "bucket": "regular", "difficulty_rank": 2, "selected": False,
            },
            {
                "segment_id": "chart-endurance:100", "dimension_id": "rc-stream",
                "window_ms": 100, "bucket": "regular", "difficulty_rank": 1, "selected": True,
            },
        ])
        statements: list[str] = []
        self.store._connection.set_trace_callback(statements.append)

        response = self.client.get(
            f"/api/analyses/{analysis_id}/segment-chart-data?scope=RC&level=sub&dimension_id=rc-stream&window_ms=100&min_accuracy=90",
            headers={"Origin": "http://127.0.0.1:5174"},
        )

        self.store._connection.set_trace_callback(None)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(set(data), {
            "analysis_id", "total_count", "candidate_count", "replay_count", "chart_count",
            "selected_count", "stats_by_duration", "heatmap", "scatter_bins",
        })
        self.assertEqual(data["analysis_id"], analysis_id)
        self.assertEqual(data["total_count"], 4)
        self.assertEqual(data["candidate_count"], 3)
        self.assertEqual(data["replay_count"], 2)
        self.assertEqual(data["chart_count"], 2)
        self.assertEqual(data["selected_count"], 2)
        self.assertEqual(data["stats_by_duration"], [
            {"duration_class": "burst", "candidate_count": 1, "sample_count": 1, "selected_count": 1, "replay_count": 1, "chart_count": 1},
            {"duration_class": "regular", "candidate_count": 3, "sample_count": 2, "selected_count": 1, "replay_count": 1, "chart_count": 1},
            {"duration_class": "endurance", "candidate_count": 1, "sample_count": 1, "selected_count": 0, "replay_count": 1, "chart_count": 1},
        ])
        regular_heatmap = next(item for item in data["heatmap"] if item["duration_class"] == "regular")
        self.assertEqual(regular_heatmap["dimension_id"], "rc-stream")
        self.assertEqual(regular_heatmap["sample_count"], 2)
        self.assertEqual(regular_heatmap["duration_seconds"], 50.0)
        self.assertAlmostEqual(regular_heatmap["weighted_accuracy"], 98.16)
        self.assertTrue(all(set(item) == {
            "dimension_id", "duration_class", "weighted_accuracy", "duration_seconds", "sample_count",
        } for item in data["heatmap"]))
        self.assertTrue(all(set(item) == {
            "scope", "duration_class", "difficulty_center", "accuracy_center", "sample_count", "duration_seconds",
        } for item in data["scatter_bins"]))
        self.assertEqual(
            {item["duration_class"] for item in data["scatter_bins"]},
            {"burst", "regular", "endurance"},
        )
        write_statements = ("INSERT ", "UPDATE ", "DELETE ", "REPLACE ", "CREATE ", "ALTER ")
        self.assertFalse(any(
            statement.strip().upper().startswith(write_statements)
            for statement in statements
        ))

    def test_segment_chart_data_reads_legacy_segments_without_migrating_them(self) -> None:
        analysis_id = "analysis-legacy-chart-data"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", analysis_id)
        analysis["segments"] = [{
            "id": "legacy-chart-segment", "scope": "RC", "dimension_id": "rc-stream",
            "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 12.0,
            "window_ms": 100, "accuracy": 95.0, "difficulty": 7.0,
            "chart_hash": "legacy-chart", "replay_sha256": "legacy-replay",
            "selected_for_budgets": ["regular"],
        }]
        self.store.put_record("analyses", analysis_id, analysis)

        response = self.client.get(
            f"/api/analyses/{analysis_id}/segment-chart-data?scope=RC&level=sub&dimension_id=rc-stream&window_ms=100",
            headers={"Origin": "http://127.0.0.1:5174"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["candidate_count"], 1)
        self.assertEqual(response.json()["stats_by_duration"][1]["selected_count"], 1)
        self.assertEqual(self.store._connection.execute(
            "SELECT COUNT(*) FROM analysis_segments WHERE storage_id=?", (analysis_id,),
        ).fetchone()[0], 0)
        self.assertIsNone(self.store._connection.execute(
            "SELECT 1 FROM analysis_segment_imports WHERE storage_id=?", (analysis_id,),
        ).fetchone())

    def test_segment_lifecycle_loads_segment_from_separate_storage(self) -> None:
        analysis_id = "analysis-separate-segment"
        storage_id = "job-separate-segment"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", analysis_id)
        analysis["trace"] = {"schema_version": 1, "storage_id": storage_id}
        analysis["segments"] = []
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_analysis_segments(storage_id, [{
            "id": "segment-separate:100", "scope": "RC", "dimension_id": "rc-total",
            "dimension_level": "total", "category": "RC Total", "difficulty": 5.0,
            "accuracy": 95.0, "score": 5.0, "window_ms": 50,
            "replay_id": "replay.mrv", "replay_name": "replay.mrv", "chart_hash": "chart-hash",
            "replay_sha256": "a" * 64,
            "selected_for_budgets": ["regular"], "trace_ref": "fragment-separate",
            "replay_trace_ref": "replay-separate",
        }])
        self.store.put_analysis_trace_record(storage_id, "fragment", "fragment-separate", {
            "fragment_id": "fragment-separate", "replay_ref": "replay-separate", "chart_ref": "chart-separate",
            "dimension_id": "rc-total", "stages": {},
        })
        self.store.put_analysis_trace_record(storage_id, "replay", "replay-separate", {
            "trace_key": "replay-separate", "replay_sha256": "a" * 64, "chart_ref": "chart-separate",
            "stages": {},
        })
        self.store.put_analysis_trace_record(storage_id, "chart", "chart-separate", {
            "chart_ref": "chart-separate", "stages": {}, "dimensions": {},
        })

        body = get_segment_lifecycle(
            analysis_id,
            "segment-separate:100",
            self._direct_request(
                "GET",
                f"/api/analyses/{analysis_id}/segments/segment-separate:100/lifecycle",
            ),
        )

        segment_node = next(node for node in body["nodes"] if node["stage"] == "segment")
        self.assertEqual(segment_node["data"]["score"], 5.0)
        self.assertEqual(body["replay_sha256"], "a" * 64)

    def test_segment_lifecycle_recovers_chart_hash_from_parse_trace(self) -> None:
        analysis_id = "analysis-chart-source-trace"
        storage_id = "job-chart-source-trace"
        chart_hash = "c" * 32
        replay_ref = "00000000:chart-source-replay"
        chart_ref = "chart-source-fingerprint"
        self._put_analysis(analysis_id, "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", analysis_id)
        analysis["trace"] = {"schema_version": 1, "storage_id": storage_id}
        analysis["segments"] = []
        self.store.put_record("analyses", analysis_id, analysis)
        self.store.put_analysis_segments(storage_id, [{
            "id": "segment-chart-source-trace:100", "scope": "RC",
            "dimension_id": "rc-stream", "dimension_level": "major",
            "category": "Stream", "duration_class": "regular", "window_ms": 100,
            "accuracy": 96.0, "difficulty": 8.0, "score": 8.1,
            "replay_sha256": "a" * 64, "replay_trace_ref": replay_ref,
            "chart_hash": None, "chart_name": "chart.mc", "trace_ref": "fragment-chart-source",
            "selected_for_budgets": ["regular"],
        }])
        self.store.put_analysis_trace_record(storage_id, "replay", replay_ref, {
            "chart_ref": chart_ref, "chart_hash": chart_hash, "stages": {},
        })
        self.store.put_analysis_trace_record(storage_id, "chart", chart_ref, {
            "chart_hash": chart_hash,
            "stages": {"chart_parse": {"available": True, "chart_hash": chart_hash}},
            "dimensions": {},
        })
        self.store.put_analysis_trace_record(storage_id, "fragment", "fragment-chart-source", {
            "replay_ref": replay_ref, "chart_ref": chart_ref, "stages": {},
        })

        body = get_segment_lifecycle(
            analysis_id,
            "segment-chart-source-trace:100",
            self._direct_request(
                "GET",
                f"/api/analyses/{analysis_id}/segments/segment-chart-source-trace:100/lifecycle",
            ),
        )

        chart_source = next(node for node in body["nodes"] if node["stage"] == "chart_source")
        self.assertTrue(chart_source["available"])
        self.assertEqual(chart_source["data"]["chart_hash"], chart_hash)
        self.assertEqual(chart_source["data"]["chart_name"], "chart.mc")

    def test_segment_lifecycle_requires_saved_fusion_configuration(self) -> None:
        self._put_analysis("analysis-missing-fusion", "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", "analysis-missing-fusion")
        analysis["configuration_snapshot"].pop("selected_fusion")
        analysis["segments"] = [{
            "id": "segment-missing-fusion",
            "dimension_id": "rc-total",
            "selected_for_budgets": ["regular"],
            "window_ms": 100,
            "fusion": "weighted",
        }]
        self.store.put_record("analyses", "analysis-missing-fusion", analysis)

        body = get_segment_lifecycle(
            "analysis-missing-fusion",
            "segment-missing-fusion",
            self._direct_request(
                "GET",
                "/api/analyses/analysis-missing-fusion/segments/segment-missing-fusion/lifecycle",
            ),
        )

        node = next(item for item in body["nodes"] if item["stage"] == "dimension_score")
        self.assertFalse(node["available"])
        self.assertIsNone(node["data"])
        self.assertIn("未保存融合方式", node["missing_reason"])

    def test_segment_lifecycle_uses_selected_recomputed_fusion(self) -> None:
        self._put_analysis("analysis-recomputed", "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", "analysis-recomputed")
        analysis["configuration_snapshot"]["selected_fusion"] = "recompute-joined"
        analysis["segments"] = [{
            "id": "segment-recomputed",
            "dimension_id": "rc-total",
            "selected_for_budgets": ["regular"],
            "window_ms": 100,
            "fusion": "weighted",
        }]
        self.store.put_record("analyses", "analysis-recomputed", analysis)

        body = get_segment_lifecycle(
            "analysis-recomputed",
            "segment-recomputed",
            self._direct_request(
                "GET",
                "/api/analyses/analysis-recomputed/segments/segment-recomputed/lifecycle",
            ),
        )

        node = next(item for item in body["nodes"] if item["stage"] == "dimension_score")
        self.assertTrue(node["available"])
        self.assertEqual(node["data"]["contributions"], [{
            "bucket": "regular",
            "window_ms": 100,
            "fusion": "recomputed",
            "score": 223.4,
            "available": True,
            "missing_reason": None,
        }])

    def test_segment_lifecycle_marks_unselected_segment_as_not_contributing(self) -> None:
        self._put_analysis("analysis-unselected", "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", "analysis-unselected")
        analysis["segments"] = [{
            "id": "segment-unselected",
            "dimension_id": "rc-total",
            "selected_for_budgets": [],
            "score": 5.0,
        }]
        self.store.put_record("analyses", "analysis-unselected", analysis)

        body = get_segment_lifecycle(
            "analysis-unselected",
            "segment-unselected",
            self._direct_request(
                "GET",
                "/api/analyses/analysis-unselected/segments/segment-unselected/lifecycle",
            ),
        )
        node = next(item for item in body["nodes"] if item["stage"] == "dimension_score")
        self.assertFalse(node["available"])
        self.assertIsNone(node["data"])
        self.assertIn("未进入任何时长预算", node["missing_reason"])

    def test_segment_lifecycle_marks_missing_aggregate_score_unavailable(self) -> None:
        self._put_analysis("analysis-no-score", "2026-03-01T00:00:00+00:00", "Player")
        analysis = self.store.get_record("analyses", "analysis-no-score")
        analysis["dimensions"][0]["score"] = None
        analysis["segments"] = [{
            "id": "segment-selected-no-score",
            "dimension_id": "rc-total",
            "selected_for_budgets": ["regular"],
            "window_ms": 100,
        }]
        analysis["dimensions"][0]["values"] = {"regular": {"100": {"weighted": None}}}
        self.store.put_record("analyses", "analysis-no-score", analysis)

        body = get_segment_lifecycle(
            "analysis-no-score",
            "segment-selected-no-score",
            self._direct_request(
                "GET",
                "/api/analyses/analysis-no-score/segments/segment-selected-no-score/lifecycle",
            ),
        )
        node = next(item for item in body["nodes"] if item["stage"] == "dimension_score")
        self.assertFalse(node["available"])
        self.assertIsNone(node["data"])
        self.assertIn("无法证明", node["missing_reason"])

    def test_replay_blacklist_api_sets_lists_removes_and_validates(self) -> None:
        replay_sha = "B" * 64
        response = put_replay_blacklist(ReplayBlacklistRequest(**{
            "replay_sha256": replay_sha,
            "reason": "Debug replay",
        }), self._direct_request("PUT", "/api/replay-blacklist"))
        self.assertEqual(response["item"]["replay_sha256"], replay_sha.lower())
        self.assertEqual(
            list_replay_blacklist(self._direct_request("GET", "/api/replay-blacklist"))["total"],
            1,
        )
        deleted = delete_replay_blacklist(
            replay_sha,
            self._direct_request("DELETE", f"/api/replay-blacklist/{replay_sha}"),
        )
        self.assertTrue(deleted["deleted"])
        self.assertEqual(
            list_replay_blacklist(self._direct_request("GET", "/api/replay-blacklist"))["total"],
            0,
        )

    def test_analysis_inherits_omitted_parser_parameters_from_scan_snapshot(self) -> None:
        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_key": "player-1",
            "module_parameters": {},
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.executor.submissions), 1)
        _, args, _ = self.executor.submissions[0]
        configuration = args[3]
        self.assertEqual(
            configuration["module_parameters"],
            self.scan["module_config"]["module_parameters"],
        )
        self.assertEqual(
            configuration["module_selection"],
            self.scan["module_config"]["module_selection"],
        )
        self.assertNotIn("player_selection", configuration)

    def test_analysis_accepts_legacy_scan_without_parser_snapshot_metadata(self) -> None:
        self.scan["module_config"] = {
            "modules": {
                "replay_parser": {"fingerprint": "old-replay-parser"},
                "chart_parser": {"fingerprint": "old-chart-parser"},
            },
        }
        self.store.put_record("scans", "scan-1", self.scan)

        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_key": "player-1",
            "module_selection": {
                "replay_parser": "auto-replay-parser",
                "chart_parser": "auto-chart-parser",
            },
        })

        self.assertEqual(response.status_code, 200)
        _, args, _ = self.executor.submissions[0]
        self.assertEqual(args[3]["module_selection"], {
            "replay_parser": "auto-replay-parser",
            "chart_parser": "auto-chart-parser",
        })

    def test_analysis_rejects_parser_id_change_from_scan_snapshot(self) -> None:
        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_key": "player-1",
            "module_selection": {
                "replay_parser": "auto-replay-parser",
                "chart_parser": "auto-chart-parser",
            },
        })

        self.assertEqual(response.status_code, 409)
        self.assertIn("解析模块在扫描后发生变化", response.json()["detail"])
        self.assertEqual(self.executor.submissions, [])

    def test_analysis_can_manually_merge_selected_players_across_sources(self) -> None:
        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_keys": ["player-1", "player-2", "osu:name:player"],
        })

        self.assertEqual(response.status_code, 200)
        _, args, _ = self.executor.submissions[0]
        player = args[2]
        configuration = args[3]
        self.assertEqual(player["identity_selection"], "manual")
        self.assertEqual(player["original_player_keys"], ["player-1", "player-2", "osu:name:player"])
        self.assertIsNone(player["source"])
        self.assertEqual(player["sources"], ["malody", "osu"])
        self.assertEqual(player["replay_count"], 3)
        self.assertEqual(configuration["player_selection"], {
            "mode": "manual",
            "original_player_keys": ["player-1", "player-2", "osu:name:player"],
        })
        scan_items = _analysis_scan_with_items(self.store, args[1], player)["items"]
        self.assertEqual(
            {item["player_key"] for item in scan_items},
            {"player-1", "player-2", "osu:name:player"},
        )

    def test_analysis_streams_selected_inventory_items_without_loading_scan_payload(self) -> None:
        self.store.put_scan_items("scan-1", [
            {
                "player_key": "player-1", "source": "malody", "eligible": True,
                "chart_hash": "chart-1", "replay_hash": "a" * 64,
            },
            {
                "player_key": "player-2", "source": "malody", "eligible": True,
                "chart_hash": "chart-2", "replay_hash": "b" * 64,
            },
            {
                "player_key": "osu:name:player", "source": "osu", "eligible": True,
                "chart_hash": "chart-3", "replay_hash": "c" * 64,
            },
        ])
        scan = self.store.get_record("scans", "scan-1")
        scan["inventory_storage_id"] = "scan-1"
        scan["items"] = [{"unneeded": "large legacy inline item"}]
        self.store.put_record("scans", "scan-1", scan)
        original_get_record = self.store.get_record
        scan_record_reads: list[str] = []

        def track_get_record(table: str, record_id: str) -> object:
            if table == "scans":
                scan_record_reads.append(record_id)
            return original_get_record(table, record_id)

        self.store.get_record = track_get_record

        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_keys": ["player-1", "player-2"],
        })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(scan_record_reads, [])
        _, args, _ = self.executor.submissions[0]
        submitted_scan = args[1]
        self.assertNotIn("items", submitted_scan)
        streamed_items = list(_analysis_scan_with_items(self.store, submitted_scan, args[2])["items"])
        self.assertEqual(
            {item["replay_hash"] for item in streamed_items},
            {"a" * 64, "b" * 64},
        )

    def test_analysis_manual_merge_requires_existing_nonempty_unique_keys(self) -> None:
        for player_keys, expected_status in (
            (["player-1", "missing-player"], 404),
            ([], 422),
            (["player-1", "player-1"], 422),
        ):
            with self.subTest(player_keys=player_keys):
                response = self.client.post("/api/analyses", json={
                    "scan_id": "scan-1",
                    "player_keys": player_keys,
                })
                self.assertEqual(response.status_code, expected_status)
        self.assertEqual(self.executor.submissions, [])

    def test_analysis_rejects_parser_parameter_changes_before_creating_task(self) -> None:
        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_key": "player-1",
            "module_parameters": {
                "custom-replay-parser": {"mode": "lenient"},
            },
        })

        self.assertEqual(response.status_code, 409)
        self.assertIn("重新扫描", response.json()["detail"])
        self.assertEqual(self.executor.submissions, [])
        self.assertEqual(
            self.store._connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
            0,
        )

    def test_analysis_rejects_incomplete_parser_parameters(self) -> None:
        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_key": "player-1",
            "module_parameters": {
                "custom-replay-parser": {"mode": "strict"},
            },
        })

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.executor.submissions, [])
        self.assertEqual(
            self.store._connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
            0,
        )

    def test_analysis_accepts_parser_parameters_matching_scan_snapshot(self) -> None:
        response = self.client.post("/api/analyses", json={
            "scan_id": "scan-1",
            "player_key": "player-1",
            "module_parameters": {
                "custom-replay-parser": {"mode": "strict", "offset": 5},
                "custom-chart-parser": {"format": "extended"},
            },
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.executor.submissions), 1)
        _, args, _ = self.executor.submissions[0]
        self.assertEqual(
            args[3]["module_parameters"],
            self.scan["module_config"]["module_parameters"],
        )


if __name__ == "__main__":
    unittest.main()
