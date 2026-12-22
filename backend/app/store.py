from __future__ import annotations

import base64
import copy
import heapq
import json
import os
import re
import sqlite3
import threading
import zlib
from contextlib import contextmanager
from collections.abc import Iterable, Iterator
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


CACHE_MISS = object()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, database_path: Path | None = None) -> None:
        data_parent = (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            if os.name == "nt"
            else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        )
        default_root = Path(
            os.environ.get("MALODY_METRICS_DATA", data_parent / "MalodyVMetrics")
        )
        self.root = default_root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database_path = (database_path or self.root / "metrics.sqlite3").resolve()
        self._lock = threading.RLock()
        self._analysis_chart_cache_lock = threading.Lock()
        self._analysis_chart_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._connection = sqlite3.connect(self.database_path, timeout=30, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA busy_timeout=30000")
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute("PRAGMA cache_size=-32768")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._initialize()
        self._read_lock = threading.Lock()
        self._read_connection = self._new_read_connection(cache_size_kib=32768)

    @contextmanager
    def _read_snapshot(self, *, isolated: bool = False) -> Iterator[sqlite3.Connection]:
        if isolated:
            connection = self._new_read_connection()
            try:
                connection.execute("BEGIN")
                yield connection
            finally:
                try:
                    if connection.in_transaction:
                        connection.rollback()
                finally:
                    connection.close()
            return
        with self._read_lock:
            self._read_connection.execute("BEGIN")
            try:
                yield self._read_connection
            finally:
                self._read_connection.rollback()

    def _new_read_connection(self, cache_size_kib: int = 0) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=5,
            check_same_thread=False,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA query_only=ON")
            connection.create_function("casefold", 1, lambda value: str(value or "").casefold(), deterministic=True)
            if cache_size_kib > 0:
                connection.execute(f"PRAGMA cache_size=-{cache_size_kib}")
            return connection
        except Exception:
            connection.close()
            raise

    def _initialize(self) -> None:
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stage_cache (
                    stage TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (stage, cache_key)
                );
                CREATE TABLE IF NOT EXISTS scans (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS scans_created_at_idx
                    ON scans(created_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS scan_chart_index (
                    scan_id TEXT NOT NULL,
                    chart_hash TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    path TEXT NOT NULL,
                    path_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (scan_id, chart_hash, path_key)
                );
                CREATE INDEX IF NOT EXISTS scan_chart_hash_idx
                    ON scan_chart_index(scan_id, chart_hash, source, path_key);
                CREATE TABLE IF NOT EXISTS scan_files (
                    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scan_id TEXT NOT NULL,
                    path_key TEXT NOT NULL,
                    replay_path TEXT NOT NULL DEFAULT '',
                    replay_name TEXT NOT NULL DEFAULT '',
                    chart_path TEXT NOT NULL DEFAULT '',
                    chart_name TEXT NOT NULL DEFAULT '',
                    player_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    eligible INTEGER NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL,
                    UNIQUE(scan_id, path_key)
                );
                CREATE INDEX IF NOT EXISTS scan_files_scan_order_idx
                    ON scan_files(scan_id, row_id);
                CREATE INDEX IF NOT EXISTS scan_files_scan_eligible_idx
                    ON scan_files(scan_id, eligible, row_id);
                CREATE TABLE IF NOT EXISTS scan_items (
                    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scan_id TEXT NOT NULL,
                    player_key TEXT NOT NULL DEFAULT '',
                    chart_hash TEXT NOT NULL DEFAULT '',
                    eligible INTEGER NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS scan_items_player_idx
                    ON scan_items(scan_id, player_key, eligible, row_id);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_list_order_idx
                    ON jobs(
                        CASE
                            WHEN json_extract(payload, '$.status')
                                IN ('queued', 'running', 'scanning', 'cancelling') THEN 0
                            ELSE 1
                        END,
                        updated_at DESC,
                        id DESC
                    );
                CREATE INDEX IF NOT EXISTS jobs_analysis_id_idx
                    ON jobs(json_extract(payload, '$.analysis_id'));
                CREATE TABLE IF NOT EXISTS analyses (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS analyses_created_at_idx
                    ON analyses(created_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS analysis_trace_records (
                    storage_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    record_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    replay_sha256 TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL DEFAULT '',
                    player_name TEXT NOT NULL DEFAULT '',
                    chart_hash TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    candidate_duration_class TEXT NOT NULL DEFAULT '',
                    candidate_difficulty REAL,
                    candidate_duration_seconds REAL,
                    candidate_scorable_notes INTEGER,
                    candidate_accuracy_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (storage_id, kind, record_key)
                );
                CREATE INDEX IF NOT EXISTS analysis_trace_replay_search_idx
                    ON analysis_trace_records(storage_id, kind, replay_sha256, record_key);
                CREATE INDEX IF NOT EXISTS analysis_trace_status_idx
                    ON analysis_trace_records(storage_id, kind, status, record_key);
                CREATE TABLE IF NOT EXISTS analysis_segments (
                    storage_id TEXT NOT NULL,
                    segment_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT '',
                    dimension_id TEXT NOT NULL DEFAULT '',
                    parent_id TEXT NOT NULL DEFAULT '',
                    dimension_level TEXT NOT NULL DEFAULT '',
                    duration_class TEXT NOT NULL DEFAULT '',
                    window_ms INTEGER NOT NULL DEFAULT 0,
                    accuracy REAL NOT NULL DEFAULT 0,
                    score REAL NOT NULL DEFAULT 0,
                    difficulty REAL NOT NULL DEFAULT 0,
                    replay_name TEXT NOT NULL DEFAULT '',
                    chart_name TEXT NOT NULL DEFAULT '',
                    replay_trace_ref TEXT NOT NULL DEFAULT '',
                    selected INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (storage_id, segment_id)
                );
                CREATE INDEX IF NOT EXISTS analysis_segments_best_idx
                    ON analysis_segments(storage_id, score DESC, segment_id);
                CREATE INDEX IF NOT EXISTS analysis_segments_best_duration_window_idx
                    ON analysis_segments(
                        storage_id, duration_class, window_ms,
                        score DESC, segment_id, accuracy
                    );
                CREATE INDEX IF NOT EXISTS analysis_segments_filter_idx
                    ON analysis_segments(storage_id, scope, dimension_level, duration_class, window_ms, accuracy, score DESC);
                CREATE INDEX IF NOT EXISTS analysis_segments_best_level_window_idx
                    ON analysis_segments(storage_id, dimension_level, window_ms, score DESC, segment_id, duration_class, accuracy, scope);
                CREATE INDEX IF NOT EXISTS analysis_segments_best_level_duration_window_idx
                    ON analysis_segments(
                        storage_id, dimension_level, duration_class, window_ms,
                        score DESC, segment_id, accuracy, scope
                    );
                CREATE TABLE IF NOT EXISTS analysis_segment_imports (
                    storage_id TEXT PRIMARY KEY,
                    imported_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS analysis_segment_selections (
                    storage_id TEXT NOT NULL,
                    segment_id TEXT NOT NULL,
                    dimension_id TEXT NOT NULL DEFAULT '',
                    window_ms INTEGER NOT NULL,
                    bucket TEXT NOT NULL,
                    difficulty_rank INTEGER NOT NULL,
                    selected INTEGER NOT NULL,
                    selection_rank INTEGER,
                    weight REAL,
                    weight_fraction REAL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (storage_id, segment_id, window_ms, bucket)
                );
                CREATE INDEX IF NOT EXISTS analysis_segment_selections_rank_idx
                    ON analysis_segment_selections(
                        storage_id, dimension_id, window_ms, bucket,
                        difficulty_rank, segment_id
                    );
                CREATE TABLE IF NOT EXISTS analysis_summaries (
                    analysis_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replay_blacklist (
                    replay_sha256 TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chart_blacklist (
                    chart_hash TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            replay_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(replay_blacklist)")
            }
            if "name" not in replay_columns:
                self._connection.execute(
                    "ALTER TABLE replay_blacklist ADD COLUMN name TEXT NOT NULL DEFAULT ''"
                )
            segment_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(analysis_segments)")
            }
            if "replay_trace_ref" not in segment_columns:
                self._connection.execute(
                    "ALTER TABLE analysis_segments ADD COLUMN replay_trace_ref TEXT NOT NULL DEFAULT ''"
                )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS analysis_segments_replay_idx "
                "ON analysis_segments(storage_id, replay_trace_ref, selected)"
            )
            trace_columns = {
                row["name"] for row in self._connection.execute(
                    "PRAGMA table_info(analysis_trace_records)"
                )
            }
            candidate_column_definitions = {
                "candidate_duration_class": "TEXT NOT NULL DEFAULT ''",
                "candidate_difficulty": "REAL",
                "candidate_duration_seconds": "REAL",
                "candidate_scorable_notes": "INTEGER",
                "candidate_accuracy_json": "TEXT NOT NULL DEFAULT '{}'",
            }
            for column, definition in candidate_column_definitions.items():
                if column not in trace_columns:
                    self._connection.execute(
                        f"ALTER TABLE analysis_trace_records ADD COLUMN {column} {definition}"
                    )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS analysis_candidate_order_idx "
                "ON analysis_trace_records(storage_id, kind, candidate_duration_class, "
                "candidate_difficulty DESC, record_key ASC)"
            )

    def _invalidate_analysis_chart_cache(self, storage_ids: Iterable[str] | None = None) -> None:
        with self._analysis_chart_cache_lock:
            if storage_ids is None:
                self._analysis_chart_cache.clear()
                return
            invalid = {storage_id for storage_id in storage_ids if storage_id}
            for key in tuple(self._analysis_chart_cache):
                if key[0] in invalid:
                    self._analysis_chart_cache.pop(key, None)

    @staticmethod
    def _encode(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    @staticmethod
    def _decode(value: str | None, fallback: Any = None) -> Any:
        if value is None:
            return fallback
        return json.loads(value)

    @staticmethod
    def _analysis_trace_search_fields(payload: dict[str, Any]) -> tuple[str, str, str, str, str]:
        replay = payload.get("replay")
        replay = replay if isinstance(replay, dict) else {}

        def text_value(*keys: str) -> str:
            for source in (payload, replay):
                for key in keys:
                    value = source.get(key)
                    if isinstance(value, (str, int, float)):
                        return str(value)
            return ""

        return (
            text_value("replay_sha256", "replay_hash"),
            text_value("file_name", "replay_name", "name"),
            text_value("player_name"),
            text_value("chart_hash"),
            text_value("status"),
        )

    def _analysis_trace_record_values(
        self,
        storage_id: str,
        kind: str,
        record_key: str,
        payload: dict[str, Any],
    ) -> tuple[Any, ...]:
        if not storage_id or not kind or not record_key:
            raise ValueError("Trace storage_id, kind, and record_key must not be empty.")
        if not isinstance(payload, dict):
            raise ValueError("Analysis trace payload must be a JSON object.")
        is_candidate = kind.startswith("candidate:")
        difficulty = payload.get("difficulty") if is_candidate else None
        duration = payload.get("duration_seconds") if is_candidate else None
        scorable_notes = payload.get("scorable_notes") if is_candidate else None
        accuracy_by_window = payload.get("accuracy_by_window") if is_candidate else None
        return (
            storage_id,
            kind,
            record_key,
            self._encode(payload),
            *self._analysis_trace_search_fields(payload),
            str(payload.get("duration_class") or "") if is_candidate else "",
            float(difficulty) if isinstance(difficulty, (int, float)) and not isinstance(difficulty, bool) else None,
            float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
            int(scorable_notes) if isinstance(scorable_notes, (int, float)) and not isinstance(scorable_notes, bool) else None,
            self._encode(accuracy_by_window) if isinstance(accuracy_by_window, dict) else "{}",
        )

    @staticmethod
    def _upsert_analysis_trace_record_sql() -> str:
        return (
            "INSERT INTO analysis_trace_records("
            "storage_id, kind, record_key, payload, replay_sha256, file_name, "
            "player_name, chart_hash, status, candidate_duration_class, candidate_difficulty, "
            "candidate_duration_seconds, candidate_scorable_notes, candidate_accuracy_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(storage_id, kind, record_key) DO UPDATE SET "
            "payload=excluded.payload, replay_sha256=excluded.replay_sha256, "
            "file_name=excluded.file_name, player_name=excluded.player_name, "
            "chart_hash=excluded.chart_hash, status=excluded.status, "
            "candidate_duration_class=excluded.candidate_duration_class, "
            "candidate_difficulty=excluded.candidate_difficulty, "
            "candidate_duration_seconds=excluded.candidate_duration_seconds, "
            "candidate_scorable_notes=excluded.candidate_scorable_notes, "
            "candidate_accuracy_json=excluded.candidate_accuracy_json"
        )

    @staticmethod
    def _delete_analysis_trace_storage_locked(
        connection: sqlite3.Connection,
        storage_ids: set[str],
    ) -> int:
        ids = sorted(storage_id for storage_id in storage_ids if storage_id)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cursor = connection.execute(
            f"DELETE FROM analysis_trace_records WHERE storage_id IN ({placeholders})",
            ids,
        )
        connection.execute(
            f"DELETE FROM analysis_segments WHERE storage_id IN ({placeholders})",
            ids,
        )
        connection.execute(
            f"DELETE FROM analysis_segment_selections WHERE storage_id IN ({placeholders})",
            ids,
        )
        connection.execute(
            f"DELETE FROM analysis_segment_imports WHERE storage_id IN ({placeholders})",
            ids,
        )
        return cursor.rowcount

    @staticmethod
    def _analysis_summary_payload(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {}
        summary = payload.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        snapshot = payload.get("configuration_snapshot")
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        parameters = snapshot.get("parameters")
        parameters = parameters if isinstance(parameters, dict) else {}
        dimensions = payload.get("dimensions")
        dimensions = dimensions if isinstance(dimensions, list) else []
        source_types = snapshot.get("source_types")
        return {
            "player_name": payload.get("player_name") or "",
            "summary": {
                key: summary[key]
                for key in (
                    "coverage", "effective_seconds", "target_seconds",
                    "segment_count", "replay_count", "chart_count",
                )
                if key in summary
            },
            "source_types": (
                [source for source in source_types if isinstance(source, str)]
                if isinstance(source_types, list)
                else []
            ),
            "source_rules": (
                snapshot.get("source_rules")
                if isinstance(snapshot.get("source_rules"), dict)
                else {}
            ),
            "dimension_summary": [{
                key: dimension[key]
                for key in ("id", "label", "scope", "level", "score")
                if key in dimension
            } for dimension in dimensions if isinstance(dimension, dict)],
            "configuration": {
                "selected_fusion": snapshot.get("selected_fusion"),
                "compare_fusion": bool(snapshot.get("compare_fusion")),
                "weight_by": parameters.get("weight_by"),
                "miss_windows": (
                    parameters.get("miss_windows")
                    if isinstance(parameters.get("miss_windows"), list)
                    else []
                ),
            },
        }

    @staticmethod
    def _scan_counts_from_job(payload: Any) -> dict[str, int]:
        job = payload if isinstance(payload, dict) else {}
        workflow = job.get("workflow")
        workflow = workflow if isinstance(workflow, dict) else {}
        counts = workflow.get("counts")
        counts = counts if isinstance(counts, dict) else {}
        stages = workflow.get("stages")
        stages = stages if isinstance(stages, list) else []

        def count(key: str, *fallbacks: Any) -> int:
            for value in (job.get(key), *fallbacks):
                if isinstance(value, int) and not isinstance(value, bool):
                    return max(0, value)
            return 0

        rejected_count = count("rejected_count")
        if not rejected_count:
            rejected_count = sum(
                max(0, stage.get("rejected", 0))
                for stage in stages
                if isinstance(stage, dict)
                and isinstance(stage.get("rejected"), int)
                and not isinstance(stage.get("rejected"), bool)
            )
        if not rejected_count:
            rejected_count = count(
                "rejected_replay_count",
                counts.get("rejected_replay_count"),
            ) + count(
                "rejected_chart_count",
                counts.get("rejected_chart_count"),
            )

        return {
            "replay_count": count("replay_count", counts.get("replay_count")),
            "matched_count": count("matched_count", counts.get("matched_count")),
            "eligible_count": count("eligible_count", counts.get("eligible_count")),
            "rejected_count": rejected_count,
        }

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return self._decode(row["value"], default) if row else default

    def put_setting(self, key: str, value: Any) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, self._encode(value)),
            )

    def get_cache(self, stage: str, cache_key: str, *, isolated: bool = False) -> Any:
        if isolated:
            with self._read_snapshot(isolated=True) as connection:
                row = connection.execute(
                    "SELECT value FROM stage_cache WHERE stage = ? AND cache_key = ?",
                    (stage, cache_key),
                ).fetchone()
        else:
            with self._read_lock:
                row = self._read_connection.execute(
                    "SELECT value FROM stage_cache WHERE stage = ? AND cache_key = ?",
                    (stage, cache_key),
                ).fetchone()
        if row is None:
            return CACHE_MISS
        return self._decode_cache_value(row["value"])

    @staticmethod
    def _decode_cache_value(encoded: str) -> Any:
        if encoded.startswith("z:"):
            decoded = zlib.decompress(base64.b64decode(encoded[2:])).decode("utf-8")
            return Store._decode(decoded)
        if encoded.startswith("j:"):
            return Store._decode(encoded[2:])
        return Store._decode(encoded)

    def get_cache_many(
        self,
        stage: str,
        cache_keys: Iterable[str],
        *,
        batch_size: int = 400,
    ) -> dict[str, Any]:
        if not 1 <= batch_size <= 900:
            raise ValueError("Cache read batches must contain between 1 and 900 keys.")
        keys = tuple(dict.fromkeys(key for key in cache_keys if key))
        cached: dict[str, Any] = {}
        for offset in range(0, len(keys), batch_size):
            batch = keys[offset:offset + batch_size]
            placeholders = ",".join("?" for _ in batch)
            with self._read_lock:
                rows = self._read_connection.execute(
                    "SELECT cache_key,value FROM stage_cache "
                    f"WHERE stage=? AND cache_key IN ({placeholders})",
                    (stage, *batch),
                ).fetchall()
            cached.update({
                str(row["cache_key"]): self._decode_cache_value(row["value"])
                for row in rows
            })
        return cached

    @staticmethod
    def _encode_cache_value(value: Any) -> str:
        encoded = Store._encode(value)
        if len(encoded) > 4096:
            compressed = zlib.compress(encoded.encode("utf-8"), level=6)
            if len(compressed) + 2 < len(encoded):
                return "z:" + base64.b64encode(compressed).decode("ascii")
            return "j:" + encoded
        return "j:" + encoded

    def put_cache_records(self, records: Iterable[tuple[str, str, Any]]) -> None:
        values = (
            (stage, cache_key, self._encode_cache_value(value), utc_now())
            for stage, cache_key, value in records
        )
        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO stage_cache(stage, cache_key, value, created_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(stage, cache_key) DO UPDATE SET "
                "value = excluded.value, created_at = excluded.created_at",
                values,
            )

    def has_cache(self, stage: str, cache_key: str) -> bool:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT 1 FROM stage_cache WHERE stage=? AND cache_key=?", (stage, cache_key)
            ).fetchone()
        return row is not None

    def put_cache(self, stage: str, cache_key: str, value: Any) -> None:
        self.put_cache_records([(stage, cache_key, value)])

    def put_record(self, table: str, record_id: str, payload: Any) -> None:
        if table not in {"scans", "jobs", "analyses"}:
            raise ValueError("Unsupported record table.")
        timestamp_column = "updated_at" if table == "jobs" else "created_at"
        encoded = self._encode(payload)
        with self._lock, self._connection:
            timestamp_update = (
                ""
                if table == "scans"
                else f", {timestamp_column} = excluded.{timestamp_column}"
            )
            self._connection.execute(
                f"INSERT INTO {table}(id, payload, {timestamp_column}) VALUES(?, ?, ?) "
                f"ON CONFLICT(id) DO UPDATE SET payload = excluded.payload"
                f"{timestamp_update}",
                (record_id, encoded, utc_now()),
            )
            if table == "analyses":
                self._connection.execute(
                    "INSERT INTO analysis_summaries(analysis_id,payload) VALUES(?,?) "
                    "ON CONFLICT(analysis_id) DO UPDATE SET payload=excluded.payload",
                    (record_id, self._encode(self._analysis_summary_payload(payload))),
                )
        if table == "analyses":
            self._invalidate_analysis_chart_cache()

    def get_record(self, table: str, record_id: str) -> Any | None:
        if table not in {"scans", "jobs", "analyses"}:
            raise ValueError("Unsupported record table.")
        if table == "scans":
            return self.get_scan_metadata(record_id, include_legacy_inventory=True)
        with self._read_lock:
            row = self._read_connection.execute(
                f"SELECT payload FROM {table} WHERE id = ?",
                (record_id,),
            ).fetchone()
        return self._decode(row["payload"]) if row else None

    def get_scan_metadata(
        self,
        scan_id: str,
        *,
        include_legacy_inventory: bool = False,
    ) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT CASE WHEN "
                "EXISTS(SELECT 1 FROM scan_items WHERE scan_id=scans.id) "
                "OR EXISTS(SELECT 1 FROM scan_files WHERE scan_id=scans.id) "
                "THEN (SELECT json_group_object(entry.key, CASE "
                "WHEN entry.type IN ('array','object') THEN json(entry.value) "
                "WHEN entry.type='true' THEN json('true') "
                "WHEN entry.type='false' THEN json('false') "
                "ELSE entry.value END) FROM json_each(scans.payload) AS entry "
                "WHERE entry.key NOT IN ('files','items')) "
                "ELSE scans.payload END AS payload, "
                "EXISTS(SELECT 1 FROM scan_items WHERE scan_id=scans.id) AS has_items, "
                "EXISTS(SELECT 1 FROM scan_files WHERE scan_id=scans.id) AS has_files "
                "FROM scans WHERE id=?",
                (scan_id,),
            ).fetchone()
        if row is None:
            return None
        has_indexed_inventory = bool(row["has_items"] or row["has_files"])
        if not has_indexed_inventory:
            result = self._decode(row["payload"])
            if isinstance(result, dict):
                if not include_legacy_inventory:
                    result.pop("files", None)
                    result.pop("items", None)
                result.pop("inventory_storage_id", None)
            return result
        result = self._decode(row["payload"], {})
        if not isinstance(result, dict):
            return None
        result.setdefault("scan_id", scan_id)
        if row["has_items"]:
            result["inventory_storage_id"] = scan_id
        else:
            result.pop("inventory_storage_id", None)
        return result

    def has_scan_file_rows(self, scan_id: str) -> bool:
        with self._read_lock:
            return self._read_connection.execute(
                "SELECT 1 FROM scan_files WHERE scan_id=? LIMIT 1",
                (scan_id,),
            ).fetchone() is not None

    def get_job_progress(self, job_id: str) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT id,payload FROM jobs WHERE id=?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        payload = self._decode(row["payload"], {})
        if not isinstance(payload, dict):
            return None
        workflow = payload.get("workflow")
        if not isinstance(workflow, dict):
            workflow = {}
        return {
            "id": row["id"],
            "status": payload.get("status"),
            "progress": payload.get("progress"),
            "message": payload.get("message"),
            "error": payload.get("error"),
            "analysis_id": payload.get("analysis_id"),
            "workflow": workflow,
        }
    def clear_scan_inventory(self, scan_id: str) -> None:
        with self._lock, self._connection:
            for table in ("scan_chart_index", "scan_files", "scan_items"):
                self._connection.execute(f"DELETE FROM {table} WHERE scan_id=?", (scan_id,))

    def put_scan_chart(self, scan_id: str, chart: dict[str, Any]) -> None:
        self.put_scan_charts(scan_id, [chart])

    def put_scan_charts(self, scan_id: str, charts: Iterable[dict[str, Any]]) -> None:
        def values() -> Iterator[tuple[str, str, str, str, str, str]]:
            for chart in charts:
                chart_hash = str(chart.get("chart_hash") or "").casefold()
                path = str(chart.get("path") or "")
                if not scan_id or not chart_hash or not path:
                    raise ValueError("Scan chart records require scan_id, chart_hash, and path.")
                yield (
                    scan_id,
                    chart_hash,
                    str(chart.get("source") or ""),
                    path,
                    path.casefold(),
                    self._encode(chart),
                )

        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO scan_chart_index(scan_id,chart_hash,source,path,path_key,payload) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(scan_id,chart_hash,path_key) DO UPDATE SET "
                "source=excluded.source,path=excluded.path,payload=excluded.payload",
                values(),
            )

    def find_scan_charts(self, scan_id: str, chart_hash: str) -> list[dict[str, Any]]:
        with self._read_lock:
            rows = self._read_connection.execute(
                "SELECT payload FROM scan_chart_index WHERE scan_id=? AND chart_hash=? "
                "ORDER BY path_key",
                (scan_id, chart_hash.casefold()),
            ).fetchall()
        return [self._decode(row["payload"]) for row in rows]

    def find_first_scan_chart(
        self,
        scan_id: str,
        chart_hash: str,
        replay_source: str,
        replay_format: str,
    ) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT payload FROM scan_chart_index "
                "WHERE scan_id=? AND chart_hash=? AND ("
                "source=? OR (?='malody' AND ? IN ('mrv','mr') "
                "AND source='osu' "
                "AND json_extract(payload,'$.mode')=3 "
                "AND json_extract(payload,'$.key_count')=4)) "
                "ORDER BY path_key LIMIT 1",
                (
                    scan_id,
                    chart_hash.casefold(),
                    replay_source,
                    replay_source,
                    replay_format.casefold(),
                ),
            ).fetchone()
        return self._decode(row["payload"]) if row else None

    def get_scan_chart(self, scan_id: str, chart_hash: str, path: str) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT payload FROM scan_chart_index "
                "WHERE scan_id=? AND chart_hash=? AND path_key=?",
                (scan_id, chart_hash.casefold(), path.casefold()),
            ).fetchone()
        return self._decode(row["payload"]) if row else None

    @staticmethod
    def _scan_file_values(scan_id: str, file_view: dict[str, Any]) -> tuple[Any, ...]:
        path = str(file_view.get("replay_path") or file_view.get("chart_path") or "")
        return (
            scan_id,
            path.casefold(),
            str(file_view.get("replay_path") or ""),
            str(file_view.get("replay_name") or ""),
            str(file_view.get("chart_path") or ""),
            str(file_view.get("chart_name") or ""),
            str(file_view.get("player_name") or ""),
            str(file_view.get("status") or ""),
            str(file_view.get("reason") or ""),
            int(bool(file_view.get("eligible"))),
            Store._encode(file_view),
        )

    def put_scan_files(self, scan_id: str, file_views: Iterable[dict[str, Any]]) -> None:
        values = (self._scan_file_values(scan_id, file_view) for file_view in file_views)
        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO scan_files(scan_id,path_key,replay_path,replay_name,chart_path,chart_name,"
                "player_name,status,reason,eligible,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(scan_id,path_key) DO UPDATE SET replay_path=excluded.replay_path,"
                "replay_name=excluded.replay_name,chart_path=excluded.chart_path,"
                "chart_name=excluded.chart_name,player_name=excluded.player_name,status=excluded.status,"
                "reason=excluded.reason,eligible=excluded.eligible,payload=excluded.payload",
                values,
            )

    def list_scan_files(
        self,
        scan_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
        legacy_only: bool = False,
        newest_first: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Scan file page requires offset >= 0 and 1 <= limit <= 500.")
        conditions = ["scan_id=?"]
        parameters: list[Any] = [scan_id]
        if legacy_only:
            conditions.append("lower(replay_name) LIKE '%.mr'")
        if query.strip():
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append(
                "(replay_name LIKE ? ESCAPE '\\' OR chart_name LIKE ? ESCAPE '\\' "
                "OR player_name LIKE ? ESCAPE '\\' OR reason LIKE ? ESCAPE '\\')"
            )
            parameters.extend([f"%{escaped}%"] * 4)
        where = " AND ".join(conditions)
        with self._read_snapshot() as connection:
            total = int(connection.execute(
                f"SELECT COUNT(*) FROM scan_files WHERE {where}", parameters,
            ).fetchone()[0])
            rows = connection.execute(
                f"SELECT payload FROM scan_files WHERE {where} "
                f"ORDER BY row_id {'DESC' if newest_first else 'ASC'} LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        return [self._decode(row["payload"]) for row in rows], total

    def list_legacy_scan_files(
        self,
        scan_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
        legacy_only: bool = False,
        newest_first: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Scan file page requires offset >= 0 and 1 <= limit <= 500.")
        conditions = ["json_type(files.value)='object'"]
        parameters: list[Any] = [scan_id]
        if legacy_only:
            conditions.append("(lower(json_extract(files.value,'$.format'))='mr' "
                              "OR lower(json_extract(files.value,'$.replay_path')) LIKE '%.mr')")
        if query.strip():
            conditions.append(
                "(lower(coalesce(json_extract(files.value,'$.replay_name'),'')) LIKE ? "
                "ESCAPE '\\' OR lower(coalesce(json_extract(files.value,'$.chart_name'),'')) LIKE ? "
                "ESCAPE '\\' OR lower(coalesce(json_extract(files.value,'$.player_name'),'')) LIKE ? "
                "ESCAPE '\\' OR lower(coalesce(json_extract(files.value,'$.reason'),'')) LIKE ? ESCAPE '\\')"
            )
            escaped = query.strip().casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.extend([f"%{escaped}%"] * 4)
        where = " AND ".join(conditions)
        base_query = (
            "WITH files AS (SELECT entry.value AS value, CAST(entry.key AS INTEGER) AS sequence FROM scans "
            "JOIN json_each(scans.payload,'$.files') AS entry WHERE scans.id=?) "
        )
        with self._read_snapshot() as connection:
            total = int(connection.execute(
                base_query + f"SELECT COUNT(*) FROM files WHERE {where}", parameters,
            ).fetchone()[0])
            rows = connection.execute(
                base_query + f"SELECT value FROM files WHERE {where} "
                f"ORDER BY sequence {'DESC' if newest_first else 'ASC'} LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        return [self._decode(row["value"]) for row in rows], total

    def get_scan_file_by_replay_path(
        self,
        scan_id: str,
        replay_path: str,
    ) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT payload FROM scan_files "
                "WHERE scan_id=? AND path_key=? AND replay_path<>''",
                (scan_id, replay_path.casefold()),
            ).fetchone()
            if row is None:
                row = self._read_connection.execute(
                    "SELECT entry.value AS payload FROM scans "
                    "JOIN json_each(scans.payload,'$.files') AS entry "
                    "WHERE scans.id=? AND casefold(json_extract(entry.value,'$.replay_path'))=? "
                    "LIMIT 1",
                    (scan_id, replay_path.casefold()),
                ).fetchone()
        return self._decode(row["payload"]) if row else None

    @staticmethod
    def _scan_item_values(scan_id: str, item: dict[str, Any]) -> tuple[Any, ...]:
        return (
            scan_id,
            str(item.get("player_key") or ""),
            str(item.get("chart_hash") or ""),
            int(bool(item.get("eligible"))),
            Store._encode(item),
        )

    def put_scan_items(self, scan_id: str, items: Iterable[dict[str, Any]]) -> None:
        values = (self._scan_item_values(scan_id, item) for item in items)
        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO scan_items(scan_id,player_key,chart_hash,eligible,payload) VALUES(?,?,?,?,?)",
                values,
            )

    def count_scan_items(
        self,
        scan_id: str,
        player_keys: Iterable[str] = (),
        *,
        eligible_only: bool = True,
    ) -> tuple[int, int]:
        keys = tuple(dict.fromkeys(key for key in player_keys if key))
        conditions = ["scan_id=?"]
        parameters: list[Any] = [scan_id]
        if eligible_only:
            conditions.append("eligible=1")
        if keys:
            conditions.append("player_key IN (" + ",".join("?" for _ in keys) + ")")
            parameters.extend(keys)
        where = " AND ".join(conditions)
        with self._read_lock:
            row = self._read_connection.execute(
                f"SELECT COUNT(*) AS item_count,COUNT(DISTINCT chart_hash) AS chart_count "
                f"FROM scan_items WHERE {where}", parameters,
            ).fetchone()
        return int(row["item_count"] or 0), int(row["chart_count"] or 0)

    def count_legacy_scan_items(
        self,
        scan_id: str,
        player_keys: Iterable[str] = (),
        *,
        eligible_only: bool = True,
    ) -> tuple[int, int]:
        keys = tuple(dict.fromkeys(key for key in player_keys if key))
        conditions = ["scans.id=?"]
        parameters: list[Any] = [scan_id]
        if eligible_only:
            conditions.append("json_extract(entry.value,'$.eligible')=1")
        if keys:
            conditions.append(
                "json_extract(entry.value,'$.player_key') IN ("
                + ",".join("?" for _ in keys)
                + ")"
            )
            parameters.extend(keys)
        with self._read_snapshot(isolated=True) as connection:
            row = connection.execute(
                "SELECT COUNT(*),COUNT(DISTINCT nullif(json_extract(entry.value,'$.chart_hash'),'')) "
                "FROM scans JOIN json_each(scans.payload,'$.items') AS entry WHERE "
                + " AND ".join(conditions),
                parameters,
            ).fetchone()
        return int(row[0] or 0), int(row[1] or 0)

    def iter_legacy_scan_items(
        self,
        scan_id: str,
        player_keys: Iterable[str] = (),
        *,
        eligible_only: bool = True,
        batch_size: int = 256,
    ) -> Iterator[dict[str, Any]]:
        if not 1 <= batch_size <= 1000:
            raise ValueError("Legacy scan item batch size must be between 1 and 1000.")
        keys = tuple(dict.fromkeys(key for key in player_keys if key))
        conditions = ["scans.id=?"]
        parameters: list[Any] = [scan_id]
        if eligible_only:
            conditions.append("json_extract(entry.value,'$.eligible')=1")
        if keys:
            conditions.append(
                "json_extract(entry.value,'$.player_key') IN ("
                + ",".join("?" for _ in keys)
                + ")"
            )
            parameters.extend(keys)
        query = (
            "SELECT entry.value FROM scans "
            "JOIN json_each(scans.payload,'$.items') AS entry WHERE "
            + " AND ".join(conditions)
        )
        with self._read_snapshot(isolated=True) as connection:
            cursor = connection.execute(query, parameters)
            try:
                while rows := cursor.fetchmany(batch_size):
                    for row in rows:
                        yield self._decode(row[0])
            finally:
                cursor.close()

    def iter_scan_items(
        self,
        scan_id: str,
        player_keys: Iterable[str] = (),
        *,
        eligible_only: bool = True,
        batch_size: int = 256,
    ) -> Iterator[dict[str, Any]]:
        if not 1 <= batch_size <= 1000:
            raise ValueError("Scan item batch size must be between 1 and 1000.")
        keys = tuple(dict.fromkeys(key for key in player_keys if key))
        last_row_id = 0
        while True:
            conditions = ["scan_id=?", "row_id>?"]
            parameters: list[Any] = [scan_id, last_row_id]
            if eligible_only:
                conditions.append("eligible=1")
            if keys:
                conditions.append("player_key IN (" + ",".join("?" for _ in keys) + ")")
                parameters.extend(keys)
            with self._read_lock:
                rows = self._read_connection.execute(
                    "SELECT row_id,payload FROM scan_items WHERE " + " AND ".join(conditions) +
                    " ORDER BY row_id LIMIT ?",
                    (*parameters, batch_size),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                last_row_id = int(row["row_id"])
                yield self._decode(row["payload"])
            if len(rows) < batch_size:
                return

    def put_analysis_trace_record(
        self,
        storage_id: str,
        kind: str,
        record_key: str,
        payload: dict[str, Any],
    ) -> None:
        values = self._analysis_trace_record_values(storage_id, kind, record_key, payload)
        with self._lock, self._connection:
            self._connection.execute(self._upsert_analysis_trace_record_sql(), values)

    def put_analysis_trace_records(
        self,
        storage_id: str,
        kind: str,
        records: list[tuple[str, dict[str, Any]]],
    ) -> None:
        if not storage_id or not kind:
            raise ValueError("Trace storage_id and kind must not be empty.")
        values = (
            self._analysis_trace_record_values(storage_id, kind, record_key, payload)
            for record_key, payload in records
        )
        with self._lock, self._connection:
            self._connection.executemany(self._upsert_analysis_trace_record_sql(), values)

    def put_analysis_trace_record_groups(
        self,
        storage_id: str,
        groups: Iterable[tuple[str, Iterable[tuple[str, dict[str, Any]]]]],
    ) -> None:
        if not storage_id:
            raise ValueError("Trace storage_id and kind must not be empty.")

        def values() -> Iterator[tuple[str, str, str, str, str, str, str, str, str]]:
            for kind, records in groups:
                if not kind:
                    raise ValueError("Trace storage_id and kind must not be empty.")
                for record_key, payload in records:
                    yield self._analysis_trace_record_values(storage_id, kind, record_key, payload)

        with self._lock, self._connection:
            self._connection.executemany(self._upsert_analysis_trace_record_sql(), values())

    def get_analysis_trace_record(
        self,
        storage_id: str,
        kind: str,
        record_key: str,
        *,
        isolated: bool = False,
    ) -> dict[str, Any] | None:
        with self._read_snapshot(isolated=isolated) as connection:
            row = connection.execute(
                "SELECT payload FROM analysis_trace_records "
                "WHERE storage_id=? AND kind=? AND record_key=?",
                (storage_id, kind, record_key),
            ).fetchone()
        return self._decode(row["payload"]) if row else None

    def get_analysis_trace_records_by_keys(
        self,
        storage_id: str,
        kind: str,
        record_keys: Iterable[str],
    ) -> dict[str, dict[str, Any]]:
        keys = tuple(dict.fromkeys(record_keys))
        if len(keys) > 40:
            raise ValueError("Analysis trace batch reads are limited to 40 keys.")
        if any(not isinstance(key, str) or not key for key in keys):
            raise ValueError("Analysis trace record keys must be non-empty strings.")
        if not storage_id or not kind or not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        with self._read_lock:
            rows = self._read_connection.execute(
                "SELECT record_key,payload FROM analysis_trace_records "
                f"WHERE storage_id=? AND kind=? AND record_key IN ({placeholders})",
                (storage_id, kind, *keys),
            ).fetchall()
        records = {}
        for row in rows:
            payload = self._decode(row["payload"])
            if isinstance(payload, dict):
                records[str(row["record_key"])] = payload
        return records

    def get_analysis_replay_trace_by_sha256(
        self,
        storage_id: str,
        replay_sha256: str,
    ) -> tuple[str, dict[str, Any]] | None:
        normalized = str(replay_sha256 or "").casefold()
        if not storage_id or not normalized:
            return None
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT record_key,payload FROM analysis_trace_records "
                "WHERE storage_id=? AND kind='replay' AND replay_sha256=? "
                "ORDER BY record_key LIMIT 1",
                (storage_id, normalized),
            ).fetchone()
        if row is None:
            return None
        payload = self._decode(row["payload"])
        return (str(row["record_key"]), payload) if isinstance(payload, dict) else None

    @staticmethod
    def _candidate_duration_classes(bucket: str) -> tuple[str, ...] | None:
        if bucket == "all":
            return ("burst", "regular", "endurance")
        if bucket == "regular":
            return ("regular", "endurance")
        if bucket in {"burst", "endurance"}:
            return (bucket,)
        raise ValueError("Unknown analysis duration bucket.")

    def count_analysis_trace_candidates(
        self,
        storage_id: str,
        dimension_id: str,
        bucket: str,
        window_ms: int,
        min_accuracy: float,
    ) -> dict[str, int]:
        classes = self._candidate_duration_classes(bucket)
        kind = f"candidate:{dimension_id}"
        path = f'$."{int(window_ms)}"'
        accuracy = "json_extract(candidate_accuracy_json, ?)"
        conditions = ["storage_id=?", "kind=?"]
        parameters: list[Any] = [storage_id, kind]
        if classes is not None:
            conditions.append(
                "candidate_duration_class IN (" + ",".join("?" for _ in classes) + ")"
            )
            parameters.extend(classes)
        where = " AND ".join(conditions)
        with self._read_lock:
            row = self._read_connection.execute(
                "SELECT COUNT(*) AS candidate_count, "
                f"SUM(CASE WHEN {accuracy} IS NULL THEN 1 ELSE 0 END) AS unavailable_count, "
                f"SUM(CASE WHEN {accuracy} IS NOT NULL AND CAST({accuracy} AS REAL) < ? THEN 1 ELSE 0 END) AS below_count, "
                f"SUM(CASE WHEN {accuracy} IS NOT NULL AND CAST({accuracy} AS REAL) >= ? THEN 1 ELSE 0 END) AS eligible_count "
                f"FROM analysis_trace_records WHERE {where}",
                [path, path, path, min_accuracy, path, path, min_accuracy, *parameters],
            ).fetchone()
        return {
            "candidate_count": int(row["candidate_count"] or 0),
            "unavailable_count": int(row["unavailable_count"] or 0),
            "below_count": int(row["below_count"] or 0),
            "eligible_count": int(row["eligible_count"] or 0),
        }

    def _iter_analysis_trace_candidate_class(
        self,
        storage_id: str,
        dimension_id: str,
        duration_class: str,
        window_ms: int,
        min_accuracy: float | None,
        batch_size: int,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        kind = f"candidate:{dimension_id}"
        path = f'$."{int(window_ms)}"'
        last_difficulty: float | None = None
        last_key = ""
        while True:
            conditions = [
                "storage_id=?", "kind=?", "candidate_duration_class=?",
                "candidate_difficulty IS NOT NULL",
            ]
            parameters: list[Any] = [storage_id, kind, duration_class]
            if min_accuracy is not None:
                conditions.extend((
                    "json_extract(candidate_accuracy_json, ?) IS NOT NULL",
                    "CAST(json_extract(candidate_accuracy_json, ?) AS REAL) >= ?",
                ))
                parameters.extend((path, path, min_accuracy))
            if last_difficulty is not None:
                conditions.append("candidate_difficulty <= ?")
                parameters.append(last_difficulty)
                conditions.append(
                    "(candidate_difficulty < ? OR "
                    "(candidate_difficulty = ? AND record_key > ?))"
                )
                parameters.extend((last_difficulty, last_difficulty, last_key))
            with self._read_lock:
                rows = self._read_connection.execute(
                    "SELECT record_key, payload, candidate_difficulty "
                    "FROM analysis_trace_records WHERE " + " AND ".join(conditions) +
                    " ORDER BY candidate_difficulty DESC, record_key ASC LIMIT ?",
                    (*parameters, batch_size),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                last_difficulty = float(row["candidate_difficulty"])
                last_key = str(row["record_key"])
                yield last_key, self._decode(row["payload"])
            if len(rows) < batch_size:
                return

    def iter_analysis_trace_candidates(
        self,
        storage_id: str,
        dimension_id: str,
        bucket: str,
        window_ms: int,
        min_accuracy: float | None,
        *,
        batch_size: int = 256,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        if not 1 <= batch_size <= 512:
            raise ValueError("Candidate batches must contain between 1 and 512 rows.")
        classes = self._candidate_duration_classes(bucket)
        if classes is None:
            raise ValueError("Candidate ordering requires a concrete duration bucket.")
        streams = (
            self._iter_analysis_trace_candidate_class(
                storage_id,
                dimension_id,
                duration_class,
                window_ms,
                min_accuracy,
                batch_size,
            )
            for duration_class in classes
        )
        return heapq.merge(
            *streams,
            key=lambda entry: (-float(entry[1]["difficulty"]), entry[0]),
        )

    @staticmethod
    def _analysis_trace_filter(
        storage_id: str,
        kind: str,
        query: str,
    ) -> tuple[str, list[Any]]:
        where = "storage_id=? AND kind=?"
        parameters: list[Any] = [storage_id, kind]
        normalized_query = query.strip() if isinstance(query, str) else ""
        if normalized_query:
            escaped_query = (
                normalized_query.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            search_fields = ("replay_sha256", "file_name", "player_name", "chart_hash", "status")
            where += " AND (" + " OR ".join(
                f"{field} LIKE ? ESCAPE '\\'" for field in search_fields
            ) + ")"
            parameters.extend([f"%{escaped_query}%"] * len(search_fields))
        return where, parameters

    def list_analysis_trace_records(
        self,
        storage_id: str,
        kind: str,
        offset: int,
        limit: int,
        query: str = "",
        *,
        newest_first: bool = False,
    ) -> tuple[list[tuple[str, dict[str, Any]]], int]:
        if offset < 0 or limit < 1:
            raise ValueError("Trace pagination requires offset >= 0 and limit >= 1.")
        where, parameters = self._analysis_trace_filter(storage_id, kind, query)
        with self._read_snapshot(isolated=True) as connection:
            total = connection.execute(
                f"SELECT COUNT(*) FROM analysis_trace_records WHERE {where}",
                parameters,
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT record_key, payload FROM analysis_trace_records "
                f"WHERE {where} ORDER BY record_key {'DESC' if newest_first else 'ASC'} LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        return ([(row["record_key"], self._decode(row["payload"])) for row in rows], total)

    def list_analysis_trace_records_by_status(
        self,
        storage_id: str,
        kind: str,
        offset: int,
        limit: int,
        query: str = "",
        *,
        summary: bool = False,
    ) -> tuple[list[tuple[str, dict[str, Any]]], int, dict[str, int]]:
        if offset < 0 or limit < 1:
            raise ValueError("Trace pagination requires offset >= 0 and limit >= 1.")
        where, parameters = self._analysis_trace_filter(storage_id, kind, query)
        status_priority = ("completed", "aligned", "processing", "rejected", "excluded")

        def selected_columns() -> str:
            if not summary:
                return "record_key,payload"
            return (
                "record_key,"
                "coalesce(nullif(replay_sha256,''),json_extract(payload,'$.replay_sha256'),"
                "json_extract(payload,'$.replay.replay_sha256')) AS replay_sha256,"
                "coalesce(nullif(file_name,''),json_extract(payload,'$.file_name'),"
                "json_extract(payload,'$.replay.file_name')) AS file_name,"
                "coalesce(nullif(player_name,''),json_extract(payload,'$.player_name'),"
                "json_extract(payload,'$.replay.player_name')) AS player_name,"
                "coalesce(nullif(chart_hash,''),json_extract(payload,'$.chart_hash'),"
                "json_extract(payload,'$.replay.chart_hash')) AS chart_hash,"
                "coalesce(nullif(status,''),json_extract(payload,'$.status'),"
                "json_extract(payload,'$.replay.status')) AS status,"
                "CASE WHEN json_type(payload,'$.rejection') IS NOT NULL "
                "THEN json_extract(payload,'$.rejection') "
                "ELSE json_extract(payload,'$.replay.rejection') END AS rejection,"
                "coalesce(json_type(payload,'$.rejection'),"
                "json_type(payload,'$.replay.rejection')) AS rejection_type,"
                "CASE "
                "WHEN json_type(payload,'$.stages')='array' THEN json_extract(payload,'$.stages') "
                "WHEN json_type(payload,'$.stages')='object' THEN ("
                "SELECT json_group_array(stage.key) FROM json_each(payload,'$.stages') AS stage) "
                "WHEN json_type(payload,'$.replay.stages')='array' THEN "
                "json_extract(payload,'$.replay.stages') "
                "WHEN json_type(payload,'$.replay.stages')='object' THEN ("
                "SELECT json_group_array(stage.key) "
                "FROM json_each(payload,'$.replay.stages') AS stage) "
                "ELSE '[]' END AS stage_keys"
            )

        with self._read_snapshot(isolated=True) as connection:
            rows_by_status = connection.execute(
                "SELECT status,COUNT(*) AS status_count FROM analysis_trace_records WHERE "
                + where + " GROUP BY status",
                parameters,
            ).fetchall()
            status_counts = {
                str(row["status"] or ""): int(row["status_count"])
                for row in rows_by_status
            }
            total = sum(status_counts.values())
            rows: list[sqlite3.Row] = []
            remaining_offset = offset
            remaining_limit = limit
            for status in status_priority:
                if status not in status_counts:
                    continue
                status_count = status_counts[status]
                if remaining_offset >= status_count:
                    remaining_offset -= status_count
                    continue
                status_where = where + " AND status=?"
                page = connection.execute(
                    "SELECT " + selected_columns() + " FROM analysis_trace_records WHERE "
                    + status_where + " ORDER BY record_key LIMIT ? OFFSET ?",
                    (*parameters, status, remaining_limit, remaining_offset),
                ).fetchall()
                rows.extend(page)
                remaining_limit -= len(page)
                remaining_offset = 0
                if remaining_limit == 0:
                    break
            if remaining_limit and (unknown_count := sum(
                count for status, count in status_counts.items()
                if status not in status_priority
            )):
                if remaining_offset < unknown_count:
                    known_placeholders = ",".join("?" for _ in status_priority)
                    unknown_where = where + f" AND status NOT IN ({known_placeholders})"
                    page = connection.execute(
                        "SELECT " + selected_columns() + " FROM analysis_trace_records WHERE "
                        + unknown_where + " ORDER BY record_key LIMIT ? OFFSET ?",
                        (*parameters, *status_priority, remaining_limit, remaining_offset),
                    ).fetchall()
                    rows.extend(page)
        return (
            [
                (
                    str(row["record_key"]),
                    self._decode_trace_summary(row) if summary else self._decode(row["payload"]),
                )
                for row in rows
            ],
            total,
            status_counts,
        )

    @classmethod
    def _decode_trace_summary(cls, row: sqlite3.Row) -> dict[str, Any]:
        rejection_value = row["rejection"]
        if row["rejection_type"] in {"object", "array"} and isinstance(rejection_value, str):
            try:
                rejection = json.loads(rejection_value)
            except json.JSONDecodeError:
                rejection = rejection_value
        else:
            rejection = rejection_value
        stage_keys = cls._decode(row["stage_keys"], [])
        return {
            "replay_sha256": row["replay_sha256"],
            "file_name": row["file_name"],
            "player_name": row["player_name"],
            "chart_hash": row["chart_hash"],
            "status": row["status"],
            "rejection": rejection,
            "stages": stage_keys if isinstance(stage_keys, list) else [],
        }

    def iter_analysis_trace_records(
        self,
        storage_id: str,
        kind: str,
        *,
        batch_size: int = 256,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        if not storage_id or not kind or not 1 <= batch_size <= 512:
            raise ValueError("Trace batch reads require storage_id, kind, and batch_size between 1 and 512.")
        last_key = ""
        while True:
            with self._read_lock:
                rows = self._read_connection.execute(
                    "SELECT record_key,payload FROM analysis_trace_records "
                    "WHERE storage_id=? AND kind=? AND record_key>? "
                    "ORDER BY record_key LIMIT ?",
                    (storage_id, kind, last_key, batch_size),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                last_key = str(row["record_key"])
                payload = self._decode(row["payload"])
                if isinstance(payload, dict):
                    yield last_key, payload
            if len(rows) < batch_size:
                return

    def count_analysis_trace_statuses(
        self,
        storage_id: str,
        kind: str,
        query: str = "",
    ) -> dict[str, int]:
        where, parameters = self._analysis_trace_filter(storage_id, kind, query)
        with self._read_snapshot(isolated=True) as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS status_count "
                f"FROM analysis_trace_records WHERE {where} GROUP BY status ORDER BY status",
                parameters,
            ).fetchall()
        return {row["status"]: row["status_count"] for row in rows}

    def delete_analysis_trace_records(self, storage_id: str) -> int:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM analysis_trace_records WHERE storage_id=?",
                (storage_id,),
            )
            self._connection.execute(
                "DELETE FROM analysis_segments WHERE storage_id=?",
                (storage_id,),
            )
            self._connection.execute(
                "DELETE FROM analysis_segment_selections WHERE storage_id=?",
                (storage_id,),
            )
            self._connection.execute(
                "DELETE FROM analysis_segment_imports WHERE storage_id=?",
                (storage_id,),
            )
        self._invalidate_analysis_chart_cache([storage_id])
        return cursor.rowcount

    @staticmethod
    def _analysis_segment_values(storage_id: str, segment: dict[str, Any]) -> tuple[Any, ...]:
        return (
            storage_id,
            str(segment.get("id") or ""),
            Store._encode(segment),
            str(segment.get("scope") or ""),
            str(segment.get("dimension_id") or ""),
            str(segment.get("parent_id") or ""),
            str(segment.get("dimension_level") or ""),
            str(segment.get("duration_class") or ""),
            int(segment.get("window_ms") or 0),
            float(segment.get("accuracy") or 0),
            float(segment.get("score") or 0),
            float(segment.get("difficulty") or 0),
            str(segment.get("replay_name") or ""),
            str(segment.get("chart_name") or ""),
            str(
                segment.get("trace_replay_ref")
                or segment.get("replay_sha256")
                or segment.get("replay_id")
                or ""
            ),
            int(bool(segment.get("selected_for_budgets"))),
        )

    def put_analysis_segments(self, storage_id: str, segments: list[dict[str, Any]]) -> None:
        if not storage_id:
            raise ValueError("Segment storage_id must not be empty.")
        values = (self._analysis_segment_values(storage_id, segment) for segment in segments)
        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO analysis_segments(storage_id,segment_id,payload,scope,dimension_id,parent_id,"
                "dimension_level,duration_class,window_ms,accuracy,score,difficulty,replay_name,chart_name,replay_trace_ref,selected) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(storage_id,segment_id) DO UPDATE SET "
                "payload=excluded.payload,scope=excluded.scope,dimension_id=excluded.dimension_id,"
                "parent_id=excluded.parent_id,dimension_level=excluded.dimension_level,"
                "duration_class=excluded.duration_class,window_ms=excluded.window_ms,"
                "accuracy=excluded.accuracy,score=excluded.score,difficulty=excluded.difficulty,"
                "replay_name=excluded.replay_name,chart_name=excluded.chart_name,"
                "replay_trace_ref=excluded.replay_trace_ref,selected=excluded.selected",
                values,
            )
        self._invalidate_analysis_chart_cache([storage_id])

    @staticmethod
    def _analysis_segment_selection_values(
        storage_id: str,
        selection: dict[str, Any],
    ) -> tuple[Any, ...]:
        selected = bool(selection.get("selected"))
        payload = selection if selected else {
            key: selection.get(key)
            for key in (
                "reason",
                "cumulative_seconds_before",
                "cumulative_seconds_after",
            )
            if key in selection
        }
        return (
            storage_id,
            str(selection.get("segment_id") or ""),
            str(selection.get("dimension_id") or ""),
            int(selection.get("window_ms") or 0),
            str(selection.get("bucket") or ""),
            int(selection.get("difficulty_rank") or 0),
            int(selected),
            int(selection["selection_rank"]) if isinstance(selection.get("selection_rank"), (int, float)) else None,
            float(selection["weight"]) if isinstance(selection.get("weight"), (int, float)) else None,
            float(selection["weight_fraction"]) if isinstance(selection.get("weight_fraction"), (int, float)) else None,
            Store._encode(payload),
        )

    @staticmethod
    def _analysis_segment_selection_payload(
        selection_row: sqlite3.Row,
        segment_payload: str | dict[str, Any],
    ) -> dict[str, Any]:
        payload = Store._decode(selection_row["payload"], {})
        if payload:
            if selection_row["selected"]:
                return payload
        segment = (
            Store._decode(segment_payload, {})
            if isinstance(segment_payload, str)
            else segment_payload
        )
        accuracy = segment.get("accuracy")
        reconstructed = {
            "segment_id": selection_row["segment_id"],
            "dimension_id": selection_row["dimension_id"],
            "bucket": selection_row["bucket"],
            "window_ms": selection_row["window_ms"],
            "difficulty_rank": selection_row["difficulty_rank"],
            "selected": bool(selection_row["selected"]),
            "reason": None if selection_row["selected"] else "not_selected_by_selector",
            "difficulty": segment.get("difficulty"),
            "accuracy": float(accuracy) / 100.0 if isinstance(accuracy, (int, float)) else None,
            "individual_score": segment.get("score"),
            "duration_seconds": segment.get("duration_seconds"),
            "scorable_note_count": segment.get("scorable_note_count"),
            "selection_rank": selection_row["selection_rank"],
            "cumulative_seconds_before": None,
            "cumulative_seconds_after": None,
            "weight": selection_row["weight"],
            "weight_fraction": selection_row["weight_fraction"],
        }
        reconstructed.update(payload)
        return reconstructed

    @staticmethod
    def _upsert_analysis_segment_selection_sql() -> str:
        return (
            "INSERT INTO analysis_segment_selections(storage_id,segment_id,dimension_id,window_ms,bucket,"
            "difficulty_rank,selected,selection_rank,weight,weight_fraction,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(storage_id,segment_id,window_ms,bucket) DO UPDATE SET "
            "dimension_id=excluded.dimension_id,difficulty_rank=excluded.difficulty_rank,"
            "selected=excluded.selected,selection_rank=excluded.selection_rank,weight=excluded.weight,"
            "weight_fraction=excluded.weight_fraction,payload=excluded.payload"
        )

    def put_analysis_segment_batch(
        self,
        storage_id: str,
        segments: list[dict[str, Any]],
        selections: list[dict[str, Any]],
        *,
        recompute_selected: bool = True,
    ) -> None:
        if not storage_id:
            raise ValueError("Segment storage_id must not be empty.")
        if len(segments) > 512 or len(selections) > 512:
            raise ValueError("A segment write batch cannot exceed 512 rows.")
        segment_ids = [str(segment.get("id") or "") for segment in segments]
        segment_values = (self._analysis_segment_values(storage_id, segment) for segment in segments)
        selection_values = (
            self._analysis_segment_selection_values(storage_id, selection)
            for selection in selections
        )
        upsert_segments = (
            "INSERT INTO analysis_segments(storage_id,segment_id,payload,scope,dimension_id,parent_id,"
            "dimension_level,duration_class,window_ms,accuracy,score,difficulty,replay_name,chart_name,replay_trace_ref,selected) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(storage_id,segment_id) DO UPDATE SET "
            "payload=excluded.payload,scope=excluded.scope,dimension_id=excluded.dimension_id,"
            "parent_id=excluded.parent_id,dimension_level=excluded.dimension_level,"
            "duration_class=excluded.duration_class,window_ms=excluded.window_ms,accuracy=excluded.accuracy,"
            "score=excluded.score,difficulty=excluded.difficulty,replay_name=excluded.replay_name,"
            "chart_name=excluded.chart_name,replay_trace_ref=excluded.replay_trace_ref,"
            "selected=excluded.selected"
        )
        with self._lock, self._connection:
            self._connection.executemany(upsert_segments, segment_values)
            self._connection.executemany(
                self._upsert_analysis_segment_selection_sql(), selection_values,
            )
            if segment_ids and recompute_selected:
                placeholders = ",".join("?" for _ in segment_ids)
                self._connection.execute(
                    "UPDATE analysis_segments SET selected=CASE WHEN EXISTS ("
                    "SELECT 1 FROM analysis_segment_selections AS selection "
                    "WHERE selection.storage_id=analysis_segments.storage_id "
                    "AND selection.segment_id=analysis_segments.segment_id AND selection.selected=1"
                    ") THEN 1 ELSE 0 END WHERE storage_id=? AND segment_id IN ("
                    + placeholders + ")",
                    (storage_id, *segment_ids),
                )
        self._invalidate_analysis_chart_cache([storage_id])

    def update_analysis_selection_weight_fractions(
        self,
        storage_id: str,
        dimension_id: str,
        window_ms: int,
        bucket: str,
        total_weight: float,
    ) -> None:
        if total_weight <= 0:
            return
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE analysis_segment_selections SET weight_fraction=weight/?, "
                "payload=json_set(payload,'$.weight_fraction',weight/?) "
                "WHERE storage_id=? AND dimension_id=? AND window_ms=? AND bucket=? "
                "AND selected=1 AND weight IS NOT NULL",
                (total_weight, total_weight, storage_id, dimension_id, window_ms, bucket),
            )

    def list_analysis_segment_selections(
        self,
        storage_id: str,
        dimension_id: str,
        window_ms: int,
        bucket: str,
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> tuple[list[dict[str, Any]], int]:
        if offset < 0 or limit < 1:
            raise ValueError("Selection pagination requires offset >= 0 and limit >= 1.")
        where = "selection.storage_id=? AND selection.dimension_id=? AND selection.window_ms=? AND selection.bucket=?"
        parameters = [storage_id, dimension_id, window_ms, bucket]
        with self._read_snapshot() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM analysis_segment_selections AS selection WHERE " + where,
                parameters,
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT selection.segment_id,selection.dimension_id,selection.window_ms,selection.bucket,"
                "selection.difficulty_rank,selection.selected,selection.selection_rank,selection.weight,"
                "selection.weight_fraction,selection.payload,segment.payload AS segment_payload "
                "FROM analysis_segment_selections AS selection "
                "JOIN analysis_segments AS segment ON segment.storage_id=selection.storage_id "
                "AND segment.segment_id=selection.segment_id WHERE " + where +
                " ORDER BY selection.difficulty_rank, selection.segment_id LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        items = []
        for row in rows:
            segment = self._decode(row["segment_payload"])
            selection = self._analysis_segment_selection_payload(row, segment)
            items.append({
                **selection,
                "segment_id": segment.get("id"),
                "replay_name": segment.get("replay_name"),
                "chart_name": segment.get("chart_name"),
                "start_ms": segment.get("start_ms"),
                "end_ms": segment.get("end_ms"),
            })
        return items, int(total)

    def _attach_analysis_segment_selections(
        self,
        storage_id: str,
        segments: list[dict[str, Any]],
        *,
        isolated: bool = True,
        connection: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        if not segments:
            return segments
        ids = [str(segment.get("id") or "") for segment in segments]
        placeholders = ",".join("?" for _ in ids)
        if connection is None:
            with self._read_snapshot(isolated=isolated) as selection_connection:
                rows = selection_connection.execute(
                    "SELECT segment_id,dimension_id,window_ms,bucket,difficulty_rank,selected,"
                    "selection_rank,weight,weight_fraction,payload FROM analysis_segment_selections "
                    f"WHERE storage_id=? AND segment_id IN ({placeholders}) "
                    "ORDER BY CASE bucket WHEN 'burst' THEN 0 WHEN 'regular' THEN 1 ELSE 2 END,window_ms",
                    (storage_id, *ids),
                ).fetchall()
        else:
            rows = connection.execute(
                "SELECT segment_id,dimension_id,window_ms,bucket,difficulty_rank,selected,"
                "selection_rank,weight,weight_fraction,payload FROM analysis_segment_selections "
                f"WHERE storage_id=? AND segment_id IN ({placeholders}) "
                "ORDER BY CASE bucket WHEN 'burst' THEN 0 WHEN 'regular' THEN 1 ELSE 2 END,window_ms",
                (storage_id, *ids),
            ).fetchall()
        by_id: dict[str, list[dict[str, Any]]] = {}
        selected_by_id: dict[str, set[str]] = {}
        segment_payloads = {str(segment.get("id") or ""): segment for segment in segments}
        for row in rows:
            segment_id = str(row["segment_id"])
            by_id.setdefault(segment_id, []).append(
                self._analysis_segment_selection_payload(row, segment_payloads[segment_id])
            )
            if row["selected"]:
                selected_by_id.setdefault(segment_id, set()).add(str(row["bucket"]))
        for segment in segments:
            segment_id = str(segment.get("id") or "")
            selections = by_id.get(segment_id)
            if selections:
                segment["selection_trace"] = selections
            if segment_id in selected_by_id:
                buckets = selected_by_id[segment_id]
                segment["selected_for_budgets"] = [
                    bucket for bucket in ("burst", "regular", "endurance") if bucket in buckets
                ]
        return segments

    @staticmethod
    def _dimension_level_aliases(dimension_level: str) -> tuple[str, ...]:
        return {
            "total": ("total", "overall"),
            "overall": ("total", "overall"),
            "major": ("major", "parent"),
            "parent": ("major", "parent"),
            "sub": ("sub", "minor"),
            "minor": ("sub", "minor"),
        }.get(dimension_level, (dimension_level,))

    def list_analysis_segments(
        self,
        storage_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
        scope: str = "",
        dimension_level: str = "",
        dimension_id: str = "",
        duration_class: str = "",
        window_ms: int = 0,
        min_accuracy: float = 0,
        sort_by: str = "score",
        sort_direction: str = "desc",
        include_total: bool = True,
    ) -> tuple[list[dict[str, Any]], int | None]:
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Segment pagination requires offset >= 0 and 1 <= limit <= 500.")
        order_columns = {
            "score": "score",
            "difficulty": "difficulty",
            "accuracy": "accuracy",
            "duration_seconds": (
                "coalesce(cast(json_extract(payload,'$.duration_seconds') AS REAL),"
                "(json_extract(payload,'$.end_ms')-json_extract(payload,'$.start_ms'))/1000.0,0.0)"
            ),
            "category": "coalesce(json_extract(payload,'$.category'),'')",
            "scope": "scope",
            "window_ms": "window_ms",
        }
        if sort_by not in order_columns:
            raise ValueError("Unsupported segment sort key.")
        if sort_direction not in {"asc", "desc"}:
            raise ValueError("Segment sort direction must be 'asc' or 'desc'.")
        order_column = order_columns[sort_by]
        conditions = ["storage_id=?", "accuracy>=?"]
        parameters: list[Any] = [storage_id, min_accuracy]
        level_aliases = self._dimension_level_aliases(dimension_level) if dimension_level else ()
        level_parameter_index: int | None = None
        if scope:
            conditions.append("scope=?")
            parameters.append(scope)
        if dimension_level:
            level_parameter_index = len(parameters)
            conditions.append("dimension_level=?")
            parameters.append(level_aliases[0])
        if dimension_id:
            conditions.append("(dimension_id=? OR parent_id=?)")
            parameters.extend((dimension_id, dimension_id))
        if duration_class == "regular":
            conditions.append("duration_class IN ('regular','endurance')")
        elif duration_class:
            conditions.append("duration_class=?")
            parameters.append(duration_class)
        if window_ms:
            conditions.append("window_ms=?")
            parameters.append(window_ms)
        if query.strip():
            conditions.append(
                "(casefold(json_extract(payload,'$.category')) LIKE ? ESCAPE '\\' "
                "OR casefold(replay_name) LIKE ? ESCAPE '\\' "
                "OR casefold(chart_name) LIKE ? ESCAPE '\\' "
                "OR casefold(dimension_id) LIKE ? ESCAPE '\\')"
            )
            escaped = (
                query.strip().casefold()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            parameters.extend([f"%{escaped}%"] * 4)
        where = " AND ".join(conditions)
        parameter_groups = [parameters]
        if len(level_aliases) > 1 and level_parameter_index is not None:
            legacy_parameters = list(parameters)
            legacy_parameters[level_parameter_index] = level_aliases[1]
            parameter_groups.append(legacy_parameters)
        with self._read_snapshot(isolated=True) as connection:
            total = None
            if include_total:
                total = sum(
                    connection.execute(
                        f"SELECT COUNT(*) FROM analysis_segments WHERE {where}", group,
                    ).fetchone()[0]
                    for group in parameter_groups
                )
            direction = sort_direction.upper()
            if (
                sort_by == "score"
                and direction == "DESC"
                and duration_class == "regular"
                and window_ms
            ):
                index_name = (
                    "analysis_segments_best_level_duration_window_idx"
                    if dimension_level
                    else "analysis_segments_best_duration_window_idx"
                )
                branch_limit = offset + (limit if include_total else limit + 1)
                branches = []
                branch_parameters = []
                for group in parameter_groups:
                    for duration in ("regular", "endurance"):
                        branches.append(
                            "SELECT segment_id,sort_value FROM ("
                            "SELECT segment_id,score AS sort_value "
                            f"FROM analysis_segments INDEXED BY {index_name} "
                            f"WHERE {where} AND duration_class=? "
                            "ORDER BY score DESC,segment_id ASC LIMIT ?"
                            ")"
                        )
                        branch_parameters.extend((*group, duration, branch_limit))
                query = " UNION ALL ".join(branches)
                page_parameters = (
                    *branch_parameters,
                    limit if include_total else limit + 1,
                    offset,
                )
                query += " ORDER BY sort_value DESC,segment_id ASC LIMIT ? OFFSET ?"
            elif len(parameter_groups) > 1:
                branch_limit = offset + (limit if include_total else limit + 1)
                branch = (
                    "SELECT segment_id,sort_value FROM ("
                    f"SELECT segment_id,{order_column} AS sort_value "
                    f"FROM analysis_segments WHERE {where} "
                    f"ORDER BY {order_column} {direction}, segment_id ASC LIMIT ?"
                    ")"
                )
                query = " UNION ALL ".join(branch for _ in parameter_groups)
                branch_parameters = tuple(
                    parameter
                    for group in parameter_groups
                    for parameter in (*group, branch_limit)
                )
                page_parameters = (
                    *branch_parameters,
                    limit if include_total else limit + 1,
                    offset,
                )
                query += f" ORDER BY sort_value {direction}, segment_id ASC LIMIT ? OFFSET ?"
            else:
                query = (
                    f"SELECT segment_id, {order_column} AS sort_value "
                    f"FROM analysis_segments WHERE {where} "
                    f"ORDER BY {order_column} {direction}, segment_id ASC LIMIT ? OFFSET ?"
                )
                page_parameters = (
                    *parameter_groups[0],
                    limit if include_total else limit + 1,
                    offset,
                )
            id_rows = connection.execute(query, page_parameters).fetchall()
            page_ids = [str(row["segment_id"]) for row in id_rows]
            segments_by_id: dict[str, dict[str, Any]] = {}
            if page_ids:
                placeholders = ",".join("?" for _ in page_ids)
                payload_rows = connection.execute(
                    "SELECT segment_id,payload FROM analysis_segments "
                    f"WHERE storage_id=? AND segment_id IN ({placeholders})",
                    (storage_id, *page_ids),
                ).fetchall()
                segments_by_id = {
                    str(row["segment_id"]): self._decode(row["payload"])
                    for row in payload_rows
                }
            segments = [segments_by_id[segment_id] for segment_id in page_ids if segment_id in segments_by_id]
            self._attach_analysis_segment_selections(
                storage_id,
                segments,
                connection=connection,
            )
        return segments, total

    def get_analysis_segment_storage_ids(self, analysis_id: str) -> list[str] | None:
        with self._read_snapshot(isolated=True) as connection:
            exists = connection.execute(
                "SELECT 1 FROM analyses WHERE id=?",
                (analysis_id,),
            ).fetchone()
            if exists is None:
                return None
            jobs = connection.execute(
                "SELECT id FROM jobs INDEXED BY jobs_analysis_id_idx "
                "WHERE json_extract(payload,'$.analysis_id')=? "
                "ORDER BY updated_at DESC",
                (analysis_id,),
            ).fetchall()
            storage_ids = [str(row["id"]) for row in jobs]
            storage_ids.append(analysis_id)
            has_indexed_segments = any(
                connection.execute(
                    "SELECT 1 FROM analysis_segments WHERE storage_id=? LIMIT 1",
                    (storage_id,),
                ).fetchone() is not None
                for storage_id in storage_ids
            )
            trace = None
            if not has_indexed_segments:
                trace = connection.execute(
                    "SELECT json_extract(payload,'$.trace.storage_id') FROM analyses WHERE id=?",
                    (analysis_id,),
                ).fetchone()
        if trace is not None and isinstance(trace[0], str) and trace[0]:
            storage_ids.insert(0, trace[0])
        return list(dict.fromkeys(storage_ids))

    def has_analysis_segments(self, storage_id: str) -> bool:
        with self._read_snapshot(isolated=True) as connection:
            return connection.execute(
                "SELECT 1 FROM analysis_segments WHERE storage_id=? LIMIT 1",
                (storage_id,),
            ).fetchone() is not None

    def list_legacy_analysis_segments(
        self,
        analysis_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
        scope: str = "",
        dimension_level: str = "",
        dimension_id: str = "",
        duration_class: str = "",
        window_ms: int = 0,
        min_accuracy: float = 0,
        sort_by: str = "score",
        sort_direction: str = "desc",
    ) -> tuple[list[dict[str, Any]], bool]:
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Segment pagination requires offset >= 0 and 1 <= limit <= 500.")
        order_columns = {
            "score": "CAST(json_extract(payload,'$.score') AS REAL)",
            "difficulty": "CAST(json_extract(payload,'$.difficulty') AS REAL)",
            "accuracy": "CAST(json_extract(payload,'$.accuracy') AS REAL)",
            "duration_seconds": (
                "coalesce(CAST(json_extract(payload,'$.duration_seconds') AS REAL),"
                "(CAST(json_extract(payload,'$.end_ms') AS REAL)-"
                "CAST(json_extract(payload,'$.start_ms') AS REAL))/1000.0,0.0)"
            ),
            "category": "coalesce(json_extract(payload,'$.category'),'')",
            "scope": "coalesce(json_extract(payload,'$.scope'),'')",
            "window_ms": "CAST(json_extract(payload,'$.window_ms') AS INTEGER)",
        }
        if sort_by not in order_columns or sort_direction not in {"asc", "desc"}:
            raise ValueError("Unsupported segment sort order.")
        conditions = ["CAST(json_extract(payload,'$.accuracy') AS REAL)>=?"]
        parameters: list[Any] = [analysis_id, min_accuracy]
        level_aliases = self._dimension_level_aliases(dimension_level) if dimension_level else ()
        level_parameter_index: int | None = None
        if scope:
            conditions.append("json_extract(payload,'$.scope')=?")
            parameters.append(scope)
        if dimension_level:
            level_parameter_index = len(parameters)
            conditions.append("json_extract(payload,'$.dimension_level')=?")
            parameters.append(level_aliases[0])
        if dimension_id:
            conditions.append("(json_extract(payload,'$.dimension_id')=? "
                              "OR json_extract(payload,'$.parent_id')=?)")
            parameters.extend((dimension_id, dimension_id))
        if duration_class == "regular":
            conditions.append("json_extract(payload,'$.duration_class') IN ('regular','endurance')")
        elif duration_class:
            conditions.append("json_extract(payload,'$.duration_class')=?")
            parameters.append(duration_class)
        if window_ms:
            conditions.append("CAST(json_extract(payload,'$.window_ms') AS INTEGER)=?")
            parameters.append(window_ms)
        if query.strip():
            conditions.append(
                "(casefold(json_extract(payload,'$.category')) LIKE ? ESCAPE '\\' "
                "OR casefold(json_extract(payload,'$.replay_name')) LIKE ? ESCAPE '\\' "
                "OR casefold(json_extract(payload,'$.chart_name')) LIKE ? ESCAPE '\\' "
                "OR casefold(json_extract(payload,'$.dimension_id')) LIKE ? ESCAPE '\\')"
            )
            escaped = query.strip().casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.extend([f"%{escaped}%"] * 4)
        where = " AND ".join(conditions)
        parameter_groups = [parameters[1:]]
        if len(level_aliases) > 1 and level_parameter_index is not None:
            legacy_parameters = list(parameters[1:])
            legacy_parameters[level_parameter_index - 1] = level_aliases[1]
            parameter_groups.append(legacy_parameters)
        with self._read_snapshot(isolated=True) as connection:
            prefix = (
                "WITH segments AS ("
                "SELECT segment.value AS payload FROM analyses AS analysis, "
                "json_each(analysis.payload,'$.segments') AS segment WHERE analysis.id=?"
                ") "
            )
            branch = (
                f"SELECT payload, {order_columns[sort_by]} AS sort_value, "
                "json_extract(payload,'$.id') AS segment_id FROM segments WHERE " + where
            )
            query = prefix + " UNION ALL ".join(branch for _ in parameter_groups)
            query += (
                f" ORDER BY sort_value {sort_direction.upper()}, segment_id ASC LIMIT ? OFFSET ?"
            )
            page_parameters = (
                analysis_id,
                *(value for group in parameter_groups for value in group),
                limit + 1,
                offset,
            )
            rows = connection.execute(query, page_parameters).fetchall()
        has_more = len(rows) > limit
        return [self._decode(row["payload"]) for row in rows[:limit]], has_more

    def aggregate_analysis_chart_data(
        self,
        storage_id: str,
        *,
        analysis_id: str = "",
        scope: str = "",
        dimension_level: str = "",
        dimension_id: str = "",
        window_ms: int = 0,
        min_accuracy: float = 90.0,
    ) -> dict[str, Any]:
        if not storage_id:
            raise ValueError("Analysis chart data requires a storage_id.")
        if window_ms < 0 or not 0 <= min_accuracy <= 100:
            raise ValueError("Analysis chart data filters are out of range.")
        level_aliases = self._dimension_level_aliases(dimension_level) if dimension_level else ()
        cache_key = (
            storage_id,
            analysis_id,
            scope.upper(),
            level_aliases,
            dimension_id,
            window_ms,
            float(min_accuracy),
        )
        with self._analysis_chart_cache_lock:
            cached_result = self._analysis_chart_cache.get(cache_key)
            if cached_result is not None:
                self._analysis_chart_cache.move_to_end(cache_key)
                return copy.deepcopy(cached_result)

        filters = ["segment.storage_id=?"]
        filter_values: list[Any] = [storage_id]
        if scope:
            filters.append("upper(segment.scope)=upper(?)")
            filter_values.append(scope)
        if dimension_level:
            aliases = self._dimension_level_aliases(dimension_level)
            filters.append("segment.dimension_level IN (" + ",".join("?" for _ in aliases) + ")")
            filter_values.extend(aliases)
        if dimension_id:
            filters.append("(segment.dimension_id=? OR segment.parent_id=?)")
            filter_values.extend((dimension_id, dimension_id))
        if window_ms:
            filters.append("segment.window_ms=?")
            filter_values.append(window_ms)
        indexed_filter = " AND ".join(filters)

        legacy_filters = ["analysis.id=?"]
        legacy_values: list[Any] = [analysis_id]
        if scope:
            legacy_filters.append("upper(coalesce(json_extract(segment.value,'$.scope'),''))=upper(?)")
            legacy_values.append(scope)
        if dimension_level:
            aliases = self._dimension_level_aliases(dimension_level)
            legacy_filters.append(
                "coalesce(json_extract(segment.value,'$.dimension_level'),'') IN ("
                + ",".join("?" for _ in aliases) + ")"
            )
            legacy_values.extend(aliases)
        if dimension_id:
            legacy_filters.append("(coalesce(json_extract(segment.value,'$.dimension_id'),'')=? OR coalesce(json_extract(segment.value,'$.parent_id'),'')=?)")
            legacy_values.extend((dimension_id, dimension_id))
        if window_ms:
            legacy_filters.append("coalesce(json_extract(segment.value,'$.window_ms'),0)=?")
            legacy_values.append(window_ms)

        indexed_source = """
            SELECT
                segment.segment_id,
                segment.scope,
                segment.dimension_id,
                segment.duration_class,
                segment.accuracy,
                coalesce(
                    json_extract(segment.payload,'$.duration_seconds'),
                    (json_extract(segment.payload,'$.end_ms') - json_extract(segment.payload,'$.start_ms')) / 1000.0,
                    0.0
                ) AS duration_seconds,
                segment.difficulty,
                coalesce(nullif(segment.replay_trace_ref,''), nullif(segment.replay_name,'')) AS replay_key,
                coalesce(
                    nullif(json_extract(segment.payload,'$.chart_hash'),''),
                    nullif(segment.chart_name,'')
                ) AS chart_key,
                CASE WHEN json_type(segment.payload,'$.selected_for_budgets') IS NULL
                    AND EXISTS (
                        SELECT 1 FROM analysis_segment_selections AS selection
                        WHERE selection.storage_id=segment.storage_id
                          AND selection.segment_id=segment.segment_id
                          AND selection.window_ms=segment.window_ms
                          AND selection.selected=1
                    )
                    THEN 1 ELSE segment.selected END AS selected_any,
                CASE WHEN instr(coalesce(json_extract(segment.payload,'$.selected_for_budgets'),'[]'),'"burst"')>0
                    OR (
                        (json_type(segment.payload,'$.selected_for_budgets') IS NULL OR segment.selected=1)
                        AND EXISTS (
                            SELECT 1 FROM analysis_segment_selections AS selection
                            WHERE selection.storage_id=segment.storage_id
                              AND selection.segment_id=segment.segment_id
                              AND selection.window_ms=segment.window_ms
                              AND selection.bucket='burst'
                              AND selection.selected=1
                        )
                    )
                    THEN 1 ELSE 0 END AS selected_burst,
                CASE WHEN instr(coalesce(json_extract(segment.payload,'$.selected_for_budgets'),'[]'),'"regular"')>0
                    OR (
                        (json_type(segment.payload,'$.selected_for_budgets') IS NULL OR segment.selected=1)
                        AND EXISTS (
                            SELECT 1 FROM analysis_segment_selections AS selection
                            WHERE selection.storage_id=segment.storage_id
                              AND selection.segment_id=segment.segment_id
                              AND selection.window_ms=segment.window_ms
                              AND selection.bucket='regular'
                              AND selection.selected=1
                        )
                    )
                    THEN 1 ELSE 0 END AS selected_regular,
                CASE WHEN instr(coalesce(json_extract(segment.payload,'$.selected_for_budgets'),'[]'),'"endurance"')>0
                    OR (
                        (json_type(segment.payload,'$.selected_for_budgets') IS NULL OR segment.selected=1)
                        AND EXISTS (
                            SELECT 1 FROM analysis_segment_selections AS selection
                            WHERE selection.storage_id=segment.storage_id
                              AND selection.segment_id=segment.segment_id
                              AND selection.window_ms=segment.window_ms
                              AND selection.bucket='endurance'
                              AND selection.selected=1
                        )
                    )
                    THEN 1 ELSE 0 END AS selected_endurance
            FROM analysis_segments AS segment
            WHERE {indexed_filter}
        """.format(indexed_filter=indexed_filter)
        legacy_source = """
            SELECT
                coalesce(json_extract(segment.value,'$.id'), '') AS segment_id,
                upper(coalesce(json_extract(segment.value,'$.scope'),'')) AS scope,
                coalesce(json_extract(segment.value,'$.dimension_id'),'') AS dimension_id,
                coalesce(json_extract(segment.value,'$.duration_class'),'') AS duration_class,
                coalesce(json_extract(segment.value,'$.accuracy'),0.0) AS accuracy,
                coalesce(
                    json_extract(segment.value,'$.duration_seconds'),
                    (json_extract(segment.value,'$.end_ms') - json_extract(segment.value,'$.start_ms')) / 1000.0,
                    0.0
                ) AS duration_seconds,
                coalesce(json_extract(segment.value,'$.difficulty'),0.0) AS difficulty,
                coalesce(
                    nullif(json_extract(segment.value,'$.replay_sha256'),''),
                    nullif(json_extract(segment.value,'$.trace_replay_ref'),''),
                    nullif(json_extract(segment.value,'$.replay_id'),''),
                    nullif(json_extract(segment.value,'$.replay_name'),'')
                ) AS replay_key,
                coalesce(
                    nullif(json_extract(segment.value,'$.chart_hash'),''),
                    nullif(json_extract(segment.value,'$.chart_name'),'')
                ) AS chart_key,
                CASE WHEN EXISTS (
                    SELECT 1 FROM json_each(coalesce(json_extract(segment.value,'$.selected_for_budgets'),'[]'))
                ) THEN 1 ELSE 0 END AS selected_any,
                CASE WHEN EXISTS (
                    SELECT 1 FROM json_each(coalesce(json_extract(segment.value,'$.selected_for_budgets'),'[]'))
                    WHERE value='burst'
                ) THEN 1 ELSE 0 END AS selected_burst,
                CASE WHEN EXISTS (
                    SELECT 1 FROM json_each(coalesce(json_extract(segment.value,'$.selected_for_budgets'),'[]'))
                    WHERE value='regular'
                ) THEN 1 ELSE 0 END AS selected_regular,
                CASE WHEN EXISTS (
                    SELECT 1 FROM json_each(coalesce(json_extract(segment.value,'$.selected_for_budgets'),'[]'))
                    WHERE value='endurance'
                ) THEN 1 ELSE 0 END AS selected_endurance
            FROM analyses AS analysis, json_each(analysis.payload,'$.segments') AS segment
            WHERE {legacy_filter}
        """.format(legacy_filter=" AND ".join(legacy_filters))
        query_template = """
            WITH source AS MATERIALIZED (
                {source_query}
            ),
            filtered AS MATERIALIZED (
                SELECT *, accuracy>=? AS eligible FROM source
                WHERE duration_class IN ('burst','regular','endurance')
            ),
            candidates AS (
                SELECT * FROM filtered WHERE eligible
            ),
            duration_buckets AS MATERIALIZED (
                SELECT *, 'burst' AS chart_duration, selected_burst AS selected_for_bucket
                FROM filtered WHERE duration_class='burst'
                UNION ALL
                SELECT *, 'regular' AS chart_duration, selected_regular AS selected_for_bucket
                FROM filtered WHERE duration_class IN ('regular','endurance')
                UNION ALL
                SELECT *, 'endurance' AS chart_duration, selected_endurance AS selected_for_bucket
                FROM filtered WHERE duration_class='endurance'
            ),
            bucketed AS (
                SELECT * FROM duration_buckets WHERE eligible
            ),
            scatter AS (
                SELECT
                    scope, chart_duration,
                    CASE
                        WHEN difficulty<0 THEN -0.25
                        WHEN difficulty>=20 THEN 20.25
                        ELSE CAST(difficulty*2 AS INTEGER)*0.5+0.25
                    END AS difficulty_center,
                    CASE
                        WHEN accuracy<0 THEN 0.5
                        WHEN accuracy>=100 THEN 100.0
                        ELSE CAST(accuracy AS INTEGER)+0.5
                    END AS accuracy_center,
                    COUNT(*) AS sample_count,
                    SUM(duration_seconds) AS duration_seconds
                FROM bucketed
                GROUP BY scope, chart_duration, difficulty_center, accuracy_center
            )
            SELECT
                'summary' AS kind, '' AS duration_class, '' AS dimension_id, '' AS scope,
                NULL AS difficulty_center, NULL AS accuracy_center,
                (SELECT COUNT(*) FROM filtered) AS total_count,
                (SELECT COUNT(*) FROM candidates) AS candidate_count,
                (SELECT coalesce(SUM(selected_any),0) FROM candidates) AS selected_count,
                (SELECT COUNT(DISTINCT replay_key) FROM candidates) AS replay_count,
                (SELECT COUNT(DISTINCT chart_key) FROM candidates) AS chart_count,
                NULL AS sample_count, NULL AS weighted_accuracy, NULL AS duration_seconds
            FROM (SELECT 1)
            UNION ALL
            SELECT
                'duration', chart_duration, '', '', NULL, NULL,
                NULL, COUNT(*), SUM(CASE WHEN eligible THEN selected_for_bucket ELSE 0 END),
                COUNT(DISTINCT CASE WHEN eligible THEN replay_key END),
                COUNT(DISTINCT CASE WHEN eligible THEN chart_key END),
                SUM(CASE WHEN eligible THEN 1 ELSE 0 END), NULL, NULL
            FROM duration_buckets
            GROUP BY chart_duration
            UNION ALL
            SELECT
                'heatmap', chart_duration, dimension_id, '', NULL, NULL,
                NULL, NULL, NULL, NULL, NULL, COUNT(*),
                SUM(accuracy*duration_seconds)/NULLIF(SUM(duration_seconds),0),
                SUM(duration_seconds)
            FROM bucketed GROUP BY dimension_id, chart_duration
            UNION ALL
            SELECT
                'scatter', chart_duration, '', scope, difficulty_center, accuracy_center,
                NULL, NULL, NULL, NULL, NULL, sample_count, NULL, duration_seconds
            FROM scatter
        """
        with self._read_snapshot(isolated=True) as connection:
            has_indexed_segments = connection.execute(
                "SELECT 1 FROM analysis_segments WHERE storage_id=? LIMIT 1",
                (storage_id,),
            ).fetchone() is not None
            source_query, source_values = (
                (indexed_source, filter_values)
                if has_indexed_segments
                else (legacy_source, legacy_values)
            )
            source_parameters = tuple(source_values)
            rows = connection.execute(
                query_template.format(source_query=source_query),
                (*source_parameters, min_accuracy),
            ).fetchall()

        result: dict[str, Any] = {
            "total_count": 0,
            "candidate_count": 0,
            "replay_count": 0,
            "chart_count": 0,
            "selected_count": 0,
            "stats_by_duration": [
                {
                    "duration_class": duration_class,
                    "candidate_count": 0,
                    "sample_count": 0,
                    "selected_count": 0,
                    "replay_count": 0,
                    "chart_count": 0,
                }
                for duration_class in ("burst", "regular", "endurance")
            ],
            "heatmap": [],
            "scatter_bins": [],
        }
        stats_by_duration = {
            item["duration_class"]: item for item in result["stats_by_duration"]
        }
        for row in rows:
            if row["kind"] == "summary":
                result["total_count"] = row["total_count"] or 0
                result["candidate_count"] = row["candidate_count"] or 0
                result["selected_count"] = row["selected_count"] or 0
                result["replay_count"] = row["replay_count"] or 0
                result["chart_count"] = row["chart_count"] or 0
            elif row["kind"] == "duration":
                stats = stats_by_duration[row["duration_class"]]
                stats.update({
                    "candidate_count": row["candidate_count"] or 0,
                    "sample_count": row["sample_count"] or 0,
                    "selected_count": row["selected_count"] or 0,
                    "replay_count": row["replay_count"] or 0,
                    "chart_count": row["chart_count"] or 0,
                })
            elif row["kind"] == "heatmap":
                result["heatmap"].append({
                    "dimension_id": row["dimension_id"],
                    "duration_class": row["duration_class"],
                    "weighted_accuracy": row["weighted_accuracy"],
                    "duration_seconds": row["duration_seconds"] or 0.0,
                    "sample_count": row["sample_count"],
                })
            elif row["kind"] == "scatter":
                result["scatter_bins"].append({
                    "scope": row["scope"],
                    "duration_class": row["duration_class"],
                    "difficulty_center": row["difficulty_center"],
                    "accuracy_center": row["accuracy_center"],
                    "sample_count": row["sample_count"],
                    "duration_seconds": row["duration_seconds"] or 0.0,
                })
        result["heatmap"].sort(key=lambda item: (item["dimension_id"], item["duration_class"]))
        result["scatter_bins"].sort(key=lambda item: (
            item["scope"], item["duration_class"], item["difficulty_center"], item["accuracy_center"],
        ))
        with self._analysis_chart_cache_lock:
            self._analysis_chart_cache[cache_key] = copy.deepcopy(result)
            self._analysis_chart_cache.move_to_end(cache_key)
            while len(self._analysis_chart_cache) > 8:
                self._analysis_chart_cache.popitem(last=False)
        return result

    def get_analysis_segment(
        self,
        storage_id: str,
        segment_id: str,
        *,
        isolated: bool = False,
    ) -> dict[str, Any] | None:
        with self._read_snapshot(isolated=isolated) as connection:
            row = connection.execute(
                "SELECT payload FROM analysis_segments WHERE storage_id=? AND segment_id=?",
                (storage_id, segment_id),
            ).fetchone()
            if row is None:
                return None
            segment = self._decode(row["payload"])
            return self._attach_analysis_segment_selections(
                storage_id,
                [segment],
                connection=connection,
            )[0]

    def migrate_analysis_segments_payload(self, analysis_id: str, storage_id: str) -> int:
        with self._lock, self._connection:
            imported = self._connection.execute(
                "SELECT 1 FROM analysis_segment_imports WHERE storage_id=?",
                (storage_id,),
            ).fetchone()
            if imported is not None:
                return 0
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO analysis_segments("
                "storage_id,segment_id,payload,scope,dimension_id,parent_id,dimension_level,"
                "duration_class,window_ms,accuracy,score,difficulty,replay_name,chart_name,replay_trace_ref,selected) "
                "SELECT ?,json_extract(segment.value,'$.id'),segment.value,"
                "coalesce(json_extract(segment.value,'$.scope'),''),"
                "coalesce(json_extract(segment.value,'$.dimension_id'),''),"
                "coalesce(json_extract(segment.value,'$.parent_id'),''),"
                "coalesce(json_extract(segment.value,'$.dimension_level'),''),"
                "coalesce(json_extract(segment.value,'$.duration_class'),''),"
                "coalesce(json_extract(segment.value,'$.window_ms'),0),"
                "coalesce(json_extract(segment.value,'$.accuracy'),0),"
                "coalesce(json_extract(segment.value,'$.score'),0),"
                "coalesce(json_extract(segment.value,'$.difficulty'),0),"
                "coalesce(json_extract(segment.value,'$.replay_name'),''),"
                "coalesce(json_extract(segment.value,'$.chart_name'),''),"
                "coalesce(nullif(json_extract(segment.value,'$.trace_replay_ref'),''),"
                "nullif(json_extract(segment.value,'$.replay_sha256'),''),"
                "nullif(json_extract(segment.value,'$.replay_id'),''),''),"
                "CASE WHEN json_array_length(coalesce(json_extract(segment.value,'$.selected_for_budgets'),'[]'))>0 THEN 1 ELSE 0 END "
                "FROM analyses, json_each(analyses.payload,'$.segments') AS segment "
                "WHERE analyses.id=? AND json_type(analyses.payload,'$.segments')='array'",
                (storage_id, analysis_id),
            )
            self._connection.execute(
                "INSERT OR IGNORE INTO analysis_segment_selections("
                "storage_id,segment_id,dimension_id,window_ms,bucket,difficulty_rank,selected,"
                "selection_rank,weight,weight_fraction,payload) "
                "SELECT ?,json_extract(segment.value,'$.id'),"
                "coalesce(json_extract(segment.value,'$.dimension_id'),''),"
                "coalesce(json_extract(selection.value,'$.window_ms'),json_extract(segment.value,'$.window_ms'),0),"
                "coalesce(json_extract(selection.value,'$.bucket'),''),"
                "coalesce(json_extract(selection.value,'$.difficulty_rank'),0),"
                "CASE WHEN json_extract(selection.value,'$.selected') THEN 1 ELSE 0 END,"
                "json_extract(selection.value,'$.selection_rank'),"
                "json_extract(selection.value,'$.weight'),"
                "json_extract(selection.value,'$.weight_fraction'),selection.value "
                "FROM analyses, json_each(analyses.payload,'$.segments') AS segment, "
                "json_each(coalesce(json_extract(segment.value,'$.selection_trace'),'[]')) AS selection "
                "WHERE analyses.id=? AND json_type(analyses.payload,'$.segments')='array'",
                (storage_id, analysis_id),
            )
            self._connection.execute(
                "INSERT INTO analysis_segment_imports(storage_id,imported_at) VALUES(?,?)",
                (storage_id, utc_now()),
            )
        self._invalidate_analysis_chart_cache([storage_id])
        return cursor.rowcount

    def summarize_analysis_segments_by_replay(
        self,
        storage_id: str,
        replay_refs: Iterable[str],
        *,
        include_metadata: bool = True,
    ) -> dict[str, dict[str, Any]]:
        conditions = ["storage_id=?", "replay_trace_ref<>''"]
        parameters: list[Any] = [storage_id]
        selected_refs = tuple(dict.fromkeys(ref for ref in replay_refs if ref))
        if not selected_refs:
            return {}
        conditions.append(
            "replay_trace_ref IN (" + ",".join("?" for _ in selected_refs) + ")"
        )
        parameters.extend(selected_refs)
        metadata_columns = (
            ", MIN(replay_name) AS replay_name, MIN(chart_name) AS chart_name, "
            "MIN(json_extract(payload,'$.chart_hash')) AS chart_hash"
            if include_metadata
            else ""
        )
        with self._read_snapshot(isolated=True) as connection:
            rows = connection.execute(
                "SELECT replay_trace_ref, COUNT(*) AS segment_count, SUM(selected) AS selected_count, "
                "MIN(segment_id) AS first_segment_id" + metadata_columns + " "
                "FROM analysis_segments WHERE " + " AND ".join(conditions) + " "
                "GROUP BY replay_trace_ref",
                parameters,
            ).fetchall()
        return {
            row["replay_trace_ref"]: {
                "segment_count": row["segment_count"],
                "selected_count": row["selected_count"] or 0,
                "segment_id": row["first_segment_id"],
                **({
                    "replay_name": row["replay_name"],
                    "chart_name": row["chart_name"],
                    "chart_hash": row["chart_hash"],
                } if include_metadata else {}),
            }
            for row in rows
        }

    def list_analysis_segment_replay_summaries(
        self,
        storage_id: str,
        *,
        offset: int = 0,
        limit: int = 40,
        query: str = "",
    ) -> tuple[list[dict[str, Any]], int | None, bool]:
        if offset < 0 or not 1 <= limit <= 200:
            raise ValueError("Replay summary page requires offset >= 0 and 1 <= limit <= 200.")
        with self._read_snapshot() as connection:
            indexed_replay_refs = connection.execute(
                "SELECT 1 FROM analysis_segments "
                "WHERE storage_id=? AND replay_trace_ref<>'' LIMIT 1",
                (storage_id,),
            ).fetchone() is not None
            if indexed_replay_refs:
                conditions = ["storage_id=?", "replay_trace_ref<>''"]
                parameters: list[Any] = [storage_id]
                if query.strip():
                    escaped = (
                        query.strip().replace("\\", "\\\\")
                        .replace("%", "\\%").replace("_", "\\_")
                    )
                    pattern = f"%{escaped}%"
                    conditions.append(
                        "(replay_trace_ref LIKE ? ESCAPE '\\' "
                        "OR replay_name LIKE ? ESCAPE '\\' "
                        "OR chart_name LIKE ? ESCAPE '\\' "
                        "OR json_extract(payload,'$.chart_hash') LIKE ? ESCAPE '\\')"
                    )
                    parameters.extend([pattern] * 4)
                where = " AND ".join(conditions)
                replay_rows = connection.execute(
                    "SELECT replay_trace_ref FROM analysis_segments "
                    "INDEXED BY analysis_segments_replay_idx WHERE " + where + " "
                    "GROUP BY replay_trace_ref ORDER BY replay_trace_ref LIMIT ? OFFSET ?",
                    (*parameters, limit + 1, offset),
                ).fetchall()
                has_more = len(replay_rows) > limit
                replay_refs = tuple(row["replay_trace_ref"] for row in replay_rows[:limit])
                if not replay_refs:
                    return [], 0 if offset == 0 else None, False
                placeholders = ",".join("?" for _ in replay_refs)
                rows = connection.execute(
                    "SELECT replay_trace_ref,COUNT(*) AS segment_count,SUM(selected) AS selected_count,"
                    "MIN(segment_id) AS first_segment_id,MIN(replay_name) AS replay_name,"
                    "MIN(chart_name) AS chart_name,MIN(json_extract(payload,'$.chart_hash')) AS chart_hash "
                    "FROM analysis_segments INDEXED BY analysis_segments_replay_idx "
                    "WHERE storage_id=? AND replay_trace_ref IN (" + placeholders + ") "
                    "GROUP BY replay_trace_ref ORDER BY replay_trace_ref",
                    (storage_id, *replay_refs),
                ).fetchall()
                page = [dict(row) for row in rows]
                total = None if has_more else offset + len(page)
                return page, total, has_more
        replay_ref = (
            "coalesce(nullif(replay_trace_ref,''),"
            "nullif(json_extract(payload,'$.replay_sha256'),''),"
            "nullif(json_extract(payload,'$.replay_id'),''))"
        )
        conditions = ["storage_id=?", replay_ref + " IS NOT NULL"]
        parameters: list[Any] = [storage_id]
        if query.strip():
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            conditions.append(
                "(" + replay_ref + " LIKE ? ESCAPE '\\' OR replay_name LIKE ? ESCAPE '\\' "
                "OR chart_name LIKE ? ESCAPE '\\' OR json_extract(payload,'$.chart_hash') LIKE ? ESCAPE '\\')"
            )
            parameters.extend([pattern] * 4)
        where = " AND ".join(conditions)
        with self._read_snapshot() as connection:
            indexed = connection.execute(
                "SELECT 1 FROM analysis_segments WHERE storage_id=? LIMIT 1",
                (storage_id,),
            ).fetchone()
            if indexed is None:
                legacy_conditions = ["replay_ref IS NOT NULL"]
                legacy_parameters: list[Any] = [storage_id]
                if query.strip():
                    escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    pattern = f"%{escaped}%"
                    legacy_conditions.append(
                        "(replay_ref LIKE ? ESCAPE '\\' "
                        "OR json_extract(payload,'$.replay_name') LIKE ? ESCAPE '\\' "
                        "OR json_extract(payload,'$.chart_name') LIKE ? ESCAPE '\\' "
                        "OR json_extract(payload,'$.chart_hash') LIKE ? ESCAPE '\\')"
                    )
                    legacy_parameters.extend([pattern] * 4)
                legacy_where = " AND ".join(legacy_conditions)
                legacy_cte = (
                    "WITH segments AS MATERIALIZED ("
                    "SELECT segment.value AS payload,coalesce("
                    "nullif(json_extract(segment.value,'$.trace_replay_ref'),''),"
                    "nullif(json_extract(segment.value,'$.replay_sha256'),''),"
                    "nullif(json_extract(segment.value,'$.replay_id'),'')) AS replay_ref "
                    "FROM analyses AS analysis, json_each(analysis.payload,'$.segments') AS segment "
                    "WHERE analysis.id=? AND json_type(analysis.payload,'$.segments')='array'"
                    "), matched_refs AS MATERIALIZED ("
                    "SELECT DISTINCT replay_ref FROM segments AS segment WHERE " + legacy_where + ")"
                )
                selected_count = (
                    "CASE WHEN json_array_length(coalesce(json_extract(payload,'$.selected_for_budgets'),'[]'))>0 "
                    "THEN 1 ELSE 0 END"
                )
                page_rows = connection.execute(
                    legacy_cte + ", grouped AS ("
                    "SELECT segment.replay_ref,COUNT(*) AS segment_count,SUM(" + selected_count + ") AS selected_count,"
                    "MIN(json_extract(segment.payload,'$.id')) AS first_segment_id,"
                    "MIN(json_extract(segment.payload,'$.replay_name')) AS replay_name,"
                    "MIN(json_extract(segment.payload,'$.chart_name')) AS chart_name,"
                    "MIN(json_extract(segment.payload,'$.chart_hash')) AS chart_hash "
                    "FROM segments AS segment JOIN matched_refs AS matched USING(replay_ref) "
                    "GROUP BY segment.replay_ref) "
                    "SELECT grouped.*,COUNT(*) OVER() AS total FROM grouped "
                    "ORDER BY replay_ref LIMIT ? OFFSET ?",
                    (*legacy_parameters, limit, offset),
                ).fetchall()
                if page_rows:
                    total = int(page_rows[0]["total"])
                else:
                    total = int(connection.execute(
                        legacy_cte + " SELECT COUNT(*) FROM matched_refs",
                        legacy_parameters,
                    ).fetchone()[0])
                page = [{
                    "replay_trace_ref": row["replay_ref"],
                    "segment_count": row["segment_count"],
                    "selected_count": row["selected_count"] or 0,
                    "first_segment_id": row["first_segment_id"],
                    "replay_name": row["replay_name"],
                    "chart_name": row["chart_name"],
                    "chart_hash": row["chart_hash"],
                } for row in page_rows]
                return page, total, offset + len(page) < total
            ref_rows = connection.execute(
                "SELECT " + replay_ref + " AS replay_trace_ref FROM analysis_segments WHERE " + where +
                " GROUP BY " + replay_ref + " ORDER BY replay_trace_ref LIMIT ? OFFSET ?",
                (*parameters, limit + 1, offset),
            ).fetchall()
            has_more = len(ref_rows) > limit
            replay_refs = tuple(row["replay_trace_ref"] for row in ref_rows[:limit])
            if not replay_refs:
                return [], 0 if offset == 0 else None, False
            page_conditions = ["storage_id=?", replay_ref + " IN (" + ",".join("?" for _ in replay_refs) + ")"]
            rows = connection.execute(
                "SELECT " + replay_ref + " AS replay_trace_ref,COUNT(*) AS segment_count,SUM(selected) AS selected_count,"
                "MIN(segment_id) AS first_segment_id,MIN(replay_name) AS replay_name,"
                "MIN(chart_name) AS chart_name,MIN(json_extract(payload,'$.chart_hash')) AS chart_hash "
                "FROM analysis_segments WHERE " + " AND ".join(page_conditions) +
                " GROUP BY " + replay_ref + " ORDER BY replay_trace_ref",
                (storage_id, *replay_refs),
            ).fetchall()
        page = [dict(row) for row in rows]
        total = None if has_more else offset + len(page)
        return page, total, has_more

    def delete_record(self, table: str, record_id: str) -> bool:
        if table not in {"scans", "jobs", "analyses"}:
            raise ValueError("Unsupported record table.")
        with self._lock, self._connection:
            analysis_id = None
            if table == "jobs":
                linked_row = self._connection.execute(
                    "SELECT json_extract(payload, '$.analysis_id') AS analysis_id "
                    "FROM jobs WHERE id=?",
                    (record_id,),
                ).fetchone()
                analysis_id = linked_row["analysis_id"] if linked_row else None
            cursor = self._connection.execute(
                f"DELETE FROM {table} WHERE id = ?",
                (record_id,),
            )
            if table == "analyses":
                self._connection.execute(
                    "DELETE FROM analysis_summaries WHERE analysis_id = ?",
                    (record_id,),
                )
            if table == "scans":
                for inventory_table in ("scan_chart_index", "scan_files", "scan_items"):
                    self._connection.execute(
                        f"DELETE FROM {inventory_table} WHERE scan_id=?",
                        (record_id,),
                    )
            if cursor.rowcount > 0 and table in {"jobs", "analyses"}:
                self._delete_analysis_trace_storage_locked(
                    self._connection,
                    {record_id, analysis_id} if analysis_id else {record_id},
                )
        if cursor.rowcount > 0 and table in {"jobs", "analyses"}:
            self._invalidate_analysis_chart_cache()
        return cursor.rowcount > 0

    def delete_analysis_and_job(self, analysis_id: str) -> bool:
        with self._lock, self._connection:
            job_row = self._connection.execute(
                "SELECT id FROM jobs WHERE json_extract(payload, '$.analysis_id') = ?",
                (analysis_id,),
            ).fetchone()
            cursor = self._connection.execute(
                "DELETE FROM analyses WHERE id = ?",
                (analysis_id,),
            )
            self._connection.execute(
                "DELETE FROM analysis_summaries WHERE analysis_id = ?",
                (analysis_id,),
            )
            trace_storage_ids = {analysis_id}
            if job_row is not None:
                self._connection.execute("DELETE FROM jobs WHERE id = ?", (job_row["id"],))
                trace_storage_ids.add(job_row["id"])
            self._delete_analysis_trace_storage_locked(self._connection, trace_storage_ids)
        if cursor.rowcount > 0:
            self._invalidate_analysis_chart_cache(trace_storage_ids)
        return cursor.rowcount > 0

    @staticmethod
    def _normalize_replay_sha256(replay_sha256: str) -> str:
        normalized = replay_sha256.strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", normalized) is None:
            raise ValueError("Replay SHA-256 must contain exactly 64 hexadecimal characters.")
        return normalized

    def list_replay_blacklist(self) -> list[dict[str, Any]]:
        with self._read_lock:
            rows = self._read_connection.execute(
                "SELECT replay_sha256, name, reason, created_at, updated_at "
                "FROM replay_blacklist ORDER BY created_at, replay_sha256"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_replay_blacklist(self, replay_sha256_values: list[str]) -> dict[str, dict[str, Any]]:
        normalized = sorted({self._normalize_replay_sha256(value) for value in replay_sha256_values})
        if not normalized:
            return {}
        placeholders = ",".join("?" for _ in normalized)
        with self._read_lock:
            rows = self._read_connection.execute(
                "SELECT replay_sha256, name, reason, created_at, updated_at "
                f"FROM replay_blacklist WHERE replay_sha256 IN ({placeholders})",
                normalized,
            ).fetchall()
        return {row["replay_sha256"]: dict(row) for row in rows}

    def set_replay_blacklist(self, replay_sha256: str, reason: str, name: str = "") -> dict[str, Any]:
        normalized = self._normalize_replay_sha256(replay_sha256)
        normalized_reason = reason.strip()
        if not normalized_reason or len(normalized_reason) > 500:
            raise ValueError("Blacklist reason must contain between 1 and 500 characters.")
        timestamp = utc_now()
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO replay_blacklist(replay_sha256, name, reason, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?) ON CONFLICT(replay_sha256) DO UPDATE SET "
                "name = CASE WHEN excluded.name = '' THEN replay_blacklist.name ELSE excluded.name END, "
                "reason = excluded.reason, updated_at = excluded.updated_at",
                (normalized, name.strip(), normalized_reason, timestamp, timestamp),
            )
        return self.get_replay_blacklist([normalized])[normalized]

    def remove_replay_blacklist(self, replay_sha256: str) -> bool:
        normalized = self._normalize_replay_sha256(replay_sha256)
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM replay_blacklist WHERE replay_sha256 = ?",
                (normalized,),
            )
        return cursor.rowcount > 0

    def list_chart_blacklist(self) -> list[dict[str, Any]]:
        with self._read_lock:
            rows = self._read_connection.execute(
                "SELECT * FROM chart_blacklist ORDER BY updated_at DESC, chart_hash"
            ).fetchall()
        return [dict(row) for row in rows]

    def set_chart_blacklist(self, chart_hash: str, reason: str, name: str = "") -> dict[str, Any]:
        normalized = chart_hash.strip().lower()
        if re.fullmatch(r"(?:[0-9a-f]{32}|[0-9a-f]{64})", normalized) is None:
            raise ValueError("谱面哈希应为 32 或 64 位十六进制。")
        normalized_reason = reason.strip()
        if not normalized_reason or len(normalized_reason) > 500:
            raise ValueError("请填写 1 至 500 字的原因。")
        timestamp = utc_now()
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO chart_blacklist(chart_hash,name,reason,created_at,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(chart_hash) DO UPDATE SET "
                "name=excluded.name,reason=excluded.reason,updated_at=excluded.updated_at",
                (normalized, name.strip(), normalized_reason, timestamp, timestamp),
            )
            row = self._connection.execute(
                "SELECT * FROM chart_blacklist WHERE chart_hash=?", (normalized,)
            ).fetchone()
        return dict(row)

    def remove_chart_blacklist(self, chart_hash: str) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM chart_blacklist WHERE chart_hash=?", (chart_hash.strip().lower(),)
            )
        return cursor.rowcount > 0

    def get_analysis_metadata(
        self,
        analysis_id: str,
        *,
        isolated: bool = False,
    ) -> dict[str, Any] | None:
        with self._read_snapshot(isolated=isolated) as connection:
            row = connection.execute(
                "SELECT json_extract(payload,'$.trace.storage_id'), "
                "json_remove(payload,'$.segments','$.trace') FROM analyses WHERE id=?",
                (analysis_id,),
            ).fetchone()
        if row is None:
            return None
        result = self._decode(row[1])
        result["segments"] = []
        if row[0]:
            result["trace"] = {"storage_id": row[0]}
        return result

    def get_analysis_flow_metadata(
        self,
        analysis_id: str,
    ) -> dict[str, Any] | None:
        """Read only the fields required by the historical flow index."""
        with self._read_snapshot(isolated=True) as connection:
            row = connection.execute(
                "SELECT json_extract(payload,'$.trace.storage_id') AS trace_storage_id, "
                "json_extract(payload,'$.workflow') AS workflow, "
                "json_extract(payload,'$.summary') AS summary, "
                "json_extract(payload,'$.exclusions') AS exclusions "
                "FROM analyses WHERE id=?",
                (analysis_id,),
            ).fetchone()
        if row is None:
            return None
        result = {
            "workflow": self._decode(row["workflow"]),
            "summary": self._decode(row["summary"]),
            "exclusions": self._decode(row["exclusions"]),
        }
        trace_storage_id = row["trace_storage_id"]
        if trace_storage_id:
            result["trace"] = {"storage_id": trace_storage_id}
        return result

    def get_analysis_public(self, analysis_id: str) -> dict[str, Any] | None:
        result = self.get_analysis_metadata(analysis_id, isolated=True)
        if result is None:
            return None
        result.pop("trace", None)
        return result

    def list_job_summaries(
        self,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Job list limit must be between 1 and 100.")
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= 9_223_372_036_854_775_807
        ):
            raise ValueError("Job list offset must be a non-negative SQLite integer.")

        with self._read_snapshot(isolated=True) as connection:
            total = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            rows = connection.execute(
                """
                SELECT
                    j.id,
                    j.updated_at,
                    json_object(
                        'id', j.id,
                        'task_type', coalesce(
                            json_extract(j.payload, '$.task_type'),
                            CASE WHEN EXISTS(SELECT 1 FROM scans AS s WHERE s.id=j.id)
                                THEN 'scan' ELSE 'analysis' END
                        ),
                        'scan_id', json_extract(j.payload, '$.scan_id'),
                        'player_name', json_extract(j.payload, '$.player_name'),
                        'status', json_extract(j.payload, '$.status'),
                        'progress', json_extract(j.payload, '$.progress'),
                        'message', json_extract(j.payload, '$.message'),
                        'analysis_id', json_extract(j.payload, '$.analysis_id'),
                        'replay_count', json_extract(j.payload, '$.replay_count'),
                        'chart_count', json_extract(j.payload, '$.chart_count'),
                        'matched_count', json_extract(j.payload, '$.matched_count'),
                        'eligible_count', json_extract(j.payload, '$.eligible_count'),
                        'rejected_count', json_extract(j.payload, '$.rejected_count'),
                        'rejected_replay_count', json_extract(j.payload, '$.rejected_replay_count'),
                        'rejected_chart_count', json_extract(j.payload, '$.rejected_chart_count'),
                        'created_at', coalesce(json_extract(j.payload, '$.created_at'), j.updated_at),
                        'updated_at', j.updated_at,
                        'workflow', json_object(
                            'schema_version', json_extract(j.payload, '$.workflow.schema_version'),
                            'status', json_extract(j.payload, '$.workflow.status'),
                            'current_stage', json_extract(j.payload, '$.workflow.current_stage'),
                            'current_item', json_object(
                                'file_name', json_extract(j.payload, '$.workflow.current_item.file_name'),
                                'player_name', json_extract(j.payload, '$.workflow.current_item.player_name'),
                                'status', json_extract(j.payload, '$.workflow.current_item.status'),
                                'stage', json_extract(j.payload, '$.workflow.current_item.stage'),
                                'rejection', json(coalesce(
                                    json_extract(j.payload, '$.workflow.current_item.rejection'),
                                    'null'
                                ))
                            ),
                            'stages', json(coalesce((
                                SELECT json_group_array(json_object(
                                    'stage', json_extract(stage.value, '$.stage'),
                                    'label', json_extract(stage.value, '$.label'),
                                    'status', json_extract(stage.value, '$.status'),
                                    'unit', json_extract(stage.value, '$.unit'),
                                    'processed', json_extract(stage.value, '$.processed'),
                                    'total', json_extract(stage.value, '$.total'),
                                    'rejected', json_extract(stage.value, '$.rejected'),
                                    'rejection_reasons', json(coalesce(
                                        json_extract(stage.value, '$.rejection_reasons'),
                                        '{}'
                                    ))
                                ))
                                FROM json_each(j.payload, '$.workflow.stages') AS stage
                            ), '[]'))
                        )
                    ) AS summary_payload,
                    EXISTS(SELECT 1 FROM scans AS s WHERE s.id = j.id) AS is_scan
                FROM jobs AS j
                ORDER BY
                    CASE
                        WHEN json_extract(j.payload, '$.status')
                            IN ('queued', 'running', 'scanning', 'cancelling') THEN 0
                        ELSE 1
                    END,
                    j.updated_at DESC,
                    j.id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            job = self._decode(row["summary_payload"], {})
            job = job if isinstance(job, dict) else {}
            item = {
                **job,
                "id": job.get("id", row["id"]),
                "task_type": job.get(
                    "task_type",
                    "scan" if row["is_scan"] else "analysis",
                ),
                "created_at": job.get("created_at", row["updated_at"]),
                "updated_at": job.get("updated_at", row["updated_at"]),
            }
            if row["is_scan"]:
                item.update(self._scan_counts_from_job(job))
            items.append(item)
        return items, total

    def has_active_analysis_for_scan(self, scan_id: str) -> bool:
        with self._read_snapshot() as connection:
            rows = connection.execute(
                """
                SELECT payload
                FROM jobs
                WHERE json_extract(payload, '$.scan_id') = ?
                """,
                (scan_id,),
            ).fetchall()
        return any(
            str(self._decode(row["payload"], {}).get("status", "")).lower()
            not in {"completed", "complete", "failed", "failure", "error", "cancelled", "canceled"}
            for row in rows
        )

    def mark_interrupted_jobs(self, current_pid: int | None = None) -> int:
        active_statuses = {"queued", "running", "scanning", "cancelling"}
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, payload FROM jobs"
            ).fetchall()
        interrupted: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            job = self._decode(row["payload"], {})
            if not isinstance(job, dict) or str(job.get("status", "")).lower() not in active_statuses:
                continue
            owner_pid = job.get("owner_pid")
            if (
                isinstance(owner_pid, int)
                and not isinstance(owner_pid, bool)
                and current_pid is not None
                and owner_pid == current_pid
            ):
                continue
            if isinstance(owner_pid, int) and not isinstance(owner_pid, bool):
                try:
                    os.kill(owner_pid, 0)
                except PermissionError:
                    continue
                except OSError:
                    pass
                else:
                    continue
            job.update({
                "status": "failed",
                "message": "服务重启时任务中断，可删除记录后重新发起。",
                "error": "任务因服务重启而中断。",
                "updated_at": utc_now(),
            })
            interrupted.append((row["id"], job))

        with self._lock, self._connection:
            for job_id, job in interrupted:
                self._connection.execute(
                    "UPDATE jobs SET payload = ?, updated_at = ? WHERE id = ?",
                    (self._encode(job), job["updated_at"], job_id),
                )
                scan_row = self._connection.execute(
                    "SELECT payload FROM scans WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if scan_row is not None:
                    scan = self._decode(scan_row["payload"], {})
                    if isinstance(scan, dict):
                        scan.update({
                            "status": "failed",
                            "message": job["message"],
                            "error": job["error"],
                        })
                        self._connection.execute(
                            "UPDATE scans SET payload = ? WHERE id = ?",
                            (self._encode(scan), job_id),
                        )
        return len(interrupted)

    def list_scan_summaries(
        self,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Scan list limit must be between 1 and 100.")
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= 9_223_372_036_854_775_807
        ):
            raise ValueError("Scan list offset must be a non-negative SQLite integer.")

        with self._read_snapshot(isolated=True) as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM scans"
            ).fetchone()[0]
            rows = connection.execute(
                """
                SELECT
                    s.id,
                    s.created_at,
                    json_extract(j.payload,'$.status') AS job_status,
                    json_extract(j.payload,'$.progress') AS job_progress,
                    json_extract(j.payload,'$.message') AS job_message,
                    json_extract(s.payload,'$.status') AS legacy_status,
                    json_extract(s.payload,'$.progress') AS legacy_progress,
                    json_extract(s.payload,'$.message') AS legacy_message,
                    coalesce(json_extract(j.payload,'$.replay_count'),
                        json_extract(s.payload,'$.replay_count'),0) AS replay_count,
                    coalesce(json_extract(j.payload,'$.matched_count'),
                        json_extract(s.payload,'$.matched_count'),0) AS matched_count,
                    coalesce(json_extract(j.payload,'$.eligible_count'),
                        json_extract(s.payload,'$.eligible_count'),0) AS eligible_count,
                    coalesce(json_extract(j.payload,'$.rejected_count'),
                        json_extract(s.payload,'$.rejected_count'),0) AS rejected_count
                FROM scans AS s
                LEFT JOIN jobs AS j ON j.id = s.id
                ORDER BY s.created_at DESC, s.id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()

        summaries: list[dict[str, Any]] = []
        for row in rows:
            summaries.append({
                "scan_id": row["id"],
                "status": row["job_status"] or row["legacy_status"] or "",
                "progress": (
                    row["job_progress"]
                    if row["job_progress"] is not None
                    else row["legacy_progress"] or 0
                ),
                "message": row["job_message"] or row["legacy_message"] or "",
                "created_at": row["created_at"],
                **{
                    key: max(0, int(row[key] or 0))
                    for key in ("replay_count", "matched_count", "eligible_count", "rejected_count")
                },
            })
        return summaries, total

    def list_analysis_summaries(
        self,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Analysis list limit must be between 1 and 100.")
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= 9_223_372_036_854_775_807
        ):
            raise ValueError("Analysis list offset must be a non-negative SQLite integer.")

        with self._read_snapshot(isolated=True) as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM analyses"
            ).fetchone()[0]
            rows = connection.execute(
                """
                SELECT
                    a.id AS analysis_id,
                    a.created_at,
                    s.payload IS NULL AS summary_missing,
                    CASE WHEN s.payload IS NOT NULL THEN s.payload ELSE json_object(
                        'player_name', coalesce(
                            json_extract(a.payload,'$.player_name'),
                            json_extract(j.payload,'$.player_name'),
                            ''
                        ),
                        'summary', json_object(
                            'coverage', json_extract(a.payload,'$.summary.coverage'),
                            'effective_seconds', json_extract(a.payload,'$.summary.effective_seconds'),
                            'target_seconds', json_extract(a.payload,'$.summary.target_seconds'),
                            'segment_count', json_extract(a.payload,'$.summary.segment_count'),
                            'replay_count', coalesce(
                                json_extract(a.payload,'$.summary.replay_count'),
                                json_extract(j.payload,'$.replay_count')
                            ),
                            'chart_count', coalesce(
                                json_extract(a.payload,'$.summary.chart_count'),
                                json_extract(j.payload,'$.chart_count')
                            )
                        ),
                        'source_types', json(coalesce(
                            json_extract(a.payload,'$.configuration_snapshot.source_types'),
                            '[]'
                        )),
                        'source_rules', json(coalesce(
                            json_extract(a.payload,'$.configuration_snapshot.source_rules'),
                            '{}'
                        )),
                        'dimension_summary', json(coalesce((
                            SELECT json_group_array(json_object(
                                'id', json_extract(dimension.value,'$.id'),
                                'label', json_extract(dimension.value,'$.label'),
                                'scope', json_extract(dimension.value,'$.scope'),
                                'level', json_extract(dimension.value,'$.level'),
                                'score', json_extract(dimension.value,'$.score')
                            ))
                            FROM json_each(a.payload,'$.dimensions') AS dimension
                        ), '[]')),
                        'configuration', json_object(
                            'selected_fusion', json_extract(a.payload,'$.configuration_snapshot.selected_fusion'),
                            'compare_fusion', json(
                                CASE WHEN json_extract(a.payload,'$.configuration_snapshot.compare_fusion')
                                    THEN 'true' ELSE 'false' END
                            ),
                            'weight_by', json_extract(a.payload,'$.configuration_snapshot.parameters.weight_by'),
                            'miss_windows', json(coalesce(
                                json_extract(a.payload,'$.configuration_snapshot.parameters.miss_windows'),
                                '[]'
                            ))
                        )
                    ) END AS summary_payload
                FROM analyses AS a
                LEFT JOIN analysis_summaries AS s ON s.analysis_id = a.id
                LEFT JOIN jobs AS j
                    ON j.id = (
                        SELECT matched.id
                        FROM jobs AS matched INDEXED BY jobs_analysis_id_idx
                        WHERE json_extract(matched.payload, '$.analysis_id') = a.id
                        ORDER BY matched.updated_at DESC, matched.id DESC
                        LIMIT 1
                    )
                ORDER BY a.created_at DESC, a.id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()

        summaries: list[dict[str, Any]] = []
        summaries_to_backfill: list[tuple[str, str]] = []
        for row in rows:
            payload = self._decode(row["summary_payload"], {})
            payload = payload if isinstance(payload, dict) else {}
            if row["summary_missing"]:
                summaries_to_backfill.append((
                    str(row["analysis_id"]),
                    self._encode(payload),
                ))
            configuration = payload.get("configuration")
            configuration = configuration if isinstance(configuration, dict) else {}
            source_types = payload.get("source_types")
            source_rules = payload.get("source_rules")
            summary = payload.get("summary")
            summaries.append({
                "analysis_id": row["analysis_id"],
                "player_name": payload.get("player_name") or "",
                "created_at": row["created_at"],
                "summary": summary if isinstance(summary, dict) else {},
                "source_types": (
                    [source for source in source_types if isinstance(source, str)]
                    if isinstance(source_types, list)
                    else []
                ),
                "source_rules": source_rules if isinstance(source_rules, dict) else {},
                "dimension_summary": payload.get("dimension_summary", []),
                "configuration": configuration,
            })
        if summaries_to_backfill:
            with self._lock, self._connection:
                self._connection.executemany(
                    "INSERT OR IGNORE INTO analysis_summaries(analysis_id,payload) VALUES(?,?)",
                    summaries_to_backfill,
                )
        return summaries, total

    def close(self) -> None:
        with self._read_lock:
            self._read_connection.close()
        with self._lock:
            self._connection.close()
