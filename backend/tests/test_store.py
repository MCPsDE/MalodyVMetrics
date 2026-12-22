from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.store import CACHE_MISS, Store


class StoreCacheTests(unittest.TestCase):
    @staticmethod
    def _track_read_connections(store: Store, statements: list[str]) -> None:
        original_factory = store._new_read_connection

        def tracked_factory():
            connection = original_factory()
            connection.set_trace_callback(statements.append)
            return connection

        store._new_read_connection = tracked_factory

    def test_scan_inventory_indexes_and_pages_files_and_player_items(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.clear_scan_inventory("scan-1")
                store.put_scan_charts("scan-1", [
                    {"chart_hash": "ABC", "path": r"C:\charts\b.mc", "source": "malody", "file_fingerprint": "b" * 64},
                    {"chart_hash": "abc", "path": r"C:\charts\a.mc", "source": "malody", "file_fingerprint": "a" * 64},
                ])
                charts = store.find_scan_charts("scan-1", "AbC")
                self.assertEqual([chart["path"] for chart in charts], [r"C:\charts\a.mc", r"C:\charts\b.mc"])
                self.assertEqual(
                    store.get_scan_chart("scan-1", "ABC", r"c:\CHARTS\A.MC")["file_fingerprint"],
                    "a" * 64,
                )
                self.assertIsNone(store.get_scan_chart("scan-1", "ABC", r"C:\charts\missing.mc"))
                store.put_scan_files("scan-1", [
                    {"replay_path": r"C:\replays\one.mrv", "replay_name": "one.mrv", "player_name": "Player", "eligible": True},
                    {"replay_path": r"C:\replays\two.mr", "replay_name": "two.mr", "player_name": "Player", "format": "mr", "reason": "needs review"},
                ])
                files, total = store.list_scan_files("scan-1", limit=1)
                self.assertEqual(total, 2)
                self.assertEqual(files[0]["replay_name"], "one.mrv")
                legacy, legacy_total = store.list_scan_files("scan-1", legacy_only=True)
                self.assertEqual(legacy_total, 1)
                self.assertEqual(legacy[0]["replay_name"], "two.mr")
                store.put_scan_items("scan-1", [
                    {"player_key": "player-a", "chart_hash": "chart-a", "eligible": True},
                    {"player_key": "player-a", "chart_hash": "chart-a", "eligible": False},
                    {"player_key": "player-b", "chart_hash": "chart-b", "eligible": True},
                ])
                self.assertEqual(store.count_scan_items("scan-1", ["player-a"]), (1, 1))
                self.assertEqual(len(list(store.iter_scan_items("scan-1", ["player-b"]))), 1)
                store.delete_record("scans", "scan-1")
                self.assertEqual(store.find_scan_charts("scan-1", "abc"), [])
            finally:
                store.close()

    def test_scan_file_lookup_by_replay_path_is_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                replay = {
                    "replay_path": r"C:\Replays\Player.MRV",
                    "replay_name": "Player.MRV",
                    "player_name": "Player",
                    "status": "parsed",
                }
                store.put_scan_files("scan-1", [replay])

                self.assertEqual(
                    store.get_scan_file_by_replay_path("scan-1", r"c:\replays\PLAYER.mrv"),
                    replay,
                )
                self.assertIsNone(
                    store.get_scan_file_by_replay_path("scan-1", r"C:\Replays\missing.mrv")
                )
                self.assertIsNone(
                    store.get_scan_file_by_replay_path("other-scan", replay["replay_path"])
                )
            finally:
                store.close()

    def test_first_scan_chart_lookup_filters_sources_before_bounded_ordered_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_scan_charts("scan-first", [
                    {
                        "chart_hash": "same-hash", "path": r"C:\charts\a-osu-7k.osu",
                        "source": "osu", "mode": 3, "key_count": 7, "scan_order": 0,
                    },
                    {
                        "chart_hash": "same-hash", "path": r"C:\charts\b-osu-4k.osu",
                        "source": "osu", "mode": 3, "key_count": 4, "scan_order": 1,
                    },
                    {
                        "chart_hash": "same-hash", "path": r"C:\charts\c-malody.mc",
                        "source": "malody", "mode": 0, "key_count": 4, "scan_order": 2,
                    },
                ])
                plan = store._read_connection.execute(
                    "EXPLAIN QUERY PLAN SELECT payload FROM scan_chart_index "
                    "WHERE scan_id=? AND chart_hash=? AND (source=? OR "
                    "(?='malody' AND ? IN ('mrv','mr') AND source='osu' "
                    "AND json_extract(payload,'$.mode')=3 "
                    "AND json_extract(payload,'$.key_count')=4)) "
                    "ORDER BY path_key LIMIT 1",
                    ("scan-first", "same-hash", "malody", "malody", "mrv"),
                ).fetchall()
                self.assertFalse(any("TEMP B-TREE" in str(row[3]).upper() for row in plan))
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)

                malody = store.find_first_scan_chart("scan-first", "SAME-HASH", "malody", "mrv")
                osu = store.find_first_scan_chart("scan-first", "same-hash", "osu", "osr")
                missing = store.find_first_scan_chart("scan-first", "same-hash", "unknown", "bin")

                store._read_connection.set_trace_callback(None)
                self.assertEqual(malody["path"], r"C:\charts\b-osu-4k.osu")
                self.assertEqual(osu["path"], r"C:\charts\a-osu-7k.osu")
                self.assertIsNone(missing)
                lookup_sql = [statement.upper() for statement in statements if "FROM SCAN_CHART_INDEX" in statement.upper()]
                self.assertEqual(len(lookup_sql), 3)
                self.assertTrue(all("LIMIT 1" in statement for statement in lookup_sql))
            finally:
                store.close()

    def test_legacy_scan_file_page_and_path_lookup_use_sqlite_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                replay = {
                    "replay_path": r"C:\Replays\Player.MRV",
                    "replay_name": "Player.MRV",
                    "player_name": "Player",
                    "status": "matched",
                    "format": "mr",
                }
                store.put_record("scans", "legacy-scan", {
                    "scan_id": "legacy-scan",
                    "files": [replay, {
                        **replay,
                        "replay_path": r"C:\Replays\Other.mrv",
                        "format": "mrv",
                    }],
                    "items": [{"large": "payload"}],
                })

                page, total = store.list_legacy_scan_files("legacy-scan", offset=0, limit=1, legacy_only=True)

                self.assertEqual(total, 1)
                self.assertEqual(page, [replay])
                self.assertEqual(
                    store.get_scan_file_by_replay_path("legacy-scan", r"c:\replays\PLAYER.mrv"),
                    replay,
                )
                metadata = store.get_scan_metadata("legacy-scan")
                self.assertNotIn("files", metadata)
                self.assertNotIn("items", metadata)
                legacy_metadata = store.get_scan_metadata(
                    "legacy-scan", include_legacy_inventory=True,
                )
                self.assertEqual(legacy_metadata["files"][0], replay)
                self.assertEqual(legacy_metadata["items"], [{"large": "payload"}])
                self.assertEqual(store.get_record("scans", "legacy-scan")["items"], [{"large": "payload"}])
            finally:
                store.close()

    def test_indexed_scan_metadata_skips_large_inline_inventory_and_preserves_resume_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                file_marker = "large-file-payload-" + "f" * 100_000
                item_marker = "large-item-payload-" + "i" * 100_000
                store.put_record("scans", "indexed-scan", {
                    "scan_id": "indexed-scan",
                    "status": "completed",
                    "progress": 100,
                    "message": "扫描完成",
                    "created_at": "2026-12-15T00:00:00+00:00",
                    "players": [{"key": "player-1", "name": "Player", "source": "malody"}],
                    "module_config": {
                        "module_selection": {"replay_parser": "auto-replay-parser"},
                        "module_parameters": {"auto-replay-parser": {"strict": True}},
                    },
                    "workflow": {"status": "completed", "counts": {"eligible_count": 1}},
                    "replay_count": 1,
                    "chart_count": 1,
                    "file_count": 2,
                    "matched_count": 1,
                    "eligible_count": 1,
                    "rejected_count": 0,
                    "rejected_replay_count": 0,
                    "rejected_chart_count": 0,
                    "exclusions": {},
                    "exclusion_units": {},
                    "replay_directories": [r"C:\replays"],
                    "chart_directories": [r"C:\charts"],
                    "legacy_confirmations": {"C:\replays\old.mr": {"confirmed": True}},
                    "files": [{"detail": file_marker}],
                    "items": [{"detail": item_marker}],
                })
                store.put_scan_files("indexed-scan", [{
                    "replay_path": r"C:\replays\player.mrv",
                    "replay_name": "player.mrv",
                }])
                store.put_scan_items("indexed-scan", [{
                    "player_key": "player-1",
                    "chart_hash": "chart-1",
                    "eligible": True,
                }])

                decoded_values: list[str] = []
                original_decode = store._decode

                def track_decode(value: Any, fallback: Any = None) -> Any:
                    if isinstance(value, str):
                        decoded_values.append(value)
                    return original_decode(value, fallback)

                store._decode = track_decode
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)
                metadata = store.get_scan_metadata(
                    "indexed-scan", include_legacy_inventory=True,
                )
                resume_scan = store.get_record("scans", "indexed-scan")
                store._read_connection.set_trace_callback(None)

                self.assertEqual(metadata["scan_id"], "indexed-scan")
                self.assertEqual(metadata["status"], "completed")
                self.assertEqual(metadata["players"][0]["key"], "player-1")
                self.assertEqual(metadata["module_config"]["module_selection"]["replay_parser"], "auto-replay-parser")
                self.assertEqual(metadata["workflow"]["counts"]["eligible_count"], 1)
                self.assertIs(metadata["module_config"]["module_parameters"]["auto-replay-parser"]["strict"], True)
                self.assertEqual(metadata["replay_directories"], [r"C:\replays"])
                self.assertEqual(metadata["legacy_confirmations"][r"C:\replays\old.mr"]["confirmed"], True)
                self.assertEqual(metadata["inventory_storage_id"], "indexed-scan")
                self.assertNotIn("files", metadata)
                self.assertNotIn("items", metadata)
                self.assertNotIn("files", resume_scan)
                self.assertNotIn("items", resume_scan)
                self.assertTrue(decoded_values)
                self.assertTrue(all(file_marker not in value and item_marker not in value for value in decoded_values))
                scan_read = next(statement for statement in statements if "FROM scans WHERE id='indexed-scan'" in statement)
                self.assertNotIn("json_remove", scan_read.lower())
                self.assertIn("json_each(scans.payload)", scan_read)
            finally:
                store.close()

    def test_stage_cache_records_write_and_round_trip_in_one_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                statements: list[str] = []
                store._connection.set_trace_callback(statements.append)
                store.put_cache_records([
                    ("accuracy", "score-a", 0.95),
                    ("difficulty", "score-b", {"rcValue": 6.5, "lnValue": 0.0}),
                ])
                store._connection.set_trace_callback(None)

                self.assertEqual(sum(statement.startswith("BEGIN") for statement in statements), 1)
                self.assertEqual(sum(statement == "COMMIT" for statement in statements), 1)
                self.assertEqual(store.get_cache("accuracy", "score-a"), 0.95)
                self.assertEqual(
                    store.get_cache("difficulty", "score-b"),
                    {"rcValue": 6.5, "lnValue": 0.0},
                )
            finally:
                store.close()

    def test_stage_cache_many_reads_are_bounded_and_skip_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_cache_records([
                    ("difficulty", "cached-a", {"rcValue": 6.5, "lnValue": 0.0}),
                    ("difficulty", "cached-b", None),
                    ("accuracy", "other-stage", 0.95),
                ])
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)

                cached = store.get_cache_many(
                    "difficulty",
                    ["cached-a", "missing", "cached-b", "cached-a"],
                    batch_size=2,
                )

                queries = [
                    statement for statement in statements
                    if statement.startswith("SELECT cache_key,value FROM stage_cache")
                ]
                self.assertEqual(len(queries), 2)
                self.assertEqual(cached, {
                    "cached-a": {"rcValue": 6.5, "lnValue": 0.0},
                    "cached-b": None,
                })
            finally:
                store.close()

    def test_stage_cache_point_reads_use_query_only_connection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_cache("accuracy", "cached", 0.95)
                store._read_connection.execute("PRAGMA query_only=ON")
                self.assertEqual(
                    store._read_connection.execute("PRAGMA cache_size").fetchone()[0],
                    -32768,
                )
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)

                self.assertEqual(store.get_cache("accuracy", "cached"), 0.95)
                self.assertFalse(any(statement in {"BEGIN", "ROLLBACK"} for statement in statements))
                self.assertTrue(store.has_cache("accuracy", "cached"))
                self.assertFalse(store.has_cache("accuracy", "missing"))

                queries = [statement for statement in statements if statement.startswith("SELECT")]
                self.assertEqual(len(queries), 3)
            finally:
                store.close()

    def test_stage_cache_point_read_skips_snapshot_transaction_unless_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_cache("accuracy", "cached", 0.95)
                shared_statements: list[str] = []
                store._read_connection.set_trace_callback(shared_statements.append)

                self.assertEqual(store.get_cache("accuracy", "cached"), 0.95)
                self.assertFalse(any(statement in {"BEGIN", "ROLLBACK"} for statement in shared_statements))

                isolated_statements: list[str] = []
                self._track_read_connections(store, isolated_statements)
                self.assertEqual(store.get_cache("accuracy", "cached", isolated=True), 0.95)
                self.assertIn("BEGIN", isolated_statements)
                self.assertIn("ROLLBACK", isolated_statements)
            finally:
                store.close()

    def test_analysis_segments_store_filters_orders_pages_and_deletes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_segments("job-a", [
                    {
                        "id": "segment-low", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                        "accuracy": 92.0, "score": 4.2, "difficulty": 4.0,
                        "duration_seconds": 11.0, "category": "Z stream",
                        "replay_name": "first.mrv", "chart_name": "stream.mc",
                        "trace_replay_ref": "replay-a", "selected_for_budgets": [],
                    },
                    {
                        "id": "segment-high", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                        "accuracy": 98.0, "score": 8.2, "difficulty": 8.0,
                        "duration_seconds": 25.0, "category": "A stream",
                        "replay_name": "second.mrv", "chart_name": "stream.mc",
                        "trace_replay_ref": "replay-b", "selected_for_budgets": ["regular"],
                    },
                ])
                page, total = store.list_analysis_segments(
                    "job-a", limit=1, scope="RC", dimension_id="rc-stream",
                    duration_class="regular", window_ms=100, min_accuracy=95,
                )
                self.assertEqual(total, 1)
                self.assertEqual(page[0]["id"], "segment-high")
                uncounted_page, uncounted_total = store.list_analysis_segments(
                    "job-a", limit=1, include_total=False,
                )
                self.assertIsNone(uncounted_total)
                self.assertEqual(len(uncounted_page), 2)
                page_summary = store.summarize_analysis_segments_by_replay("job-a", ["replay-b"])
                self.assertEqual(page_summary["replay-b"]["selected_count"], 1)
                self.assertEqual(set(page_summary), {"replay-b"})
                self.assertEqual(store.summarize_analysis_segments_by_replay("job-a", []), {})
                self.assertIsNotNone(store.get_analysis_segment("job-a", "segment-high"))
                ascending_score, _ = store.list_analysis_segments(
                    "job-a", limit=1, sort_by="score", sort_direction="asc",
                )
                self.assertEqual(ascending_score[0]["id"], "segment-low")
                ascending_category, _ = store.list_analysis_segments(
                    "job-a", sort_by="category", sort_direction="asc",
                )
                self.assertEqual(
                    [segment["id"] for segment in ascending_category],
                    ["segment-high", "segment-low"],
                )
                ascending_duration, _ = store.list_analysis_segments(
                    "job-a", sort_by="duration_seconds", sort_direction="asc",
                )
                self.assertEqual(
                    [segment["id"] for segment in ascending_duration],
                    ["segment-low", "segment-high"],
                )
                for sort_key in (
                    "score", "difficulty", "accuracy", "duration_seconds",
                    "category", "scope", "window_ms",
                ):
                    for direction in ("asc", "desc"):
                        page, total = store.list_analysis_segments(
                            "job-a", sort_by=sort_key, sort_direction=direction,
                        )
                        self.assertEqual(total, 2)
                        self.assertEqual(len(page), 2)
                with self.assertRaises(ValueError):
                    store.list_analysis_segments("job-a", sort_by="payload")
                with self.assertRaises(ValueError):
                    store.list_analysis_segments("job-a", sort_direction="sideways")
                store.put_analysis_segments("job-a", [{
                    "id": "segment-child", "scope": "RC", "dimension_id": "rc-stream-trill",
                    "parent_id": "rc-stream", "dimension_level": "sub",
                    "duration_class": "regular", "window_ms": 100,
                    "accuracy": 97.0, "score": 6.2, "difficulty": 6.4,
                    "duration_seconds": 18.0, "category": "Trill",
                    "replay_name": "third.mrv", "chart_name": "trill.mc",
                    "trace_replay_ref": "replay-c", "selected_for_budgets": [],
                }])
                parent_segments, parent_total = store.list_analysis_segments(
                    "job-a", dimension_id="rc-stream", min_accuracy=95,
                )
                self.assertEqual(parent_total, 2)
                self.assertEqual({segment["id"] for segment in parent_segments}, {"segment-high", "segment-child"})
                category_matches, category_total = store.list_analysis_segments(
                    "job-a", query="Trill", min_accuracy=95,
                )
                self.assertEqual(category_total, 1)
                self.assertEqual(category_matches[0]["id"], "segment-child")
                parent_chart = store.aggregate_analysis_chart_data(
                    "job-a", dimension_id="rc-stream", window_ms=100, min_accuracy=95,
                )
                self.assertEqual(parent_chart["candidate_count"], 2)
                store.delete_analysis_trace_records("job-a")
                self.assertIsNone(store.get_analysis_segment("job-a", "segment-high"))
            finally:
                store.close()

    def test_analysis_segment_pages_match_legacy_dimension_level_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_segments("indexed-analysis", [{
                    "id": "indexed-parent-segment", "scope": "RC", "dimension_id": "rc-stream",
                    "dimension_level": "parent", "duration_class": "regular", "window_ms": 100,
                    "accuracy": 96.0, "score": 8.0, "difficulty": 8.0, "category": "Stream",
                }])
                indexed, _ = store.list_analysis_segments(
                    "indexed-analysis", dimension_level="major",
                )
                self.assertEqual([item["id"] for item in indexed], ["indexed-parent-segment"])

                store.put_analysis_segments("mixed-analysis", [{
                    "id": "mixed-major", "scope": "RC", "dimension_id": "rc-stream",
                    "dimension_level": "major", "duration_class": "regular", "window_ms": 100,
                    "accuracy": 96.0, "score": 8.0, "difficulty": 8.0, "category": "Stream",
                }, {
                    "id": "mixed-parent", "scope": "RC", "dimension_id": "rc-stream",
                    "dimension_level": "parent", "duration_class": "regular", "window_ms": 100,
                    "accuracy": 96.0, "score": 10.0, "difficulty": 10.0, "category": "Stream",
                }])
                first_mixed, total_mixed = store.list_analysis_segments(
                    "mixed-analysis", limit=1, dimension_level="major",
                )
                second_mixed, _ = store.list_analysis_segments(
                    "mixed-analysis", offset=1, limit=1, dimension_level="major",
                )
                self.assertEqual(total_mixed, 2)
                self.assertEqual(first_mixed[0]["id"], "mixed-parent")
                self.assertEqual(second_mixed[0]["id"], "mixed-major")

                store.put_record("analyses", "legacy-analysis", {
                    "analysis_id": "legacy-analysis",
                    "segments": [{
                        "id": "legacy-parent-segment", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "parent", "duration_class": "regular", "window_ms": 100,
                        "accuracy": 96.0, "score": 8.0, "difficulty": 8.0, "category": "Stream",
                    }],
                })
                legacy, has_more = store.list_legacy_analysis_segments(
                    "legacy-analysis", dimension_level="major",
                )
                self.assertFalse(has_more)
                self.assertEqual([item["id"] for item in legacy], ["legacy-parent-segment"])
            finally:
                store.close()

    def test_analysis_chart_data_aggregates_full_dataset_in_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                segments = [
                    {
                        "id": "burst-segment:100", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "sub", "duration_class": "burst", "duration_seconds": 8.0,
                        "window_ms": 100, "accuracy": 94.0, "score": 5.0, "difficulty": 6.0,
                        "chart_hash": "chart-a", "chart_name": "a.mc", "trace_replay_ref": "replay-a",
                        "selected_for_budgets": ["burst"],
                    },
                    {
                        "id": "regular-segment:100", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 14.0,
                        "window_ms": 100, "accuracy": 96.0, "score": 6.0, "difficulty": 8.0,
                        "chart_hash": "chart-b", "chart_name": "b.mc", "trace_replay_ref": "replay-b",
                        "selected_for_budgets": [],
                    },
                    {
                        "id": "endurance-segment:100", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "sub", "duration_class": "endurance", "duration_seconds": 36.0,
                        "window_ms": 100, "accuracy": 99.0, "score": 9.0, "difficulty": 10.0,
                        "chart_hash": "chart-b", "chart_name": "b.mc", "trace_replay_ref": "replay-b",
                        "selected_for_budgets": ["regular"],
                    },
                    {
                        "id": "low-accuracy:100", "scope": "RC", "dimension_id": "rc-stream",
                        "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 10.0,
                        "window_ms": 100, "accuracy": 85.0, "score": 2.0, "difficulty": 3.0,
                        "chart_hash": "chart-c", "chart_name": "c.mc", "trace_replay_ref": "replay-c",
                        "selected_for_budgets": [],
                    },
                ]
                selections = [
                    {
                        "segment_id": "burst-segment:100", "dimension_id": "rc-stream",
                        "window_ms": 100, "bucket": "burst", "difficulty_rank": 1, "selected": True,
                    },
                    {
                        "segment_id": "regular-segment:100", "dimension_id": "rc-stream",
                        "window_ms": 100, "bucket": "regular", "difficulty_rank": 2, "selected": False,
                    },
                    {
                        "segment_id": "endurance-segment:100", "dimension_id": "rc-stream",
                        "window_ms": 100, "bucket": "regular", "difficulty_rank": 1, "selected": True,
                    },
                    {
                        "segment_id": "endurance-segment:100", "dimension_id": "rc-stream",
                        "window_ms": 100, "bucket": "endurance", "difficulty_rank": 1, "selected": False,
                    },
                ]
                store.put_analysis_segment_batch("job-a", segments, selections)
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)

                result = store.aggregate_analysis_chart_data(
                    "job-a", scope="RC", dimension_level="sub", dimension_id="rc-stream",
                    window_ms=100, min_accuracy=90,
                )

                store._read_connection.set_trace_callback(None)
                self.assertEqual(result["total_count"], 4)
                self.assertEqual(result["candidate_count"], 3)
                self.assertEqual(result["replay_count"], 2)
                self.assertEqual(result["chart_count"], 2)
                self.assertEqual(result["selected_count"], 2)
                self.assertEqual(result["stats_by_duration"], [
                    {"duration_class": "burst", "candidate_count": 1, "sample_count": 1, "selected_count": 1, "replay_count": 1, "chart_count": 1},
                    {"duration_class": "regular", "candidate_count": 3, "sample_count": 2, "selected_count": 1, "replay_count": 1, "chart_count": 1},
                    {"duration_class": "endurance", "candidate_count": 1, "sample_count": 1, "selected_count": 0, "replay_count": 1, "chart_count": 1},
                ])
                regular_heatmap = next(
                    item for item in result["heatmap"] if item["duration_class"] == "regular"
                )
                self.assertEqual(regular_heatmap["dimension_id"], "rc-stream")
                self.assertEqual(regular_heatmap["sample_count"], 2)
                self.assertEqual(regular_heatmap["duration_seconds"], 50.0)
                self.assertAlmostEqual(regular_heatmap["weighted_accuracy"], 98.16)
                self.assertEqual(
                    {item["duration_class"] for item in result["scatter_bins"]},
                    {"burst", "regular", "endurance"},
                )
                self.assertTrue(all("payload" not in item for item in result["heatmap"]))
                self.assertFalse(any(
                    "SELECT payload FROM analysis_segments" in statement
                    for statement in statements
                ))
                with patch.object(
                    store,
                    "_read_snapshot",
                    side_effect=AssertionError("chart aggregation cache hit should not open SQLite"),
                ):
                    cached_result = store.aggregate_analysis_chart_data(
                        "job-a", scope="RC", dimension_level="sub", dimension_id="rc-stream",
                        window_ms=100, min_accuracy=90,
                    )
                self.assertEqual(cached_result, result)

                store.put_analysis_segments("job-a", [{
                    "id": "new-regular-segment:100", "scope": "RC", "dimension_id": "rc-stream",
                    "dimension_level": "sub", "duration_class": "regular", "duration_seconds": 12.0,
                    "window_ms": 100, "accuracy": 97.0, "score": 7.0, "difficulty": 7.0,
                    "chart_hash": "chart-new", "chart_name": "new.mc", "trace_replay_ref": "replay-new",
                }])
                refreshed_result = store.aggregate_analysis_chart_data(
                    "job-a", scope="RC", dimension_level="sub", dimension_id="rc-stream",
                    window_ms=100, min_accuracy=90,
                )
                self.assertEqual(refreshed_result["candidate_count"], 4)
            finally:
                store.close()

    def test_analysis_segment_batch_recomputes_any_selected_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            segment = {
                "id": "segment-a:100", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                "accuracy": 97.0, "score": 7.0, "difficulty": 7.2,
                "duration_seconds": 12.0, "category": "Stream",
                "replay_name": "replay.mrv", "chart_name": "stream.mc",
                "trace_replay_ref": "replay-a", "selected_for_budgets": ["regular"],
            }
            selection = {
                "segment_id": "segment-a:100", "dimension_id": "rc-stream",
                "window_ms": 100, "bucket": "regular", "difficulty_rank": 1,
                "selected": True,
            }
            try:
                store.put_analysis_segment_batch("job-a", [segment], [selection])
                self.assertEqual(store._connection.execute(
                    "SELECT selected FROM analysis_segments WHERE storage_id=? AND segment_id=?",
                    ("job-a", "segment-a:100"),
                ).fetchone()[0], 1)
                segment["selected_for_budgets"] = []
                selection["selected"] = False
                store.put_analysis_segment_batch("job-a", [segment], [selection])
                self.assertEqual(store._connection.execute(
                    "SELECT selected FROM analysis_segments WHERE storage_id=? AND segment_id=?",
                    ("job-a", "segment-a:100"),
                ).fetchone()[0], 0)
                aggregates = store.aggregate_analysis_chart_data("job-a", min_accuracy=90)
                self.assertEqual(aggregates["selected_count"], 0)
            finally:
                store.close()

    def test_analysis_chart_aggregates_legacy_bucket_selection_without_payload_field(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_segment_batch("legacy-selection", [{
                    "id": "legacy-selection:100", "scope": "RC", "dimension_id": "rc-stream",
                    "dimension_level": "major", "duration_class": "regular", "window_ms": 100,
                    "accuracy": 96.0, "score": 8.0, "difficulty": 8.0,
                    "duration_seconds": 12.0, "chart_name": "stream.mc",
                    "replay_name": "legacy.mrv",
                }, {
                    "id": "stale-selection:100", "scope": "RC", "dimension_id": "rc-stream",
                    "dimension_level": "major", "duration_class": "regular", "window_ms": 100,
                    "accuracy": 96.0, "score": 7.0, "difficulty": 7.0,
                    "duration_seconds": 12.0, "chart_name": "stream.mc",
                    "replay_name": "legacy.mrv", "selected_for_budgets": [],
                }], [{
                    "segment_id": "legacy-selection:100", "dimension_id": "rc-stream",
                    "window_ms": 100, "bucket": "regular", "difficulty_rank": 1,
                    "selected": True,
                }, {
                    "segment_id": "stale-selection:100", "dimension_id": "rc-stream",
                    "window_ms": 100, "bucket": "regular", "difficulty_rank": 2,
                    "selected": True,
                }])
                result = store.aggregate_analysis_chart_data(
                    "legacy-selection", dimension_level="major", window_ms=100,
                    min_accuracy=90,
                )
                self.assertEqual(result["selected_count"], 2)
                regular = next(
                    item for item in result["stats_by_duration"]
                    if item["duration_class"] == "regular"
                )
                self.assertEqual(regular["selected_count"], 2)
            finally:
                store.close()

    def test_analysis_segment_and_selection_rows_share_one_read_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            store.put_analysis_segment_batch("job-a", [{
                "id": "segment-a:100", "scope": "RC", "dimension_id": "rc-stream",
                "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                "accuracy": 96.0, "score": 7.6, "difficulty": 8.0,
                "duration_seconds": 18.5, "scorable_note_count": 240,
                "replay_name": "replay.mrv", "chart_name": "stream.mc",
                "selected_for_budgets": ["regular"],
            }], [{
                "segment_id": "segment-a:100", "dimension_id": "rc-stream",
                "window_ms": 100, "bucket": "regular", "difficulty_rank": 1,
                "selected": True, "selection_rank": 1,
            }], recompute_selected=False)
            calls = 0
            original_factory = store._new_read_connection

            def count_read_connections():
                nonlocal calls
                calls += 1
                return original_factory()

            store._new_read_connection = count_read_connections
            try:
                page, total = store.list_analysis_segments(
                    "job-a", limit=10, dimension_id="rc-stream",
                )
                self.assertEqual(total, 1)
                self.assertEqual(page[0]["selection_trace"][0]["selected"], True)
                self.assertEqual(page[0]["selected_for_budgets"], ["regular"])
                self.assertEqual(calls, 1)

                calls = 0
                segment = store.get_analysis_segment("job-a", "segment-a:100", isolated=True)
                self.assertEqual(segment["selection_trace"][0]["selected"], True)
                self.assertEqual(calls, 1)
            finally:
                store.close()

    def test_compact_unselected_analysis_selection_round_trips_with_legacy_empty_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                segments = [
                    {
                        "id": "budget-exhausted",
                        "scope": "RC",
                        "dimension_id": "rc-stream",
                        "dimension_level": "sub",
                        "duration_class": "regular",
                        "window_ms": 100,
                        "accuracy": 94.5,
                        "score": 7.6,
                        "difficulty": 8.25,
                        "duration_seconds": 18.5,
                        "scorable_note_count": 240,
                        "replay_name": "replay.mrv",
                        "chart_name": "stream.mc",
                    },
                    {
                        "id": "legacy-empty-payload",
                        "scope": "RC",
                        "dimension_id": "rc-stream",
                        "dimension_level": "sub",
                        "duration_class": "regular",
                        "window_ms": 100,
                        "accuracy": 96.0,
                        "score": 6.1,
                        "difficulty": 6.4,
                        "duration_seconds": 12.0,
                        "scorable_note_count": 160,
                        "replay_name": "legacy.mrv",
                        "chart_name": "legacy.mc",
                    },
                ]
                selections = [
                    {
                        "segment_id": "budget-exhausted",
                        "dimension_id": "rc-stream",
                        "window_ms": 100,
                        "bucket": "regular",
                        "difficulty_rank": 1,
                        "selected": False,
                        "reason": "budget_exhausted",
                        "cumulative_seconds_before": 499.0,
                        "cumulative_seconds_after": 499.0,
                        "difficulty": -1,
                        "accuracy": 0.0,
                        "individual_score": -1,
                        "duration_seconds": -1,
                        "scorable_note_count": -1,
                    },
                    {
                        "segment_id": "legacy-empty-payload",
                        "dimension_id": "rc-stream",
                        "window_ms": 100,
                        "bucket": "regular",
                        "difficulty_rank": 2,
                        "selected": False,
                    },
                ]
                store.put_analysis_segment_batch("job-a", segments, selections)

                compact_payload = store._connection.execute(
                    "SELECT payload FROM analysis_segment_selections "
                    "WHERE storage_id=? AND segment_id=?",
                    ("job-a", "budget-exhausted"),
                ).fetchone()["payload"]
                legacy_payload = store._connection.execute(
                    "SELECT payload FROM analysis_segment_selections "
                    "WHERE storage_id=? AND segment_id=?",
                    ("job-a", "legacy-empty-payload"),
                ).fetchone()["payload"]
                ranking, total = store.list_analysis_segment_selections(
                    "job-a", "rc-stream", 100, "regular",
                )

                self.assertEqual(Store._decode(compact_payload), {
                    "reason": "budget_exhausted",
                    "cumulative_seconds_before": 499.0,
                    "cumulative_seconds_after": 499.0,
                })
                self.assertEqual(Store._decode(legacy_payload), {})
                self.assertEqual(total, 2)
                self.assertEqual(ranking[0]["reason"], "budget_exhausted")
                self.assertEqual(ranking[0]["cumulative_seconds_before"], 499.0)
                self.assertEqual(ranking[0]["cumulative_seconds_after"], 499.0)
                self.assertEqual(ranking[0]["difficulty"], 8.25)
                self.assertEqual(ranking[0]["accuracy"], 0.945)
                self.assertEqual(ranking[0]["individual_score"], 7.6)
                self.assertEqual(ranking[0]["duration_seconds"], 18.5)
                self.assertEqual(ranking[0]["scorable_note_count"], 240)
                self.assertEqual(ranking[1]["reason"], "not_selected_by_selector")
                self.assertIsNone(ranking[1]["cumulative_seconds_before"])
                self.assertIsNone(ranking[1]["cumulative_seconds_after"])
                self.assertEqual(ranking[1]["difficulty"], 6.4)
                self.assertEqual(ranking[1]["accuracy"], 0.96)
                self.assertEqual(ranking[1]["individual_score"], 6.1)
                self.assertEqual(ranking[1]["duration_seconds"], 12.0)
                self.assertEqual(ranking[1]["scorable_note_count"], 160)
            finally:
                store.close()

    def test_legacy_analysis_segments_backfill_without_loading_result_in_python(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("analyses", "legacy-analysis", {
                    "analysis_id": "legacy-analysis",
                    "trace": {"storage_id": "legacy-job"},
                    "segments": [{
                        "id": "legacy-segment", "scope": "LN", "dimension_id": "ln-density",
                        "dimension_level": "sub", "duration_class": "regular", "window_ms": 100,
                        "accuracy": 95.0, "score": 6.0, "difficulty": 6.0,
                        "replay_name": "legacy.mrv", "chart_name": "legacy.mc",
                        "selected_for_budgets": ["regular"],
                        "selection_trace": [{
                            "bucket": "regular", "window_ms": 100, "difficulty_rank": 1,
                            "selected": True, "selection_rank": 1,
                            "weight": 10.0, "weight_fraction": 1.0,
                        }],
                    }],
                })
                self.assertEqual(store.migrate_analysis_segments_payload("legacy-analysis", "legacy-job"), 1)
                self.assertEqual(store.migrate_analysis_segments_payload("legacy-analysis", "legacy-job"), 0)
                page, total = store.list_analysis_segments("legacy-job", scope="LN")
                self.assertEqual(total, 1)
                self.assertEqual(page[0]["id"], "legacy-segment")
                self.assertEqual(page[0]["selection_trace"][0]["difficulty_rank"], 1)
                self.assertEqual(page[0]["selected_for_budgets"], ["regular"])
                ranking, ranking_total = store.list_analysis_segment_selections(
                    "legacy-job", "ln-density", 100, "regular", limit=1,
                )
                self.assertEqual(ranking_total, 1)
                self.assertEqual(ranking[0]["segment_id"], "legacy-segment")
            finally:
                store.close()

    def test_public_analysis_response_skips_persisted_segment_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("analyses", "large-analysis", {
                    "analysis_id": "large-analysis",
                    "trace": {"storage_id": "large-job"},
                    "dimensions": [],
                    "segments": [{"id": f"segment-{index}"} for index in range(500)],
                    "summary": {"segment_count": 500},
                })
                public = store.get_analysis_public("large-analysis")
                metadata = store.get_analysis_metadata("large-analysis")
                self.assertEqual(public["segments"], [])
                self.assertEqual(metadata["segments"], [])
                self.assertEqual(public["summary"]["segment_count"], 500)
                self.assertEqual(len(store.get_record("analyses", "large-analysis")["segments"]), 500)
            finally:
                store.close()

    def test_public_legacy_analysis_response_migrates_segments_to_pages(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                segments = [{
                    "id": f"legacy-{index}",
                    "scope": "RC",
                    "dimension_id": "rc-stream",
                    "dimension_level": "sub",
                    "duration_class": "regular",
                    "window_ms": 100,
                    "accuracy": 95,
                    "score": float(index),
                    "difficulty": float(index),
                    "selection_trace": [{
                        "bucket": "regular", "window_ms": 100,
                        "difficulty_rank": index + 1, "selected": index == 0,
                    }],
                } for index in range(500)]
                store.put_record("analyses", "legacy-analysis", {
                    "analysis_id": "legacy-analysis",
                    "dimensions": [],
                    "segments": segments,
                    "summary": {"segment_count": len(segments)},
                })

                public = store.get_analysis_public("legacy-analysis")
                page, total = store.list_analysis_segments(
                    "legacy-analysis", limit=25, dimension_id="rc-stream",
                )

                self.assertEqual(public["segments"], [])
                self.assertEqual(total, len(segments))
                self.assertEqual(len(page), 25)
                self.assertEqual(page[0]["id"], "legacy-499")
                self.assertEqual(page[-1]["selection_trace"][0]["bucket"], "regular")
            finally:
                store.close()

    def test_analysis_candidate_pages_keep_difficulty_ties_stable_and_seek_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_trace_records(
                    "analysis-1",
                    "candidate:rc-stream",
                    [
                        (record_key, {"difficulty": 7.0, "duration_class": "regular"})
                        for record_key in ("alpha", "bravo", "charlie", "delta", "echo")
                    ],
                )

                candidates = list(store.iter_analysis_trace_candidates(
                    "analysis-1",
                    "rc-stream",
                    "regular",
                    100,
                    None,
                    batch_size=2,
                ))

                self.assertEqual(
                    [record_key for record_key, _ in candidates],
                    ["alpha", "bravo", "charlie", "delta", "echo"],
                )

                plan = store._read_connection.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT record_key, payload, candidate_difficulty
                    FROM analysis_trace_records
                    WHERE storage_id=? AND kind=? AND candidate_duration_class=?
                        AND candidate_difficulty IS NOT NULL
                        AND candidate_difficulty <= ?
                        AND (candidate_difficulty < ? OR
                            (candidate_difficulty = ? AND record_key > ?))
                    ORDER BY candidate_difficulty DESC, record_key ASC
                    LIMIT ?
                    """,
                    (
                        "analysis-1", "candidate:rc-stream", "regular",
                        7.0, 7.0, 7.0, "bravo", 2,
                    ),
                ).fetchall()
                index_detail = next(
                    row["detail"] for row in plan
                    if "analysis_candidate_order_idx" in row["detail"]
                )
                self.assertIn("candidate_difficulty<?", index_detail.replace(" ", ""))
            finally:
                store.close()

    def test_analysis_trace_records_bulk_insert_and_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_trace_records(
                    "analysis-1",
                    "replay",
                    [
                        ("replay-a", {"file_name": "a.mrv", "status": "scored"}),
                        ("replay-b", {"file_name": "b.mrv", "status": "rejected"}),
                    ],
                )
                updated_a = {
                    "file_name": "a-updated.mrv",
                    "player_name": "TestPlayer",
                    "status": "scored",
                }
                store.put_analysis_trace_records(
                    "analysis-1",
                    "replay",
                    [
                        ("replay-a", updated_a),
                        ("replay-c", {"file_name": "c.mrv", "status": "scored"}),
                    ],
                )

                self.assertEqual(
                    store.get_analysis_trace_record("analysis-1", "replay", "replay-a"),
                    updated_a,
                )
                self.assertEqual(
                    store.get_analysis_trace_record("analysis-1", "replay", "replay-b"),
                    {"file_name": "b.mrv", "status": "rejected"},
                )
                self.assertEqual(
                    store.get_analysis_trace_record("analysis-1", "replay", "replay-c"),
                    {"file_name": "c.mrv", "status": "scored"},
                )
                matching, total = store.list_analysis_trace_records(
                    "analysis-1", "replay", 0, 10, "TestPlayer"
                )
                self.assertEqual(total, 1)
                self.assertEqual(matching, [("replay-a", updated_a)])
            finally:
                store.close()

    def test_analysis_trace_records_batch_lookup_by_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_trace_records(
                    "job-1",
                    "fragment",
                    [
                        ("fragment-a", {"status": "scored"}),
                        ("fragment-b", {"status": "scoring"}),
                        ("fragment-other", {"status": "ignored"}),
                    ],
                )
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)

                records = store.get_analysis_trace_records_by_keys(
                    "job-1", "fragment", ["fragment-b", "missing", "fragment-a"]
                )

                selects = [
                    statement for statement in statements
                    if statement.lstrip().upper().startswith("SELECT")
                ]
                self.assertEqual(len(selects), 1)
                self.assertEqual(records, {
                    "fragment-a": {"status": "scored"},
                    "fragment-b": {"status": "scoring"},
                })
                with self.assertRaises(ValueError):
                    store.get_analysis_trace_records_by_keys(
                        "job-1", "fragment", [f"fragment-{index}" for index in range(41)]
                    )
            finally:
                store.close()

    def test_analysis_trace_record_groups_stream_in_one_atomic_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_trace_record("analysis-1", "replay", "a", {"status": "old"})
                statements: list[str] = []
                store._connection.set_trace_callback(statements.append)
                store.put_analysis_trace_record_groups("analysis-1", iter([
                    ("replay", iter([("a", {"status": "scored", "player_name": "TestPlayer"})])),
                    ("chart", iter([("a", {"chart_hash": "chart-1"})])),
                ]))
                store._connection.set_trace_callback(None)

                self.assertEqual(sum(statement.startswith("BEGIN") for statement in statements), 1)
                self.assertEqual(sum(statement == "COMMIT" for statement in statements), 1)
                matching, total = store.list_analysis_trace_records("analysis-1", "replay", 0, 10, "TestPlayer")
                self.assertEqual(total, 1)
                self.assertEqual(matching, [("a", {"status": "scored", "player_name": "TestPlayer"})])
                self.assertEqual(
                    store.get_analysis_trace_record("analysis-1", "chart", "a"),
                    {"chart_hash": "chart-1"},
                )

                with self.assertRaises(ValueError):
                    store.put_analysis_trace_record_groups("analysis-1", iter([
                        ("replay", iter([("b", {"status": "scored"})])),
                        ("", iter([])),
                    ]))
                self.assertIsNone(store.get_analysis_trace_record("analysis-1", "replay", "b"))
            finally:
                store.close()

    def test_analysis_trace_records_by_status_prioritizes_and_pages_filtered_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_trace_records("analysis-1", "replay", [
                    ("z-completed", {"status": "completed", "player_name": "TestPlayer"}),
                    ("a-excluded", {"status": "excluded", "player_name": "TestPlayer"}),
                    ("b-aligned", {"status": "aligned", "player_name": "TestPlayer"}),
                    ("a-scored", {"status": "scored", "player_name": "TestPlayer"}),
                    ("a-completed", {"status": "completed", "player_name": "TestPlayer"}),
                    ("a-rejected", {"status": "rejected", "player_name": "TestPlayer"}),
                    ("a-processing", {"status": "processing", "player_name": "TestPlayer"}),
                    ("a-aligned", {"status": "aligned", "player_name": "TestPlayer"}),
                    ("z-custom", {"status": "custom", "player_name": "TestPlayer"}),
                    ("a-other-completed", {"status": "completed", "player_name": "OtherPlayer"}),
                ])

                first_page, total, status_counts = store.list_analysis_trace_records_by_status(
                    "analysis-1", "replay", offset=0, limit=3, query="TestPlayer"
                )
                second_page, second_total, second_status_counts = store.list_analysis_trace_records_by_status(
                    "analysis-1", "replay", offset=3, limit=3, query="TestPlayer"
                )
                final_page, final_total, final_status_counts = store.list_analysis_trace_records_by_status(
                    "analysis-1", "replay", offset=6, limit=3, query="TestPlayer"
                )

                self.assertEqual([key for key, _ in first_page], [
                    "a-completed", "z-completed", "a-aligned",
                ])
                self.assertEqual([key for key, _ in second_page], [
                    "b-aligned", "a-processing", "a-rejected",
                ])
                self.assertEqual([key for key, _ in final_page], ["a-excluded", "a-scored", "z-custom"])
                self.assertEqual(total, 9)
                self.assertEqual(second_total, total)
                self.assertEqual(final_total, total)
                self.assertEqual(status_counts, {
                    "completed": 2,
                    "aligned": 2,
                    "processing": 1,
                    "rejected": 1,
                    "excluded": 1,
                    "scored": 1,
                    "custom": 1,
                })
                self.assertEqual(second_status_counts, status_counts)
                self.assertEqual(final_status_counts, status_counts)
            finally:
                store.close()

    def test_analysis_trace_summary_page_avoids_loading_full_replay_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_trace_records("analysis-1", "replay", [
                    (
                        "a-completed",
                        {
                            "replay_sha256": "a" * 64,
                            "file_name": "source.mrv",
                            "player_name": "Player",
                            "chart_hash": "chart-a",
                            "status": "completed",
                            "stages": {"alignment": {"available": True}},
                            "rejection": "not rejected",
                            "large_trace": "x" * 100_000,
                        },
                    ),
                    (
                        "b-rejected",
                        {
                            "replay_sha256": "b" * 64,
                            "file_name": "rejected.mrv",
                            "player_name": "Player",
                            "chart_hash": "chart-b",
                            "status": "rejected",
                            "stages": {},
                            "rejection": {"code": "invalid_input"},
                        },
                    ),
                ])

                page, total, status_counts = store.list_analysis_trace_records_by_status(
                    "analysis-1", "replay", offset=0, limit=2, summary=True,
                )

                self.assertEqual([key for key, _ in page], ["a-completed", "b-rejected"])
                self.assertEqual(total, 2)
                self.assertEqual(status_counts, {"completed": 1, "rejected": 1})
                self.assertEqual(page[0][1], {
                    "replay_sha256": "a" * 64,
                    "file_name": "source.mrv",
                    "player_name": "Player",
                    "chart_hash": "chart-a",
                    "status": "completed",
                    "rejection": "not rejected",
                    "stages": ["alignment"],
                })
                self.assertEqual(page[1][1]["rejection"], {"code": "invalid_input"})
                self.assertNotIn("large_trace", page[0][1])
            finally:
                store.close()

    def test_indexed_analysis_flow_summary_uses_limit_plus_one_without_exact_total(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_analysis_segments("analysis-flow", [
                    {
                        "id": f"segment-{replay}-{part}",
                        "scope": "RC",
                        "dimension_id": "rc-stream",
                        "duration_class": "regular",
                        "window_ms": 100,
                        "accuracy": 96,
                        "score": 8,
                        "difficulty": 8,
                        "replay_name": f"{replay}.mrv",
                        "chart_name": "stream.mc",
                        "trace_replay_ref": replay,
                        "selected_for_budgets": ["regular"] if part == 0 else [],
                    }
                    for replay in ("replay-a", "replay-b", "replay-c")
                    for part in range(2)
                ])
                statements: list[str] = []
                store._read_connection.set_trace_callback(statements.append)

                first, first_total, first_has_more = store.list_analysis_segment_replay_summaries(
                    "analysis-flow", offset=0, limit=1,
                )
                second, second_total, second_has_more = store.list_analysis_segment_replay_summaries(
                    "analysis-flow", offset=1, limit=1,
                )
                last, last_total, last_has_more = store.list_analysis_segment_replay_summaries(
                    "analysis-flow", offset=2, limit=1,
                )

                self.assertEqual([row["replay_trace_ref"] for row in first], ["replay-a"])
                self.assertEqual([row["replay_trace_ref"] for row in second], ["replay-b"])
                self.assertEqual([row["replay_trace_ref"] for row in last], ["replay-c"])
                self.assertIsNone(first_total)
                self.assertIsNone(second_total)
                self.assertEqual(last_total, 3)
                self.assertTrue(first_has_more)
                self.assertTrue(second_has_more)
                self.assertFalse(last_has_more)
                indexed_queries = [
                    statement for statement in statements
                    if "GROUP BY replay_trace_ref ORDER BY replay_trace_ref LIMIT 2 OFFSET" in statement
                ]
                self.assertEqual(len(indexed_queries), 3)
                self.assertTrue(all(
                    "SELECT replay_trace_ref FROM analysis_segments" in statement
                    for statement in indexed_queries
                ))
                page_aggregates = [
                    statement for statement in statements
                    if "COUNT(*) AS segment_count" in statement
                    and "FROM analysis_segments INDEXED BY analysis_segments_replay_idx" in statement
                    and "GROUP BY replay_trace_ref" in statement
                ]
                self.assertEqual(len(page_aggregates), 3)
                self.assertTrue(all("replay_trace_ref IN (" in statement for statement in page_aggregates))
                self.assertFalse(any("COUNT(DISTINCT" in statement.upper() for statement in statements))
            finally:
                store.close()

    def test_analysis_flow_metadata_projects_without_segments_or_trace(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("analyses", "analysis-flow", {
                    "workflow": {"status": "completed", "stages": [{"stage": "accuracy"}]},
                    "summary": {"replay_count": 42},
                    "exclusions": {"rejected": 3},
                    "trace": {"storage_id": "trace-flow", "payload": "omit"},
                    "segments": [{"large": "x" * 100_000}],
                    "large_result": "y" * 100_000,
                })
                statements: list[str] = []
                self._track_read_connections(store, statements)

                flow_metadata = store.get_analysis_flow_metadata("analysis-flow")

                self.assertEqual(flow_metadata, {
                    "workflow": {"status": "completed", "stages": [{"stage": "accuracy"}]},
                    "summary": {"replay_count": 42},
                    "exclusions": {"rejected": 3},
                    "trace": {"storage_id": "trace-flow"},
                })
                query = next(statement for statement in statements if "FROM analyses WHERE id" in statement)
                self.assertNotIn("json_remove", query)
                self.assertNotIn("payload FROM analyses", query)
            finally:
                store.close()

    def test_analysis_trace_records_upsert_search_page_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                nested_replay = {
                    "replay": {
                        "replay_sha256": "sha-a",
                        "replay_name": "beta.mrv",
                        "player_name": "Guest",
                        "chart_hash": "chart-beta",
                        "status": "rejected",
                    },
                    "stages": {"parse": {"available": True}},
                }
                updated_replay = {
                    "replay_sha256": "sha-b",
                    "file_name": "alpha-stream.mrv",
                    "player_name": "TestPlayer",
                    "chart_hash": "chart-alpha",
                    "status": "scored",
                }
                store.put_analysis_trace_record("analysis-1", "replay", "b", {
                    "replay_sha256": "old-sha",
                    "file_name": "old.mrv",
                })
                store.put_analysis_trace_record(
                    "analysis-1", "replay", "a", nested_replay
                )
                store.put_analysis_trace_record(
                    "analysis-1", "replay", "b", updated_replay
                )
                store.put_analysis_trace_record("analysis-1", "chart", "chart-1", {"chart_hash": "x"})
                store.put_analysis_trace_record("analysis-2", "replay", "a", updated_replay)

                self.assertEqual(
                    store.get_analysis_trace_record("analysis-1", "replay", "a"),
                    nested_replay,
                )
                self.assertEqual(
                    store.get_analysis_trace_record("analysis-1", "replay", "b"),
                    updated_replay,
                )
                self.assertEqual(
                    store.get_analysis_replay_trace_by_sha256("analysis-1", "SHA-B"),
                    ("b", updated_replay),
                )
                self.assertEqual(
                    store.get_analysis_replay_trace_by_sha256("analysis-1", "SHA-B"),
                    ("b", updated_replay),
                )
                first_page, total = store.list_analysis_trace_records(
                    "analysis-1", "replay", 0, 1
                )
                self.assertEqual(total, 2)
                self.assertEqual(first_page, [("a", nested_replay)])
                second_page, _ = store.list_analysis_trace_records(
                    "analysis-1", "replay", 1, 1
                )
                self.assertEqual(second_page, [("b", updated_replay)])

                matching, match_count = store.list_analysis_trace_records(
                    "analysis-1", "replay", 0, 10, "TestPlayer"
                )
                self.assertEqual(match_count, 1)
                self.assertEqual(matching, [("b", updated_replay)])
                matching, match_count = store.list_analysis_trace_records(
                    "analysis-1", "replay", 0, 10, "beta"
                )
                self.assertEqual(match_count, 1)
                self.assertEqual(matching, [("a", nested_replay)])
                self.assertEqual(
                    list(store.iter_analysis_trace_records("analysis-1", "replay", batch_size=1)),
                    [("a", nested_replay), ("b", updated_replay)],
                )
                with self.assertRaises(ValueError):
                    list(store.iter_analysis_trace_records("analysis-1", "replay", batch_size=513))
                self.assertEqual(
                    store.count_analysis_trace_statuses("analysis-1", "replay"),
                    {"rejected": 1, "scored": 1},
                )
                self.assertEqual(
                    store.count_analysis_trace_statuses("analysis-1", "replay", "TestPlayer"),
                    {"scored": 1},
                )
                self.assertEqual(
                    store.count_analysis_trace_statuses("analysis-1", "replay", "beta"),
                    {"rejected": 1},
                )
                _, match_count = store.list_analysis_trace_records(
                    "analysis-1", "replay", 0, 10, "alpha%"
                )
                self.assertEqual(match_count, 0)

                indexes = {
                    row["name"]
                    for row in store._connection.execute(
                        "PRAGMA index_list(analysis_trace_records)"
                    )
                }
                self.assertIn("analysis_trace_replay_search_idx", indexes)
                self.assertIn("analysis_trace_status_idx", indexes)
                self.assertEqual(store.delete_analysis_trace_records("analysis-1"), 3)
                self.assertIsNone(
                    store.get_analysis_trace_record("analysis-1", "replay", "a")
                )
                self.assertEqual(
                    store.get_analysis_trace_record("analysis-2", "replay", "a"),
                    updated_replay,
                )
            finally:
                store.close()

    def test_deleting_analysis_or_job_cleans_associated_trace_records(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("jobs", "job-1", {
                    "analysis_id": "analysis-1",
                    "task_type": "analysis",
                })
                store.put_analysis_trace_record("job-1", "replay", "r1", {"status": "scored"})
                store.put_analysis_trace_record(
                    "analysis-1", "replay", "r1", {"status": "scored"}
                )
                self.assertTrue(store.delete_record("jobs", "job-1"))
                self.assertIsNone(store.get_analysis_trace_record("job-1", "replay", "r1"))
                self.assertIsNone(store.get_analysis_trace_record("analysis-1", "replay", "r1"))

                store.put_record("analyses", "analysis-2", {"player_name": "Player"})
                store.put_analysis_trace_record(
                    "analysis-2", "replay", "r2", {"status": "scored"}
                )
                self.assertTrue(store.delete_record("analyses", "analysis-2"))
                self.assertIsNone(store.get_analysis_trace_record("analysis-2", "replay", "r2"))

                store.put_record("jobs", "job-3", {"analysis_id": "analysis-3"})
                store.put_record("analyses", "analysis-3", {"player_name": "Player"})
                store.put_analysis_trace_record(
                    "job-3", "replay", "r3", {"status": "scored"}
                )
                store.put_analysis_trace_record(
                    "analysis-3", "replay", "r3", {"status": "scored"}
                )
                self.assertTrue(store.delete_analysis_and_job("analysis-3"))
                self.assertIsNone(store.get_analysis_trace_record("job-3", "replay", "r3"))
                self.assertIsNone(store.get_analysis_trace_record("analysis-3", "replay", "r3"))
            finally:
                store.close()

    def test_scan_history_projects_only_job_status_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("scans", "scan-large", {
                    "scan_id": "scan-large",
                    "status": "scanning",
                    "progress": 40,
                    "message": "扫描中",
                    "replay_count": 12,
                    "files": [{"detail": "large scan payload" * 1000}],
                })
                store.put_record("jobs", "scan-large", {
                    "status": "scanning",
                    "progress": 0,
                    "message": "正在解析",
                    "replay_count": 12,
                    "matched_count": 8,
                    "eligible_count": 7,
                    "rejected_count": 5,
                    "workflow": {"detail": "workflow payload" * 1000},
                })
                statements: list[str] = []
                self._track_read_connections(store, statements)

                items, total = store.list_scan_summaries(20, 0)

                self.assertEqual(total, 1)
                self.assertEqual(items[0]["status"], "scanning")
                self.assertEqual(items[0]["progress"], 0)
                self.assertEqual(items[0]["message"], "正在解析")
                self.assertEqual(items[0]["replay_count"], 12)
                self.assertEqual(items[0]["matched_count"], 8)
                self.assertEqual(items[0]["eligible_count"], 7)
                self.assertEqual(items[0]["rejected_count"], 5)
                scan_listing_sql = next(
                    statement for statement in statements
                    if "FROM scans AS s" in statement
                )
                self.assertNotIn("j.payload AS job_payload", scan_listing_sql)
                self.assertNotIn("s.payload AS", scan_listing_sql)

                job_items, _ = store.list_job_summaries(20, 0)
                job_listing_sql = next(
                    statement for statement in statements
                    if "FROM jobs AS j" in statement
                )
                self.assertEqual(job_items[0]["replay_count"], 12)
                self.assertEqual(job_items[0]["matched_count"], 8)
                self.assertEqual(job_items[0]["eligible_count"], 7)
                self.assertEqual(job_items[0]["rejected_count"], 5)
                self.assertNotIn("s.payload", job_listing_sql)
            finally:
                store.close()

    def test_job_history_order_has_covering_expression_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                plan = store._connection.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT id FROM jobs
                    ORDER BY CASE
                        WHEN json_extract(payload, '$.status')
                            IN ('queued', 'running', 'scanning', 'cancelling') THEN 0
                        ELSE 1
                    END, updated_at DESC, id DESC
                    LIMIT 20
                    """
                ).fetchall()
                self.assertTrue(any("jobs_list_order_idx" in row["detail"] for row in plan))
            finally:
                store.close()

    def test_analysis_history_projects_summary_without_trace_or_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("analyses", "analysis-large", {
                    "player_name": "Player",
                    "summary": {
                        "coverage": 0.95,
                        "effective_seconds": 950,
                        "target_seconds": 1000,
                        "segment_count": 12,
                        "replay_count": 3,
                        "chart_count": 2,
                        "detail": "omit",
                    },
                    "configuration_snapshot": {
                        "source_types": ["malody"],
                        "source_rules": {"malody": {"timing_delta_rule": "v1"}},
                        "selected_fusion": "weighted-mean",
                        "compare_fusion": True,
                        "parameters": {"weight_by": "duration", "miss_windows": [50, 100]},
                    },
                    "dimensions": [{
                        "id": "rc-total",
                        "label": "RC",
                        "scope": "RC",
                        "level": "total",
                        "score": 123.4,
                        "values": {"large": "omit"},
                    }],
                    "segments": [{"detail": "segment payload" * 1000}],
                    "trace": {"detail": "trace payload" * 1000},
                })
                statements: list[str] = []
                self._track_read_connections(store, statements)

                items, total = store.list_analysis_summaries(20, 0)

                self.assertEqual(total, 1)
                self.assertEqual(items[0]["player_name"], "Player")
                self.assertEqual(items[0]["summary"], {
                    "coverage": 0.95,
                    "effective_seconds": 950,
                    "target_seconds": 1000,
                    "segment_count": 12,
                    "replay_count": 3,
                    "chart_count": 2,
                })
                self.assertEqual(items[0]["dimension_summary"], [{
                    "id": "rc-total",
                    "label": "RC",
                    "scope": "RC",
                    "level": "total",
                    "score": 123.4,
                }])
                listing_sql = next(statement for statement in statements if "FROM analyses AS a" in statement)
                self.assertIn("LEFT JOIN analysis_summaries", listing_sql)
                self.assertNotIn("a.payload AS", listing_sql)
                plan = store._read_connection.execute(
                    "EXPLAIN QUERY PLAN SELECT a.id,j.id FROM analyses AS a LEFT JOIN jobs AS j "
                    "ON j.id=(SELECT matched.id FROM jobs AS matched INDEXED BY jobs_analysis_id_idx "
                    "WHERE json_extract(matched.payload,'$.analysis_id')=a.id "
                    "ORDER BY matched.updated_at DESC,matched.id DESC LIMIT 1) "
                    "ORDER BY a.created_at DESC,a.id DESC LIMIT 20"
                ).fetchall()
                self.assertTrue(any("jobs_analysis_id_idx" in row["detail"] for row in plan))
            finally:
                store.close()

    def test_legacy_analysis_history_uses_job_summary_without_reading_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                with store._connection:
                    store._connection.execute(
                        "INSERT INTO analyses(id,payload,created_at) VALUES(?,?,?)",
                        (
                            "legacy-analysis",
                            Store._encode({
                                "player_name": "Legacy Player",
                                "summary": {
                                    "coverage": 0.75,
                                    "effective_seconds": 750,
                                    "target_seconds": 1000,
                                    "segment_count": 8,
                                },
                                "dimensions": [{
                                    "id": "rc-stream",
                                    "label": "Stream",
                                    "scope": "RC",
                                    "level": "sub",
                                    "score": 7.25,
                                }],
                                "configuration_snapshot": {
                                    "source_types": ["malody"],
                                    "source_rules": {"malody": {"timing": "input-events"}},
                                    "selected_fusion": "weighted-mean",
                                    "compare_fusion": True,
                                    "parameters": {
                                        "weight_by": "duration",
                                        "miss_windows": [50, 100],
                                    },
                                },
                                "segments": [{"large": "omit" * 1000}],
                            }),
                            "2026-01-01T00:00:00+00:00",
                        ),
                    )
                    store._connection.execute(
                        "INSERT INTO jobs(id,payload,updated_at) VALUES(?,?,?)",
                        (
                            "legacy-job",
                            '{"analysis_id":"legacy-analysis","task_type":"analysis",'
                            '"player_name":"Player","status":"completed",'
                            '"replay_count":42,"chart_count":17}',
                            "2026-01-01T00:00:00+00:00",
                        ),
                    )
                statements: list[str] = []
                self._track_read_connections(store, statements)

                items, total = store.list_analysis_summaries(20, 0)

                self.assertEqual(total, 1)
                self.assertEqual(items[0]["analysis_id"], "legacy-analysis")
                self.assertEqual(items[0]["player_name"], "Legacy Player")
                self.assertEqual(items[0]["summary"], {
                    "coverage": 0.75,
                    "effective_seconds": 750,
                    "target_seconds": 1000,
                    "segment_count": 8,
                    "replay_count": 42,
                    "chart_count": 17,
                })
                self.assertEqual(items[0]["dimension_summary"], [{
                    "id": "rc-stream",
                    "label": "Stream",
                    "scope": "RC",
                    "level": "sub",
                    "score": 7.25,
                }])
                backfilled = store._connection.execute(
                    "SELECT payload FROM analysis_summaries WHERE analysis_id=?",
                    ("legacy-analysis",),
                ).fetchone()
                self.assertIsNotNone(backfilled)
                self.assertIn('"coverage":0.75', backfilled["payload"])
                self.assertNotIn('"large"', backfilled["payload"])
                listing_sql = next(statement for statement in statements if "FROM analyses AS a" in statement)
                self.assertIn("analysis_summaries", listing_sql)
                self.assertNotIn("a.payload AS", listing_sql)
            finally:
                store.close()

    def test_scan_history_falls_back_to_scan_record_when_job_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("scans", "orphan-scan", {
                    "scan_id": "orphan-scan",
                    "status": "completed",
                    "progress": 100,
                    "message": "扫描完成",
                    "replay_count": 20,
                    "matched_count": 18,
                    "eligible_count": 16,
                    "rejected_count": 2,
                })

                items, total = store.list_scan_summaries(20, 0)

                self.assertEqual(total, 1)
                self.assertEqual(items[0]["status"], "completed")
                self.assertEqual(items[0]["progress"], 100)
                self.assertEqual(items[0]["message"], "扫描完成")
                self.assertEqual(items[0]["replay_count"], 20)
                self.assertEqual(items[0]["matched_count"], 18)
                self.assertEqual(items[0]["eligible_count"], 16)
                self.assertEqual(items[0]["rejected_count"], 2)
            finally:
                store.close()

    def test_job_history_projects_small_live_workflow_but_detail_retains_full_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                full_job = {
                    "id": "analysis-live",
                    "task_type": "analysis",
                    "status": "running",
                    "progress": 91.5,
                    "message": "计算片段难度与 ACC",
                    "player_name": "Player",
                    "replay_count": 100,
                    "chart_count": 25,
                    "analysis_id": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "configuration": {"large": "configuration" * 1000},
                    "workflow": {
                        "schema_version": 1,
                        "status": "running",
                        "current_stage": "difficulty",
                        "current_item": {
                            "file_name": "active.mrv",
                            "player_name": "Player",
                            "status": "completed",
                            "stage": "difficulty",
                            "data": {"large": "current item" * 1000},
                        },
                        "stages": [{
                            "stage": "difficulty",
                            "status": "running",
                            "unit": "fragment",
                            "processed": 17,
                            "total": 100,
                            "rejected": 2,
                            "rejection_reasons": {"difficulty_unavailable": 2},
                            "last_item": {"data": {"large": "stage detail" * 1000}},
                        }],
                    },
                }
                store.put_record("jobs", "analysis-live", full_job)

                items, total = store.list_job_summaries(20, 0)
                summary = items[0]
                current_item = summary["workflow"]["current_item"]
                stage = summary["workflow"]["stages"][0]

                self.assertEqual(total, 1)
                self.assertEqual(summary["message"], full_job["message"])
                self.assertEqual(summary["player_name"], "Player")
                self.assertEqual(current_item["file_name"], "active.mrv")
                self.assertNotIn("data", current_item)
                self.assertEqual(stage["processed"], 17)
                self.assertNotIn("last_item", stage)
                self.assertNotIn("configuration", summary)
                self.assertEqual(
                    store.get_record("jobs", "analysis-live")["configuration"],
                    full_job["configuration"],
                )
            finally:
                store.close()

    def test_job_progress_projects_workflow_without_full_item_data(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                store.put_record("jobs", "large-live-job", {
                    "id": "large-live-job",
                    "status": "running",
                    "progress": 92.5,
                    "message": "计算片段 ACC",
                    "error": None,
                    "analysis_id": None,
                    "configuration": {"large": "configuration" * 1000},
                    "workflow": {
                        "schema_version": 1,
                        "status": "running",
                        "current_stage": "accuracy",
                        "current_item": {
                            "file_name": "active.mrv",
                            "player_name": "Player",
                            "status": "scored",
                            "stage": "accuracy",
                            "data": {"observations": ["large detail"] * 1000},
                        },
                        "stages": [{
                            "stage": "accuracy",
                            "status": "running",
                            "unit": "fragment_window",
                            "processed": 617000,
                            "total": 640000,
                            "rejected": 23,
                            "rejection_reasons": {},
                            "last_item": {"data": {"large": "stage payload" * 1000}},
                        }],
                    },
                })

                progress = store.get_job_progress("large-live-job")
                full = store.get_record("jobs", "large-live-job")

                self.assertEqual(progress["progress"], 92.5)
                self.assertEqual(progress["workflow"]["current_stage"], "accuracy")
                self.assertEqual(progress["workflow"]["stages"][0]["processed"], 617000)
                self.assertNotIn("data", progress["workflow"]["current_item"])
                self.assertNotIn("last_item", progress["workflow"]["stages"][0])
                self.assertIn("configuration", full)
                self.assertIn("data", full["workflow"]["current_item"])
            finally:
                store.close()

    def test_replay_blacklist_persists_normalized_sha_and_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database_path = Path(temporary) / "metrics.sqlite3"
            store = Store(database_path)
            replay_sha = "A" * 64
            created = store.set_replay_blacklist(replay_sha, "调试回放")
            self.assertEqual(created["replay_sha256"], replay_sha.lower())
            self.assertEqual(created["reason"], "调试回放")
            store.close()

            reopened = Store(database_path)
            self.assertEqual(reopened.list_replay_blacklist()[0]["replay_sha256"], replay_sha.lower())
            self.assertTrue(reopened.remove_replay_blacklist(replay_sha.lower()))
            self.assertEqual(reopened.list_replay_blacklist(), [])
            reopened.close()

    def test_replay_blacklist_rejects_invalid_sha_and_empty_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            with self.assertRaises(ValueError):
                store.set_replay_blacklist("not-a-sha", "reason")
            with self.assertRaises(ValueError):
                store.set_replay_blacklist("a" * 64, " ")
            store.close()

    def test_cached_null_is_distinct_from_cache_miss(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            self.assertIs(store.get_cache("fusion", "null"), CACHE_MISS)

            store.put_cache("fusion", "null", None)

            self.assertIsNone(store.get_cache("fusion", "null"))
            store.close()

    def test_cached_null_is_reused_by_cached_stage(self) -> None:
        from backend.app.pipeline import _cached_stage

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls = {"count": 0}

            def compute() -> None:
                calls["count"] += 1
                return None

            first, _ = _cached_stage(
                store,
                "fusion",
                {"selection": "empty"},
                {"id": "nullable-fusion", "version": "1"},
                {},
                compute,
            )
            second, _ = _cached_stage(
                store,
                "fusion",
                {"selection": "empty"},
                {"id": "nullable-fusion", "version": "1"},
                {},
                compute,
            )

            self.assertIsNone(first)
            self.assertIsNone(second)
            self.assertEqual(calls["count"], 1)
            store.close()

    def test_interrupted_jobs_become_failed_and_remain_deletable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            store.put_record("scans", "scan-interrupted", {
                "scan_id": "scan-interrupted",
                "status": "scanning",
                "progress": 63.25,
                "message": "解析回放",
            })
            store.put_record("jobs", "scan-interrupted", {
                "id": "scan-interrupted",
                "task_type": "scan",
                "status": "scanning",
                "progress": 63.25,
                "message": "解析回放",
            })
            store.put_record("jobs", "analysis-interrupted", {
                "id": "analysis-interrupted",
                "task_type": "analysis",
                "status": "running",
                "progress": 47,
            })
            store.put_record("jobs", "analysis-completed", {
                "id": "analysis-completed",
                "task_type": "analysis",
                "status": "completed",
                "progress": 100,
            })
            store.put_record("jobs", "analysis-owned-by-live-process", {
                "id": "analysis-owned-by-live-process",
                "task_type": "analysis",
                "status": "running",
                "owner_pid": os.getpid(),
                "progress": 25,
            })

            self.assertEqual(store.mark_interrupted_jobs(), 2)

            interrupted_scan = store.get_record("jobs", "scan-interrupted")
            self.assertEqual(interrupted_scan["status"], "failed")
            self.assertEqual(interrupted_scan["progress"], 63.25)
            self.assertIn("服务重启", interrupted_scan["message"])
            self.assertEqual(store.get_record("scans", "scan-interrupted")["status"], "failed")
            self.assertEqual(store.get_record("jobs", "analysis-interrupted")["status"], "failed")
            self.assertEqual(store.get_record("jobs", "analysis-completed")["status"], "completed")
            self.assertEqual(store.get_record("jobs", "analysis-owned-by-live-process")["status"], "running")
            self.assertTrue(store.delete_record("jobs", "analysis-interrupted"))
            store.close()


if __name__ == "__main__":
    unittest.main()
