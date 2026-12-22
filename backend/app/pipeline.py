from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import sqlite3
import subprocess
import tempfile
import time
import copy
from collections import Counter, OrderedDict, defaultdict
from functools import lru_cache
from itertools import chain, islice
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from backend.app.adapters.malody import parse_mc_chart, parse_mc_chart_archive
from backend.app.adapters.osu import parse_osr, parse_osu_chart, render_osu_chart
from backend.app.adapters.osu_stable import (
    OSU_STABLE_ALIGNMENT_RULE_VERSION,
    align_osu_stable_replay,
)
from backend.app.algorithms import (
    TimeInterval,
    baka_accuracy,
    classify_duration,
    difficulty_accuracy_score,
    merge_intervals,
    segment_note_runs,
    summarize_coverage,
    weighted_fusion,
)
from backend.app.alignment import (
    MALODY_ALIGNMENT_RULE_VERSION,
    ReplayAlignmentError,
    align_malody_legacy_replay,
    align_malody_key_replay,
)
from backend.app.malody_mods import (
    MALODY_MOD_TRANSFORM_VERSION,
    malody_mod_transform_cache_identity,
    prepare_malody_mod_chart,
)
from backend.app.malody_speed import (
    MALODY_PLAYBACK_TIME_TRANSFORM_ID,
    MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
    malody_playback_rate,
    scale_malody_chart_timeline,
)
from backend.app.baka_toolkit import (
    BakaToolkit,
    _score_observation_windows_without_event_payload,
    _score_observations_without_event_payload,
)
from backend.app.fingerprints import (
    content_fingerprint_with_revision,
    refresh_trusted_fingerprint_after_parse_miss,
    verify_file_revision,
)
from backend.formats import parse_replay, parse_replay_dict
from backend.app.modules import ALGORITHM_PROTOCOL_VERSION, module_fingerprint
from backend.app.module_runtime import (
    _FILE_CONTENT_SHA256_VERIFIED,
    parser_cache_key,
    resolve_stage_module,
)
from backend.app.node_worker import (
    NodeWorkerInitializationError,
    NodeWorkerRequestError,
)
from backend.app.scanner import _exclusion_reason, _legacy_confirmation_error, _parser_payload, _player_key
from backend.app.store import CACHE_MISS, Store
from backend.app.joined_trace import joined_components
from backend.app.live_activity import activity_snapshot
from backend.app.exclusion_policy import (
    ChartPolicyExclusion,
    exclusion_settings,
    filter_chart_blacklist,
    read_chart_tags,
    vibro_labels,
)


RC_FAMILIES = ("Stream", "Chordstream", "Jacks")
LN_FAMILIES = ("Coordination", "Density", "Wildcard")
PROGRESS_PERSIST_INTERVAL_SECONDS = 1.0
TRACE_SNAPSHOT_INTERVAL_SECONDS = 0.5
ANALYSIS_CACHE_FLUSH_REPLAY_INTERVAL = 8
MISS_WINDOWS_DEFAULT = (50, 100, 200)
FUSION_IDS = {"weighted-mean", "recompute-joined"}
MAX_REPLAY_REJECTION_DETAILS = 8
_NO_PRECOMPUTED_ACCURACY = object()
MAX_REJECTION_FILENAME_LENGTH = 120
MAX_REJECTION_REASON_LENGTH = 240
RESUMABLE_CACHE_PHASES = {
    "chart_parse": "chart_parse",
    "replay_parse": "replay_parse",
    "alignment": "alignment",
    "classifier": "classification",
    "fragment": "segmentation",
    "accuracy": "accuracy",
    "difficulty": "difficulty",
}


class _ResumeCacheStore:
    def __init__(
        self,
        store: Store,
        reused_phases: set[str],
        on_cache_miss: Callable[[str], None],
    ) -> None:
        self._store = store
        self._reused_phases = reused_phases
        self._on_cache_miss = on_cache_miss
        self.cache_misses: set[str] = set()
        self.cache_read_failures: set[tuple[str, str]] = set()
        self._fallback_directory: tempfile.TemporaryDirectory[str] | None = None
        self._fallback_connection: sqlite3.Connection | None = None

    def _ensure_fallback_connection(self) -> sqlite3.Connection:
        if self._fallback_connection is None:
            self._fallback_directory = tempfile.TemporaryDirectory(
                prefix="malody-resume-cache-",
                dir=self._store.database_path.parent,
            )
            cache_path = Path(self._fallback_directory.name) / "fallback.sqlite3"
            self._fallback_connection = sqlite3.connect(cache_path)
            self._fallback_connection.execute("PRAGMA journal_mode=OFF")
            self._fallback_connection.execute("PRAGMA synchronous=OFF")
            self._fallback_connection.execute(
                "CREATE TABLE cache (stage TEXT NOT NULL, cache_key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(stage, cache_key))"
            )
        return self._fallback_connection

    def _fallback_get(self, stage: str, cache_key: str) -> Any:
        if self._fallback_connection is None:
            return CACHE_MISS
        row = self._fallback_connection.execute(
            "SELECT value FROM cache WHERE stage = ? AND cache_key = ?",
            (stage, cache_key),
        ).fetchone()
        return Store._decode(row[0]) if row is not None else CACHE_MISS

    def _fallback_put(self, stage: str, cache_key: str, value: Any) -> None:
        self._fallback_put_records([(stage, cache_key, value)])

    def _fallback_put_records(self, records: list[tuple[str, str, Any]]) -> None:
        connection = self._ensure_fallback_connection()
        with connection:
            connection.executemany(
                "INSERT INTO cache(stage, cache_key, value) VALUES(?, ?, ?) "
                "ON CONFLICT(stage, cache_key) DO UPDATE SET value=excluded.value",
                ((stage, cache_key, Store._encode(value)) for stage, cache_key, value in records),
            )

    def get_cache(self, stage: str, cache_key: str) -> Any:
        identity = (stage, cache_key)
        if identity in self.cache_read_failures:
            return self._fallback_get(stage, cache_key)
        try:
            value = self._store.get_cache(stage, cache_key)
        except sqlite3.OperationalError as error:
            if not self._is_io_error(error):
                raise
            try:
                value = self._store.get_cache(stage, cache_key)
            except sqlite3.OperationalError as retry_error:
                if not self._is_io_error(retry_error):
                    raise
                self.cache_read_failures.add(identity)
                value = self._fallback_get(stage, cache_key)
        phase = RESUMABLE_CACHE_PHASES.get(stage)
        if value is CACHE_MISS and phase in self._reused_phases:
            self.cache_misses.add(phase)
            self._on_cache_miss(phase)
        return value

    def get_cache_many(self, stage: str, cache_keys: list[str]) -> dict[str, Any]:
        keys = list(dict.fromkeys(key for key in cache_keys if key))
        cached: dict[str, Any] = {}
        fallback_keys = [key for key in keys if (stage, key) in self.cache_read_failures]
        store_keys = [key for key in keys if (stage, key) not in self.cache_read_failures]
        if store_keys:
            try:
                cached.update(self._store.get_cache_many(stage, store_keys))
            except sqlite3.OperationalError as error:
                if not self._is_io_error(error):
                    raise
                try:
                    cached.update(self._store.get_cache_many(stage, store_keys))
                except sqlite3.OperationalError as retry_error:
                    if not self._is_io_error(retry_error):
                        raise
                    self.cache_read_failures.update((stage, key) for key in store_keys)
                    fallback_keys.extend(store_keys)
        for key in fallback_keys:
            value = self._fallback_get(stage, key)
            if value is not CACHE_MISS:
                cached[key] = value
        phase = RESUMABLE_CACHE_PHASES.get(stage)
        if phase in self._reused_phases:
            misses = [key for key in keys if key not in cached]
            if misses:
                self.cache_misses.add(phase)
                self._on_cache_miss(phase)
        return cached

    def put_cache(self, stage: str, cache_key: str, value: Any) -> None:
        self.put_cache_records([(stage, cache_key, value)])

    def put_cache_records(self, records: list[tuple[str, str, Any]]) -> None:
        fallback_records: list[tuple[str, str, Any]] = []
        store_records: list[tuple[str, str, Any]] = []
        for record in records:
            identity = (record[0], record[1])
            if identity in self.cache_read_failures:
                fallback_records.append(record)
            else:
                store_records.append(record)
        if store_records:
            try:
                self._store.put_cache_records(store_records)
            except sqlite3.OperationalError as error:
                if not self._is_io_error(error):
                    raise
                self.cache_read_failures.update((stage, key) for stage, key, _ in store_records)
                fallback_records.extend(store_records)
        if fallback_records:
            self._fallback_put_records(fallback_records)

    def has_cache(self, stage: str, cache_key: str) -> bool:
        identity = (stage, cache_key)
        if identity in self.cache_read_failures:
            return self._fallback_get(stage, cache_key) is not CACHE_MISS
        try:
            return self._store.has_cache(stage, cache_key)
        except sqlite3.OperationalError as error:
            if not self._is_io_error(error):
                raise
            try:
                return self._store.has_cache(stage, cache_key)
            except sqlite3.OperationalError as retry_error:
                if not self._is_io_error(retry_error):
                    raise
                self.cache_read_failures.add(identity)
                return self._fallback_get(stage, cache_key) is not CACHE_MISS

    def close(self) -> None:
        if self._fallback_connection is not None:
            self._fallback_connection.close()
            self._fallback_connection = None
        if self._fallback_directory is not None:
            self._fallback_directory.cleanup()
            self._fallback_directory = None

    def __del__(self) -> None:
        try:
            self.close()
        except (OSError, sqlite3.Error):
            pass

    @staticmethod
    def _is_io_error(error: sqlite3.OperationalError) -> bool:
        code = getattr(error, "sqlite_errorcode", None)
        return (
            isinstance(code, int)
            and code & 0xFF == sqlite3.SQLITE_IOERR
        ) or "disk i/o error" in str(error).casefold()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


class _AnalysisTraceMap:
    RECENT_VALUE_LIMIT = 32

    def __init__(self, store: Store, storage_id: str, kind: str) -> None:
        self._store = store
        self._storage_id = storage_id
        self._kind = kind
        self._current_key: str | None = None
        self._current_value: dict[str, Any] | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._recent: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def get(self, key: Any, default: Any = None) -> Any:
        normalized_key = str(key) if key is not None else ""
        if normalized_key in self._pending:
            value = self._pending[normalized_key]
            self._current_key = normalized_key
            self._current_value = value
            return value
        if normalized_key == self._current_key:
            return self._current_value
        value = self._recent.get(normalized_key)
        if value is not None:
            self._recent.move_to_end(normalized_key)
            self._current_key = normalized_key
            self._current_value = value
            return value
        value = self._store.get_analysis_trace_record(
            self._storage_id,
            self._kind,
            normalized_key,
        )
        if value is None:
            return default
        self._current_key = normalized_key
        self._current_value = value
        self._recent[normalized_key] = value
        if len(self._recent) > self.RECENT_VALUE_LIMIT:
            self._recent.popitem(last=False)
        return value

    def set_current(self, key: Any, value: dict[str, Any]) -> None:
        normalized_key = str(key)
        self._current_key = normalized_key
        self._current_value = value
        self._recent[normalized_key] = value
        self._recent.move_to_end(normalized_key)
        if len(self._recent) > self.RECENT_VALUE_LIMIT:
            self._recent.popitem(last=False)

    def __getitem__(self, key: Any) -> dict[str, Any]:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key: Any, value: dict[str, Any]) -> None:
        normalized_key = str(key)
        self.set_current(normalized_key, value)
        self._pending[normalized_key] = value
        if len(self._pending) >= 256:
            self.flush()

    def flush(self) -> None:
        if not self._pending:
            return
        self._store.put_analysis_trace_records(
            self._storage_id,
            self._kind,
            list(self._pending.items()),
        )
        self._pending.clear()

    def setdefault(self, key: Any, default: dict[str, Any]) -> dict[str, Any]:
        value = self.get(key)
        if value is not None:
            return value
        self.set_current(key, default)
        return default

    def __del__(self) -> None:
        try:
            self.flush()
        except (OSError, sqlite3.Error):
            pass


class _AnalysisTraceWriteBatch:
    def __init__(self, store: Store, storage_id: str, batch_size: int = 1024) -> None:
        self._store = store
        self._storage_id = storage_id
        self._batch_size = batch_size
        self._pending: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        self._pending_count = 0

    def append(self, groups: Iterable[tuple[str, Iterable[tuple[str, dict[str, Any]]]]]) -> None:
        for kind, records in groups:
            pending = self._pending[kind]
            for record in records:
                pending.append(record)
                self._pending_count += 1
                if self._pending_count >= self._batch_size:
                    self.flush()
                    pending = self._pending[kind]

    def flush(self) -> None:
        if not self._pending_count:
            return
        self._store.put_analysis_trace_record_groups(
            self._storage_id,
            ((kind, records) for kind, records in self._pending.items()),
        )
        self._pending.clear()
        self._pending_count = 0


class _AnalysisCacheBatch:
    def __init__(self, store: Store, batch_size: int = 1024) -> None:
        self._store = store
        self._batch_size = batch_size
        self._pending: dict[tuple[str, str], Any] = {}

    def get_cache(self, stage: str, cache_key: str) -> Any:
        identity = (stage, cache_key)
        if identity in self._pending:
            return self._pending[identity]
        return self._store.get_cache(stage, cache_key)

    def get_cache_many(self, stage: str, cache_keys: list[str]) -> dict[str, Any]:
        keys = list(dict.fromkeys(key for key in cache_keys if key))
        cached = {
            key: self._pending[(stage, key)]
            for key in keys
            if (stage, key) in self._pending
        }
        remaining = [key for key in keys if key not in cached]
        if not remaining:
            return cached
        get_many = getattr(self._store, "get_cache_many", None)
        if callable(get_many):
            cached.update(get_many(stage, remaining))
            return cached
        for key in remaining:
            value = self._store.get_cache(stage, key)
            if value is not CACHE_MISS:
                cached[key] = value
        return cached

    def has_cache(self, stage: str, cache_key: str) -> bool:
        value = self.get_cache(stage, cache_key)
        return value is not CACHE_MISS

    def put_cache(self, stage: str, cache_key: str, value: Any) -> None:
        self._pending[(stage, cache_key)] = value
        if len(self._pending) >= self._batch_size:
            self.flush()

    def flush(self) -> None:
        if not self._pending:
            return
        records = [
            (stage, cache_key, value)
            for (stage, cache_key), value in self._pending.items()
        ]
        put_records = getattr(self._store, "put_cache_records", None)
        if callable(put_records):
            put_records(records)
        else:
            for stage, cache_key, value in records:
                self._store.put_cache(stage, cache_key, value)
        self._pending.clear()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


class _ChunkedCachePrefetch:
    def __init__(
        self,
        store: Any,
        stage: str,
        entries: Iterable[tuple[Any, str]],
        batch_size: int = 256,
    ) -> None:
        self._store = store
        self._stage = stage
        self._entries = iter((identity, key) for identity, key in entries if key)
        self._batch_size = batch_size
        self._cache_keys: dict[Any, str] = {}
        self._values: dict[str, Any] = {}
        self._exhausted = False

    def get_cache_key(self, identity: Any) -> str:
        while identity not in self._cache_keys and not self._exhausted:
            batch = list(islice(self._entries, self._batch_size))
            if not batch:
                self._exhausted = True
                break
            self._cache_keys = {entry_identity: key for entry_identity, key in batch}
            keys = [key for _, key in batch]
            self._values = self._store.get_cache_many(self._stage, keys)
            for key in keys:
                self._values.setdefault(key, CACHE_MISS)
        try:
            return self._cache_keys[identity]
        except KeyError:
            raise KeyError(identity) from None

    def __contains__(self, cache_key: object) -> bool:
        return isinstance(cache_key, str) and cache_key in self._values

    def __getitem__(self, cache_key: str) -> Any:
        if cache_key not in self._values:
            raise KeyError(cache_key)
        return self._values[cache_key]

    def __setitem__(self, cache_key: str, value: Any) -> None:
        self._values[cache_key] = value


class _DiskBackedSequence:
    def __init__(self, directory: Path, prefix: str) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(prefix=prefix, dir=directory)
        database_path = Path(self._temporary_directory.name) / "queue.sqlite3"
        self._connection = sqlite3.connect(database_path)
        self._connection.execute("PRAGMA journal_mode=OFF")
        self._connection.execute("PRAGMA synchronous=OFF")
        self._connection.execute("PRAGMA cache_size=-2048")
        self._connection.execute("CREATE TABLE queue (payload TEXT NOT NULL)")
        self._length = 0
        self._pending = 0
        self._closed = False

    def append(self, value: dict[str, Any]) -> None:
        self._connection.execute(
            "INSERT INTO queue(payload) VALUES(?)",
            (Store._encode(value),),
        )
        self._length += 1
        self._pending += 1
        if self._pending >= 256:
            self._connection.commit()
            self._pending = 0

    def __len__(self) -> int:
        return self._length

    def __bool__(self) -> bool:
        return self._length > 0

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self._connection.commit()
        cursor = self._connection.execute("SELECT payload FROM queue ORDER BY rowid")
        try:
            while rows := cursor.fetchmany(32):
                for row in rows:
                    yield Store._decode(row[0])
        finally:
            cursor.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        connection = self._connection
        temporary_directory = self._temporary_directory
        try:
            connection.close()
        finally:
            temporary_directory.cleanup()

    def __del__(self) -> None:
        try:
            self.close()
        except (OSError, sqlite3.Error):
            pass


def _summarize_aligned_replays(alignment_results: Iterable[dict[str, Any]]) -> dict[str, Any]:
    sources: dict[str, dict[str, Any]] = {}
    source_types: set[str] = set()
    playback_rates: Counter[float] = Counter()
    malody_replay_count = 0
    non_1x_replay_count = 0
    manually_attributed_legacy_replays = []
    aligned_replay_count = 0

    for aligned_item in alignment_results:
        aligned_replay_count += 1
        item = aligned_item["item"]
        source = item.get("source")
        if source:
            source = str(source)
            source_types.add(source)
            metadata = sources.setdefault(source, {
                "alignment_module": aligned_item["alignment_module"],
                "client_versions": set(),
                "legacy_miss_window_rules": set(),
                "game_versions": set(),
            })
            if source == "malody":
                client_version = item.get("client_version")
                if isinstance(client_version, int) and not isinstance(client_version, bool):
                    metadata["client_versions"].add(client_version)
                legacy_rule = (item.get("legacy_confirmation") or {}).get("miss_window_rule")
                if legacy_rule:
                    metadata["legacy_miss_window_rules"].add(str(legacy_rule))
                playback_rate = float(aligned_item.get("playback_rate", 1.0))
                malody_replay_count += 1
                non_1x_replay_count += int(playback_rate != 1.0)
                playback_rates[playback_rate] += 1
            elif source == "osu":
                game_version = item.get("game_version")
                if isinstance(game_version, int) and not isinstance(game_version, bool):
                    metadata["game_versions"].add(game_version)
        if item.get("format") == "mr" and item.get("identity_source") == "manual":
            manually_attributed_legacy_replays.append({
                "replay_sha256": item.get("replay_hash"),
                "player_key": item.get("player_key"),
                "player_name": item.get("player_name"),
                "user_id": item.get("user_id"),
                "confirmation": item.get("legacy_confirmation"),
            })

    return {
        "aligned_replay_count": aligned_replay_count,
        "source_types": sorted(source_types),
        "sources": sources,
        "malody_replay_count": malody_replay_count,
        "non_1x_replay_count": non_1x_replay_count,
        "playback_rates": dict(playback_rates),
        "manually_attributed_legacy_replays": manually_attributed_legacy_replays,
    }


class _AnalysisTraceCandidates:
    def __init__(self, store: Store, storage_id: str, kind: str) -> None:
        self._store = store
        self._storage_id = storage_id
        self._kind = kind

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return (
            record
            for _, record in self._store.iter_analysis_trace_records(
                self._storage_id,
                self._kind,
                batch_size=256,
            )
        )


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _bounded_rejection_text(value: Any, maximum_length: int) -> str:
    normalized = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(value)).strip()
    if len(normalized) <= maximum_length:
        return normalized
    return normalized[: max(0, maximum_length - 1)].rstrip() + "…"


def _optional_finite_number(value: Any, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} 模块返回了无效布尔值。")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} 模块必须返回有限数值或 null。") from error
    if not math.isfinite(result):
        raise ValueError(f"{label} 模块返回了非有限数值。")
    return result


def _validate_custom_module_parameters(schema: Any, supplied: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        schema = {}
    if supplied is None:
        supplied = {}
    if not isinstance(supplied, dict):
        raise ValueError("自定义模块参数必须是对象。")
    unknown = set(supplied) - set(schema)
    if unknown:
        raise ValueError(f"自定义模块包含未声明参数：{', '.join(sorted(unknown))}")
    result: dict[str, Any] = {}
    for name, raw_spec in schema.items():
        if not isinstance(name, str) or not name:
            raise ValueError("自定义模块参数名称无效。")
        spec = raw_spec if isinstance(raw_spec, dict) else {"default": raw_spec}
        value = supplied.get(name, spec.get("default"))
        if value is None:
            continue
        parameter_type = str(spec.get("type", "string")).casefold()
        if parameter_type in {"number", "integer"}:
            if isinstance(value, bool):
                raise ValueError(f"模块参数 {name} 必须是数值。")
            numeric = _optional_finite_number(value, name)
            if numeric is None:
                continue
            if parameter_type == "integer" and not numeric.is_integer():
                raise ValueError(f"模块参数 {name} 必须是整数。")
            minimum = spec.get("min")
            maximum = spec.get("max")
            if minimum is not None and numeric < float(minimum):
                raise ValueError(f"模块参数 {name} 小于允许的最小值。")
            if maximum is not None and numeric > float(maximum):
                raise ValueError(f"模块参数 {name} 超过允许的最大值。")
            value = int(numeric) if parameter_type == "integer" else numeric
        elif parameter_type == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"模块参数 {name} 必须为布尔值。")
        elif parameter_type == "choice":
            options = spec.get("values")
            if not isinstance(options, list) or not any(
                type(value) is type(option) and value == option
                for option in options
            ):
                raise ValueError(f"模块参数 {name} 不在允许的选项中。")
        elif parameter_type == "string":
            if not isinstance(value, str):
                raise ValueError(f"模块参数 {name} 必须为文本。")
            maximum_length = int(spec.get("max_length", 4096))
            if len(value) > maximum_length:
                raise ValueError(f"模块参数 {name} 超出允许长度。")
        else:
            raise ValueError(f"模块参数 {name} 使用未支持类型：{parameter_type}")
        result[name] = value
    return result


def _parser_parameter_maps_match(
    requested: dict[str, Any],
    scanned: dict[str, Any],
) -> bool:
    if requested.keys() != scanned.keys():
        return False
    for name, value in requested.items():
        if type(value) is not type(scanned[name]) or value != scanned[name]:
            return False
    return True


def _source_digest(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in paths:
        if not path.is_file():
            continue
        digest.update(str(path.resolve()).encode("utf-8"))
        with path.open("rb") as source:
            while block := source.read(1024 * 1024):
                digest.update(block)
    return digest.hexdigest()


def _stage_cache_key(
    stage: str,
    inputs: dict[str, Any],
    module: dict[str, Any],
    parameters: dict[str, Any],
    source_path: Path | None = None,
) -> str:
    return _digest({
        "stage": stage,
        "data_format": "canonical-1",
        "inputs": inputs,
        "module": module_fingerprint(module, source_path),
        "parameters": parameters,
    })


def _transformed_chart_fingerprint(
    parsed_chart_fingerprint: str,
    transform: dict[str, Any],
) -> str:
    return _digest({
        "parsed_chart": parsed_chart_fingerprint,
        "transform": transform,
        "mod_transform_version": MALODY_MOD_TRANSFORM_VERSION,
    })


def _complete_chart_transform_payload(
    chart: dict[str, Any],
    cached_transform: dict[str, Any],
) -> dict[str, Any]:
    complete = {**chart, **cached_transform}
    if "osu_text" not in cached_transform or not isinstance(cached_transform["osu_text"], str):
        if isinstance(complete.get("playback_time_transform"), dict):
            rendered_notes = complete.get("notes", [])
            timing_points = complete.get("timing_points")
        elif (
            str(complete.get("source", "")).casefold() == "malody"
            or isinstance(complete.get("malody_mod_transform"), dict)
        ):
            origin_ms = float(complete.get("classifier_origin_ms", 0.0))
            rendered_notes = [
                {
                    **note,
                    "start_ms": float(note["start_ms"]) - origin_ms,
                    "end_ms": float(note.get("end_ms", note["start_ms"])) - origin_ms,
                }
                for note in complete.get("notes", [])
            ]
            timing_points = [
                {**point, "offset_ms": float(point["offset_ms"]) - origin_ms}
                for point in complete.get("timing_points", [])
            ]
        elif isinstance(complete.get("osu_text"), str) and complete["osu_text"]:
            return complete
        else:
            rendered_notes = complete.get("notes", [])
            timing_points = complete.get("timing_points")
        complete["osu_text"] = render_osu_chart(
            rendered_notes,
            float(complete.get("overall_difficulty", 8.0)),
            timing_points=timing_points,
        )
    return complete


def _chart_transform_cache_value(chart: dict[str, Any]) -> dict[str, Any]:
    return {
        key: chart.get(key)
        for key in (
            "notes", "source", "format", "mode", "key_count",
            "classifier_origin_ms", "timing_points", "main_bpm",
            "overall_difficulty", "osu_text", "malody_mod_transform", "playback_time_transform",
        )
    }


def _load_chart_transform(
    store: Store,
    cache_key: str,
    base_chart: dict[str, Any],
) -> dict[str, Any] | Any:
    cached = store.get_cache("chart_transform", cache_key)
    if not isinstance(cached, dict):
        return cached
    complete = _complete_chart_transform_payload(base_chart, cached)
    if not isinstance(cached.get("osu_text"), str) or not cached["osu_text"]:
        store.put_cache("chart_transform", cache_key, _chart_transform_cache_value(complete))
    return complete


def _cached_malody_mod_chart(
    chart: dict[str, Any],
    parsed_chart_fingerprint: str,
    replay: dict[str, Any],
    cache: OrderedDict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    identity = malody_mod_transform_cache_identity(replay)
    if identity is None:
        return prepare_malody_mod_chart(chart, replay)
    cache_key = _digest({
        "parsed_chart": parsed_chart_fingerprint,
        "transform": identity,
    })
    cached = cache.get(cache_key) if cache is not None else None
    if isinstance(cached, dict):
        cache.move_to_end(cache_key)
        return {**chart, **copy.deepcopy(cached)}

    transformed = prepare_malody_mod_chart(chart, replay)
    metadata = transformed.get("malody_mod_transform")
    if cache is not None and isinstance(metadata, dict):
        cache[cache_key] = copy.deepcopy({
            "notes": transformed["notes"],
            "timing_points": transformed["timing_points"],
            "classifier_origin_ms": transformed["classifier_origin_ms"],
            "osu_text": transformed["osu_text"],
            "malody_mod_transform": metadata,
        })
        cache.move_to_end(cache_key)
        while len(cache) > 2:
            cache.popitem(last=False)
    return transformed


def _cached_stage(
    store: Store,
    stage: str,
    inputs: dict[str, Any],
    module: dict[str, Any],
    parameters: dict[str, Any],
    compute: Callable[[], Any],
    source_path: Path | None = None,
) -> tuple[Any, str]:
    key = _stage_cache_key(stage, inputs, module, parameters, source_path)
    cached = store.get_cache(stage, key)
    if cached is not CACHE_MISS:
        return cached, key
    value = compute()
    store.put_cache(stage, key, value)
    return value, key


def _cached_alignment_stage(
    store: Store,
    inputs: dict[str, Any],
    module: dict[str, Any],
    parameters: dict[str, Any],
    compute: Callable[[], Any],
    source_path: Path | None,
    validate_source: Callable[[], None] | None = None,
    skip_cached_validation: bool = False,
) -> tuple[Any, str, bool]:
    if validate_source is not None and not skip_cached_validation:
        validate_source()
    key = _stage_cache_key("alignment", inputs, module, parameters, source_path)
    cached = store.get_cache("alignment", key)
    if cached is not CACHE_MISS:
        if validate_source is not None and not skip_cached_validation:
            validate_source()
        return cached, key, True
    if validate_source is not None and skip_cached_validation:
        validate_source()
    result = compute()
    store.put_cache("alignment", key, result)
    if validate_source is not None:
        validate_source()
    return result, key, False


class _ChartParseLRU:
    def __init__(
        self,
        max_notes: int = 60_000,
        max_entries: int = 256,
    ) -> None:
        self._max_notes = max_notes
        self._max_entries = max_entries
        self._note_count = 0
        self._entries: OrderedDict[str, tuple[dict[str, Any], int]] = OrderedDict()

    def get(self, cache_key: str) -> dict[str, Any] | None:
        entry = self._entries.get(cache_key)
        if entry is None:
            return None
        self._entries.move_to_end(cache_key)
        return entry[0]

    def put(self, cache_key: str, chart: Any) -> None:
        if not isinstance(chart, dict):
            return
        notes = chart.get("notes")
        if not isinstance(notes, list):
            return
        note_count = len(notes)
        if note_count > self._max_notes:
            return
        if any(not isinstance(note, dict) for note in notes):
            return

        cached_chart = dict(chart)
        cached_chart.pop("raw_text", None)
        cached_chart.pop("path", None)
        previous = self._entries.pop(cache_key, None)
        if previous is not None:
            self._note_count -= previous[1]
        self._entries[cache_key] = (cached_chart, note_count)
        self._note_count += note_count
        while (
            self._note_count > self._max_notes
            or len(self._entries) > self._max_entries
        ):
            _, (_, removed_note_count) = self._entries.popitem(last=False)
            self._note_count -= removed_note_count


def _load_chart(
    store: Store,
    chart_path: Path,
    parser_module: dict[str, Any] | None = None,
    chart_parse_cache: _ChartParseLRU | None = None,
) -> tuple[dict[str, Any], str, str]:
    chart_path = chart_path.resolve(strict=True)
    input_fingerprint, revision, trusted_cache_hit = content_fingerprint_with_revision(
        store, chart_path, path_is_resolved=True,
    )
    if parser_module is not None:
        suffix = chart_path.suffix.casefold().lstrip(".")
        payload = {
            "path": str(chart_path),
            "format": suffix,
            "file_sha256": input_fingerprint,
            "source": "malody" if suffix in {"mc", "mc_"} else "osu",
        }
        key = parser_cache_key(parser_module, payload)
        use_memory_cache = parser_module.get("builtin") is True and chart_parse_cache is not None
        chart = chart_parse_cache.get(key) if use_memory_cache else None
        memory_cache_hit = chart is not None
        if chart is None:
            chart = store.get_cache("chart_parse", key)
        if chart is CACHE_MISS and trusted_cache_hit:
            input_fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
                store, chart_path, input_fingerprint, revision, trusted_cache_hit,
            )
            payload["file_sha256"] = input_fingerprint
            key = parser_cache_key(parser_module, payload)
            chart = chart_parse_cache.get(key) if use_memory_cache else None
            memory_cache_hit = chart is not None
            if chart is None:
                chart = store.get_cache("chart_parse", key)
        if chart is CACHE_MISS:
            if parser_module.get("builtin") is True:
                payload = _parser_payload(
                    chart_path,
                    None,
                    input_fingerprint,
                    include_content=False,
                )
            else:
                content = chart_path.read_bytes()
                payload = _parser_payload(
                    chart_path,
                    content,
                    input_fingerprint,
                )
            chart = parser_module["run"](
                payload,
                _verified_content_token=_FILE_CONTENT_SHA256_VERIFIED,
            )
            verify_file_revision(chart_path, revision, force=True)
            cache_chart = dict(chart)
            cache_chart.pop("raw_text", None)
            cache_chart.pop("path", None)
            store.put_cache("chart_parse", key, cache_chart)
        if use_memory_cache and not memory_cache_hit:
            chart_parse_cache.put(key, chart)
        return {
            **chart,
            "path": str(chart_path),
            "file_fingerprint": input_fingerprint,
        }, input_fingerprint, key

    module = {
        "id": "malody-mc" if chart_path.suffix.casefold() in {".mc", ".mc_"} else "osu-osu",
        "version": "canonical-chart-1.0.0",
    }
    parameters = {"format": "canonical-1"}

    def compute() -> dict[str, Any]:
        if chart_path.suffix.casefold() == ".mc_":
            return parse_mc_chart_archive(chart_path, include_file_fingerprint=False)
        if chart_path.suffix.casefold() == ".mc":
            return parse_mc_chart(chart_path, include_file_fingerprint=False)
        return parse_osu_chart(chart_path, include_file_fingerprint=False)

    source_path = Path(__file__).resolve().parent / "adapters" / (
        "malody.py" if chart_path.suffix.casefold() in {".mc", ".mc_"} else "osu.py"
    )
    key = _stage_cache_key(
        "chart_parse",
        {"input_sha256": input_fingerprint},
        module,
        parameters,
        source_path,
    )
    chart = store.get_cache("chart_parse", key)
    if chart is CACHE_MISS and trusted_cache_hit:
        input_fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
            store, chart_path, input_fingerprint, revision, trusted_cache_hit,
        )
        key = _stage_cache_key(
            "chart_parse",
            {"input_sha256": input_fingerprint},
            module,
            parameters,
            source_path,
        )
        chart = store.get_cache("chart_parse", key)
    if chart is CACHE_MISS:
        chart = compute()
        verify_file_revision(chart_path, revision, force=True)
        cached_chart = dict(chart)
        cached_chart.pop("file_fingerprint", None)
        store.put_cache("chart_parse", key, cached_chart)
    return {**chart, "file_fingerprint": input_fingerprint}, input_fingerprint, key


def _load_replay(
    store: Store,
    replay_path: Path,
    parser_module: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str]:
    input_fingerprint, revision, trusted_cache_hit = content_fingerprint_with_revision(store, replay_path)
    fingerprint_refreshed = False
    if parser_module is not None:
        suffix = replay_path.suffix.casefold().lstrip(".")
        payload = {
            "path": str(replay_path.resolve()),
            "format": suffix,
            "file_sha256": input_fingerprint,
            "source": "osu" if suffix == "osr" else "malody",
        }
        key = parser_cache_key(parser_module, payload)
        replay = store.get_cache("replay_parse", key)
        if replay is CACHE_MISS and trusted_cache_hit:
            input_fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
                store, replay_path, input_fingerprint, revision, trusted_cache_hit,
            )
            fingerprint_refreshed = True
            payload["file_sha256"] = input_fingerprint
            key = parser_cache_key(parser_module, payload)
            replay = store.get_cache("replay_parse", key)
        if replay is CACHE_MISS:
            if parser_module.get("builtin") is True:
                payload = _parser_payload(
                    replay_path,
                    None,
                    input_fingerprint,
                    include_content=False,
                )
            else:
                content = replay_path.read_bytes()
                payload = _parser_payload(
                    replay_path,
                    content,
                    input_fingerprint,
                )
            replay = parser_module["run"](
                payload,
                _verified_content_token=_FILE_CONTENT_SHA256_VERIFIED,
            )
            verify_file_revision(replay_path, revision, force=True)
            cache_replay = dict(replay)
            cache_replay.pop("path", None)
            store.put_cache("replay_parse", key, cache_replay)
        if (
            parser_module.get("builtin") is True
            and replay.get("format") == "mrv"
            and "Luck" in (replay.get("mods") or [])
            and (
                isinstance(replay.get("random_seed"), bool)
                or not isinstance(replay.get("random_seed"), int)
                or not -2_147_483_648 <= replay["random_seed"] <= 2_147_483_647
                or replay.get("has_random_seed") is not True
            )
        ):
            if trusted_cache_hit and not fingerprint_refreshed:
                input_fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
                    store, replay_path, input_fingerprint, revision, trusted_cache_hit,
                )
                fingerprint_refreshed = True
                payload["file_sha256"] = input_fingerprint
                key = parser_cache_key(parser_module, payload)
                current_replay = store.get_cache("replay_parse", key)
                if current_replay is CACHE_MISS:
                    current_replay = parser_module["run"](
                        payload,
                        _verified_content_token=_FILE_CONTENT_SHA256_VERIFIED,
                    )
                    cached_replay = dict(current_replay)
                    cached_replay.pop("path", None)
                    store.put_cache("replay_parse", key, cached_replay)
                replay = current_replay
            replay_without_seed = replay
            replay = parse_replay_dict(replay_path)
            if (
                replay.get("format") != "mrv"
                or replay.get("chart_hash") != replay_without_seed.get("chart_hash")
                or replay.get("player_name") != replay_without_seed.get("player_name")
                or replay.get("user_id") != replay_without_seed.get("user_id")
                or replay.get("mods") != replay_without_seed.get("mods")
                or replay.get("has_random_seed") is not True
                or isinstance(replay.get("random_seed"), bool)
                or not isinstance(replay.get("random_seed"), int)
                or not -2_147_483_648 <= replay["random_seed"] <= 2_147_483_647
            ):
                raise ValueError("Malody Luck 回放缺少可验证的有效随机种子。")
            verify_file_revision(replay_path, revision, force=True)
            replay = {
                **replay_without_seed,
                "random_seed": replay["random_seed"],
                "has_random_seed": True,
            }
            cache_replay = dict(replay)
            cache_replay.pop("path", None)
            store.put_cache("replay_parse", key, cache_replay)
        return {
            **replay,
            "path": str(replay_path.resolve()),
            "file_fingerprint": input_fingerprint,
        }, input_fingerprint, key

    suffix = replay_path.suffix.casefold()
    module_id = {"mrv": "malody-mrv", "mr": "legacy-mr", "osr": "osu-osr"}.get(suffix[1:], suffix)
    module = {"id": module_id, "version": "canonical-replay-1.0.0"}

    def compute() -> dict[str, Any]:
        if suffix == ".osr":
            return parse_osr(replay_path, include_file_fingerprint=False)
        replay = parse_replay(replay_path).to_dict()
        replay["source"] = "malody"
        replay["path"] = str(replay_path.resolve())
        return replay

    source_path = (
        Path(__file__).resolve().parent.parent / "formats.py"
        if suffix in {".mrv", ".mr"}
        else Path(__file__).resolve().parent / "adapters" / "osu.py"
    )
    key = _stage_cache_key(
        "replay_parse",
        {"input_sha256": input_fingerprint},
        module,
        {"format": "canonical-1"},
        source_path,
    )
    replay = store.get_cache("replay_parse", key)
    if replay is CACHE_MISS and trusted_cache_hit:
        input_fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
            store, replay_path, input_fingerprint, revision, trusted_cache_hit,
        )
        key = _stage_cache_key(
            "replay_parse",
            {"input_sha256": input_fingerprint},
            module,
            {"format": "canonical-1"},
            source_path,
        )
        replay = store.get_cache("replay_parse", key)
    if replay is CACHE_MISS:
        replay = compute()
        verify_file_revision(replay_path, revision, force=True)
        store.put_cache("replay_parse", key, replay)
    return replay, input_fingerprint, key


def _node_module_fingerprint(node_worker: Any) -> str:
    return _node_source_fingerprint(node_worker, ("fixedDensity", "parser", "patterns"))


def _node_source_fingerprint(node_worker: Any, source_directories: tuple[str, ...]) -> str:
    source_root = Path(node_worker.source_root)
    algorithm_root = source_root / "tosu_plugin" / "js"
    source_paths = [
        node_worker.worker_path,
        source_root / "tosu_plugin" / "config.js",
    ]
    for directory in source_directories:
        source_paths.extend((algorithm_root / directory).rglob("*.js"))
    runtime = subprocess.run(
        [node_worker.node_executable, "--version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout.strip()
    return _digest({"sources": _source_digest(source_paths), "node_runtime": runtime})


def _validate_scanned_replay(
    item: dict[str, Any],
    replay: dict[str, Any],
    replay_fingerprint: str,
    player: dict[str, Any],
) -> dict[str, Any]:
    expected_fingerprint = item.get("replay_hash")
    fingerprint_matches = (
        isinstance(expected_fingerprint, str)
        and replay_fingerprint == expected_fingerprint
    )
    if not fingerprint_matches and isinstance(expected_fingerprint, str):
        # Older scans stored the file-content SHA-256 here.  Current trusted
        # revision mode deliberately uses a cheaper revision token instead;
        # accept the old identity when the bytes still match so a historical
        # scan remains usable without forcing a rescan.
        replay_path = item.get("replay_path")
        if isinstance(replay_path, str) and len(expected_fingerprint) == 64:
            digest = hashlib.sha256()
            try:
                with Path(replay_path).open("rb") as source:
                    while block := source.read(1024 * 1024):
                        digest.update(block)
                fingerprint_matches = digest.hexdigest() == expected_fingerprint.casefold()
            except OSError:
                fingerprint_matches = False
    if not fingerprint_matches:
        raise ReplayAlignmentError("回放文件在扫描后发生变化或缺少可信指纹，请重新扫描。")
    if item.get("source") != replay.get("source"):
        raise ReplayAlignmentError("回放来源在扫描后发生变化，请重新扫描。")
    normalized_replay = replay
    if replay.get("format") == "mr":
        confirmation = item.get("legacy_confirmation")
        if not isinstance(confirmation, dict):
            raise ReplayAlignmentError("旧 .mr 缺少扫描时人工确认记录。")
        normalized_replay = {
            **replay,
            "player_name": item.get("player_name"),
            "user_id": item.get("user_id"),
            "legacy_confirmation": confirmation,
        }
        confirmation_error = _legacy_confirmation_error(normalized_replay, confirmation)
        if confirmation_error:
            raise ReplayAlignmentError(confirmation_error)
    if player.get("identity_selection") == "manual":
        original_player_keys = player.get("original_player_keys")
        scanned_player_key = item.get("player_key")
        if (
            not isinstance(original_player_keys, list)
            or not original_player_keys
            or scanned_player_key not in original_player_keys
            or _player_key(normalized_replay) != scanned_player_key
        ):
            raise ReplayAlignmentError("回放玩家身份与手动合并的所选身份不一致，请重新扫描。")
    elif (
        not item.get("player_key")
        or item.get("player_key") != player.get("key")
        or _player_key(normalized_replay) != player.get("key")
    ):
        raise ReplayAlignmentError("回放玩家身份与所选玩家不一致，请重新扫描。")
    reason = _exclusion_reason(normalized_replay)
    if reason:
        raise ReplayAlignmentError(f"回放条件不再符合纳入规则：{reason}")
    return normalized_replay


def _restore_cached_alignment_item(
    *,
    store: Store,
    scan_id: str,
    item: dict[str, Any],
    index: int,
    parser_modules: dict[str, dict[str, Any]],
    alignment_modules_by_source: dict[str, dict[str, Any]],
    custom_alignment: dict[str, Any] | None,
    classifier_module_identity: dict[str, Any],
    parameters: dict[str, Any],
    alignment_source_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    replay_path = Path(str(item.get("replay_path") or ""))
    chart_path = Path(str(item.get("chart_path") or ""))
    replay_hash = str(item.get("replay_hash") or "").casefold()
    chart_hash = str(item.get("chart_hash") or "").casefold()
    if len(replay_hash) != 64 or not chart_hash:
        return None
    chart_record = store.get_scan_chart(scan_id, chart_hash, str(chart_path))
    if not isinstance(chart_record, dict):
        return None
    chart_fingerprint = chart_record.get("file_fingerprint")
    if not isinstance(chart_fingerprint, str) or len(chart_fingerprint) != 64:
        return None

    replay_format = replay_path.suffix.casefold().lstrip(".")
    chart_format = chart_path.suffix.casefold().lstrip(".")
    replay_source = "osu" if replay_format == "osr" else "malody"
    chart_source = "malody" if chart_format in {"mc", "mc_"} else "osu"
    chart_parse_key = parser_cache_key(parser_modules["chart_parser"], {
        "path": str(chart_path),
        "format": chart_format,
        "file_sha256": chart_fingerprint,
        "source": chart_source,
    })
    replay_parse_key = parser_cache_key(parser_modules["replay_parser"], {
        "path": str(replay_path),
        "format": replay_format,
        "file_sha256": replay_hash,
        "source": replay_source,
    })
    chart = store.get_cache("chart_parse", chart_parse_key)
    replay = store.get_cache("replay_parse", replay_parse_key)
    if chart is CACHE_MISS or replay is CACHE_MISS:
        return None
    chart = {**chart, "path": str(chart_path), "file_fingerprint": chart_fingerprint}
    replay = {**replay, "path": str(replay_path), "file_fingerprint": replay_hash}

    chart_fingerprint_key = _digest([chart_fingerprint, chart_parse_key])
    transform_identity = None
    if replay.get("source") == "malody" and replay.get("format") == "mrv":
        transform_identity = malody_mod_transform_cache_identity(replay)
        if transform_identity is not None:
            chart_fingerprint_key = _transformed_chart_fingerprint(
                chart_fingerprint_key,
                transform_identity,
            )
    alignment_chart_fingerprint = chart_fingerprint_key
    playback_rate = malody_playback_rate(replay)
    if playback_rate != 1.0:
        chart_fingerprint_key = _digest({
            "chart": alignment_chart_fingerprint,
            "playback_time_transform": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
            "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
            "playback_rate": playback_rate,
        })
    chart_transform = _load_chart_transform(store, chart_fingerprint_key, chart)
    if chart_transform is not CACHE_MISS:
        if isinstance(chart_transform.get("malody_mod_transform"), dict):
            chart["malody_mod_transform"] = chart_transform["malody_mod_transform"]
        calculation_chart = _complete_chart_transform_payload(chart, chart_transform)
    else:
        if transform_identity is not None:
            chart = _cached_malody_mod_chart(
                chart,
                _digest([chart_fingerprint, chart_parse_key]),
                replay,
            )
        calculation_chart = scale_malody_chart_timeline(chart, playback_rate)
        chart_transform = _chart_transform_cache_value(calculation_chart)
        store.put_cache("chart_transform", chart_fingerprint_key, chart_transform)

    osu_text = _classifier_osu_text(calculation_chart)
    classifier_cache_key = _stage_cache_key(
        "classifier",
        {"chart": chart_fingerprint_key, "classifier_input": _digest(osu_text)},
        classifier_module_identity,
        {"mode": "4k", "raw_intervals": True},
    )
    raw_patterns = store.get_cache("classifier", classifier_cache_key)
    if raw_patterns is CACHE_MISS:
        return None

    source = str(replay.get("source") or replay_source)
    alignment_module = custom_alignment["identity"] if custom_alignment else alignment_modules_by_source[source]
    timing_delta_rule = None if custom_alignment else (
        MALODY_ALIGNMENT_RULE_VERSION if source == "malody" else OSU_STABLE_ALIGNMENT_RULE_VERSION
    )
    alignment_parameters = {
        "format": "canonical-1",
        "timing_delta_rule": timing_delta_rule,
        "mod_transform_version": MALODY_MOD_TRANSFORM_VERSION if source == "malody" else None,
        **({
            "playback_time_transform": {
                "id": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
                "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
                "rate": playback_rate,
            },
        } if playback_rate != 1.0 else {}),
    }
    alignment_cache_key = _stage_cache_key(
        "alignment",
        {
            "replay": replay_parse_key,
            "chart": chart_parse_key,
            "transformed_chart": chart_fingerprint_key,
            "source": source,
            "legacy_confirmation": item.get("legacy_confirmation"),
            "identity_source": item.get("identity_source", "replay"),
        },
        alignment_module,
        alignment_parameters,
        None if custom_alignment else alignment_source_path,
    )
    aligned = store.get_cache("alignment", alignment_cache_key)
    if aligned is CACHE_MISS or not isinstance(aligned, dict):
        return None
    aligned, suppress_hold_tails = _apply_malody_transformed_hold_tail_rule(aligned, replay)
    alignment_key = alignment_cache_key
    if suppress_hold_tails:
        alignment_key = _digest([
            alignment_key,
            "malody-mrv-taps-holds-hold-tail-unscorable-v1",
        ])

    chart_trace = {
        "chart_ref": chart_fingerprint_key,
        "chart_hash": chart.get("chart_hash"),
        "stages": {
            "chart_parse": {
                "available": True,
                "module": parser_modules["chart_parser"]["identity"],
                "cache_key": chart_parse_key,
                "input_sha256": chart_fingerprint,
                "chart_hash": chart.get("chart_hash"),
                "key_count": chart.get("key_count"),
                "mode": chart.get("mode"),
                "overall_difficulty": chart.get("overall_difficulty"),
                "notes": _trace_note_summary(chart.get("notes", [])),
            },
            "chart_transform": {
                "available": True,
                "cache_key": chart_fingerprint_key,
                "mod_transform": chart.get("malody_mod_transform"),
                "playback_rate": playback_rate,
                "playback_time_transform": chart.get("playback_time_transform"),
                "notes_after_transform": _trace_note_summary(calculation_chart["notes"]),
            },
            "classification": {
                "available": True,
                "module": classifier_module_identity,
                "cache_key": classifier_cache_key,
                "mode": "4k",
                "raw_intervals": True,
            },
        },
        "dimensions": {},
    }
    replay_trace_key = (
        f"{index:08d}:{_digest([str(replay_path).casefold(), replay_hash])[:16]}"
    )
    replay_trace = {
        "replay_sha256": replay_hash,
        "trace_key": replay_trace_key,
        "file_name": replay_path.name,
        "source": source,
        "format": replay.get("format"),
        "replay_path": str(replay_path),
        "chart_path": str(chart_path),
        "chart_hash": chart.get("chart_hash"),
        "chart_ref": chart_fingerprint_key,
        "player_name": replay.get("player_name"),
        "user_id": replay.get("user_id"),
        "status": "aligned",
        "stages": {
            "chart_parse": chart_trace["stages"]["chart_parse"],
            "chart_transform": chart_trace["stages"]["chart_transform"],
            "replay_parse": {
                "available": True,
                "module": parser_modules["replay_parser"]["identity"],
                "cache_key": replay_parse_key,
                "file_sha256": replay_hash,
                "source": source,
                "format": replay.get("format"),
                "chart_hash": replay.get("chart_hash"),
                "player_name": replay.get("player_name"),
                "user_id": replay.get("user_id"),
                "mods": replay.get("mods"),
                "record_count": len(replay.get("records", [])) if isinstance(replay.get("records"), list) else None,
                "frame_count": len(replay.get("frames", [])) if isinstance(replay.get("frames"), list) else None,
            },
            "alignment": {
                "available": True,
                "module": alignment_module,
                "cache_key": alignment_key,
                "rule_version": timing_delta_rule,
                "playback_rate": playback_rate,
                "validated": aligned.get("validated", True),
                "head_observations": _trace_observation_summary(aligned.get("observations", [])),
                "hold_tail_observations": _trace_observation_summary(aligned.get("hold_tails", [])),
            },
        },
    }
    return (
        {
            "item": item,
            "trace_replay_key": replay_trace_key,
            "chart_fingerprint": chart_fingerprint_key,
            "playback_rate": playback_rate,
            "alignment_key": alignment_key,
            "alignment_cache_key": alignment_cache_key,
            "replay_tail_metadata": {
                "source": replay.get("source"),
                "format": replay.get("format"),
                "mods": replay.get("mods"),
            },
            "alignment_module": alignment_module,
        },
        chart_trace,
        replay_trace,
    )


def _restore_traced_alignment_item(
    *,
    trace: dict[str, Any],
    item: dict[str, Any],
    trace_replay_key: str,
    replay_trace: dict[str, Any],
    custom_alignment: dict[str, Any] | None,
    alignment_source_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    charts = trace.get("charts")
    if not isinstance(replay_trace, dict) or replay_trace.get("status") not in {"aligned", "completed", "rejected"}:
        return None
    replay_path = Path(str(item.get("replay_path") or ""))
    chart_path = Path(str(item.get("chart_path") or ""))
    if (
        str(replay_trace.get("replay_path") or "").casefold() != str(replay_path).casefold()
        or str(replay_trace.get("chart_path") or "").casefold() != str(chart_path).casefold()
    ):
        return None
    stages = replay_trace.get("stages")
    if not isinstance(stages, dict):
        return None
    chart_parse = stages.get("chart_parse")
    replay_parse = stages.get("replay_parse")
    alignment_stage = stages.get("alignment")
    chart_ref = replay_trace.get("chart_ref")
    if not all(isinstance(stage, dict) for stage in (chart_parse, replay_parse, alignment_stage)):
        return None
    if not isinstance(chart_ref, str) or not chart_ref:
        return None
    chart_trace = charts.get(chart_ref) if hasattr(charts, "get") else None
    if not isinstance(chart_trace, dict):
        return None
    replay_cache_key = replay_parse.get("cache_key")

    source = str(replay_trace.get("source") or replay_parse.get("source") or "")
    source = "osu" if source.casefold() == "osu" else "malody"
    replay_format = str(replay_trace.get("format") or replay_parse.get("format") or "")
    replay_mods = replay_parse.get("mods")
    replay_metadata = {
        "source": source,
        "format": replay_format,
        "mods": replay_mods,
    }
    raw_playback_rate = alignment_stage.get("playback_rate", 1.0)
    if isinstance(raw_playback_rate, bool) or not isinstance(raw_playback_rate, (int, float)):
        return None
    playback_rate = float(raw_playback_rate)
    if not math.isfinite(playback_rate) or playback_rate <= 0:
        return None
    traced_alignment_module = alignment_stage.get("module")
    if not isinstance(traced_alignment_module, dict):
        return None
    alignment_module = traced_alignment_module
    alignment_key = alignment_stage.get("cache_key")
    if not isinstance(alignment_key, str) or not alignment_key:
        return None
    _, suppress_hold_tails = _apply_malody_transformed_hold_tail_rule({}, replay_metadata)
    alignment_cache_key = alignment_key
    if suppress_hold_tails:
        chart_parse_key = chart_parse.get("cache_key")
        if not isinstance(replay_cache_key, str) or not replay_cache_key:
            return None
        if not isinstance(chart_parse_key, str) or not chart_parse_key:
            return None
        alignment_cache_key = _stage_cache_key(
            "alignment",
            {
                "replay": replay_cache_key,
                "chart": chart_parse_key,
                "transformed_chart": chart_ref,
                "source": source,
                "legacy_confirmation": item.get("legacy_confirmation"),
                "identity_source": item.get("identity_source", "replay"),
            },
            alignment_module,
            {
                "format": "canonical-1",
                "timing_delta_rule": None if custom_alignment else (
                    MALODY_ALIGNMENT_RULE_VERSION
                    if source == "malody"
                    else OSU_STABLE_ALIGNMENT_RULE_VERSION
                ),
                "mod_transform_version": MALODY_MOD_TRANSFORM_VERSION if source == "malody" else None,
                **({
                    "playback_time_transform": {
                        "id": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
                        "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
                        "rate": playback_rate,
                    },
                } if playback_rate != 1.0 else {}),
            },
            None if custom_alignment else alignment_source_path,
        )
        alignment_key = _digest([
            alignment_key,
            "malody-mrv-taps-holds-hold-tail-unscorable-v1",
        ])
    restored_replay_trace = {
        **replay_trace,
        "trace_key": trace_replay_key,
        "status": "completed" if replay_trace.get("status") == "completed" else "aligned",
        "stages": stages,
    }
    return (
        {
            "item": item,
            "trace_replay_key": trace_replay_key,
            "chart_fingerprint": chart_ref,
            "playback_rate": playback_rate,
            "alignment_key": alignment_key,
            "alignment_cache_key": alignment_cache_key,
            "replay_tail_metadata": replay_metadata,
            "alignment_module": traced_alignment_module or alignment_module,
        },
        chart_trace,
        restored_replay_trace,
    )


def _replay_scoring_is_complete(replay_trace: Any) -> bool:
    if not isinstance(replay_trace, dict):
        return False
    if replay_trace.get("status") == "completed":
        return True
    return (
        replay_trace.get("status") == "aligned"
        and isinstance(replay_trace.get("fragment_refs"), list)
        and bool(replay_trace["fragment_refs"])
        and not isinstance(replay_trace.get("rejection"), dict)
    )


def _fragment_trace_id(
    chart_fingerprint: str,
    replay_path: str,
    template_id: str,
    replay_trace_key: str,
    fragment_id_scheme: str | None,
) -> str:
    if fragment_id_scheme == "composite-v1":
        return f"{replay_trace_key}:{template_id}"
    return _digest([chart_fingerprint, replay_path, template_id])[:24]


def _selected_player_items(scan: dict[str, Any], player: dict[str, Any]) -> Iterator[dict[str, Any]]:
    manual_selection = player.get("identity_selection") == "manual"
    selected_player_keys = player.get("original_player_keys") if manual_selection else [player.get("key")]
    if (
        not isinstance(selected_player_keys, list)
        or not selected_player_keys
        or any(not isinstance(key, str) or not key for key in selected_player_keys)
        or len(set(selected_player_keys)) != len(selected_player_keys)
    ):
        raise ValueError("所选玩家身份列表无效。")
    seen_replay_hashes: set[str] = set()
    for item in scan.get("items", []):
        if not item.get("eligible") or item.get("player_key") not in selected_player_keys:
            continue
        replay_hash = item.get("replay_hash")
        if isinstance(replay_hash, str) and replay_hash:
            if replay_hash in seen_replay_hashes:
                continue
            seen_replay_hashes.add(replay_hash)
        yield item


def _exclude_blacklisted_replays(
    store: Store,
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    replay_hashes = [
        item["replay_hash"].lower()
        for item in items
        if isinstance(item.get("replay_hash"), str) and len(item["replay_hash"]) == 64
    ]
    blacklisted_hashes = sorted(store.get_replay_blacklist(replay_hashes))
    blocked = set(blacklisted_hashes)
    return [
        item for item in items
        if not (
            isinstance(item.get("replay_hash"), str)
            and item["replay_hash"].lower() in blocked
        )
    ], blacklisted_hashes


def _build_dimension_layout(raw_patterns: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    dimensions: dict[str, dict[str, Any]] = {
        "rc-total": {
            "id": "rc-total",
            "label": "RC 总值",
            "level": "total",
            "scope": "RC",
            "parent_id": None,
            "intervals": [],
        },
        "ln-total": {
            "id": "ln-total",
            "label": "LN 总值",
            "level": "total",
            "scope": "LN",
            "parent_id": None,
            "intervals": [],
        },
    }
    for family in RC_FAMILIES:
        dimension_id = f"rc-{family.casefold()}"
        dimensions[dimension_id] = {
            "id": dimension_id,
            "label": family,
            "level": "major",
            "scope": "RC",
            "parent_id": "rc-total",
            "family": family,
            "intervals": [],
        }
    for family in LN_FAMILIES:
        dimension_id = f"ln-{family.casefold()}"
        dimensions[dimension_id] = {
            "id": dimension_id,
            "label": family,
            "level": "major",
            "scope": "LN",
            "parent_id": "ln-total",
            "family": family,
            "intervals": [],
        }

    for pattern in raw_patterns:
        family = pattern.get("family")
        subtype = pattern.get("subtype")
        if family not in RC_FAMILIES and family not in LN_FAMILIES:
            continue
        try:
            interval = TimeInterval(float(pattern["start_ms"]), float(pattern["end_ms"]))
        except (KeyError, TypeError, ValueError):
            continue
        if interval.end_ms <= interval.start_ms:
            continue
        scope = "RC" if family in RC_FAMILIES else "LN"
        family_id = f"{scope.casefold()}-{str(family).casefold()}"
        dimensions[family_id]["intervals"].append(interval)
        total_id = "rc-total" if scope == "RC" else "ln-total"
        dimensions[total_id]["intervals"].append(interval)
        if not isinstance(subtype, str) or not subtype.strip():
            continue
        subtype_label = subtype.strip()
        subtype_id = f"{family_id}-sub-{hashlib.sha1(subtype_label.encode('utf-8')).hexdigest()[:10]}"
        if subtype_id not in dimensions:
            dimensions[subtype_id] = {
                "id": subtype_id,
                "label": subtype_label,
                "level": "sub",
                "scope": scope,
                "parent_id": family_id,
                "family": family,
                "subtype": subtype_label,
                "intervals": [],
            }
        dimensions[subtype_id]["intervals"].append(interval)

    for dimension in dimensions.values():
        dimension["intervals"] = merge_intervals(dimension["intervals"])
    return dimensions


def _merge_traced_dimensions(
    combined_dimensions: dict[str, dict[str, Any]],
    chart_trace: dict[str, Any],
) -> None:
    labels_stage = chart_trace.get("stages", {}).get("labels", {})
    saved_dimensions = labels_stage.get("dimensions", []) if isinstance(labels_stage, dict) else []
    for saved_dimension in saved_dimensions:
        if not isinstance(saved_dimension, dict):
            continue
        dimension_id = str(saved_dimension.get("dimension_id") or "")
        if not dimension_id:
            continue
        level = str(saved_dimension.get("level") or "")
        scope = str(saved_dimension.get("scope") or "")
        parent_id = (
            None
            if level == "total"
            else dimension_id.split("-sub-", 1)[0]
            if level == "sub"
            else f"{scope.casefold()}-total"
        )
        combined_dimensions.setdefault(dimension_id, {
            "id": dimension_id,
            "label": str(saved_dimension.get("label") or dimension_id),
            "level": level,
            "scope": scope,
            "parent_id": parent_id,
        })


def _restore_selection_checkpoint_records(
    store: Store,
    trace_storage_id: str,
    player: dict[str, Any],
    combined_dimensions: dict[str, dict[str, Any]],
    alignment_results: Any,
) -> dict[str, Any]:
    for _, chart_trace in store.iter_analysis_trace_records(
        trace_storage_id,
        "chart",
        batch_size=128,
    ):
        _merge_traced_dimensions(combined_dimensions, chart_trace)

    policy_excluded_replays = 0
    replay_rejection_count = 0
    blacklisted_hashes: list[str] = []
    chart_blocked_hashes: list[str] = []
    for replay_key, replay_trace in store.iter_analysis_trace_records(
        trace_storage_id,
        "replay",
        batch_size=128,
    ):
        replay_stages = replay_trace.get("stages", {})
        alignment_trace = replay_stages.get("alignment", {}) if isinstance(replay_stages, dict) else {}
        if replay_trace.get("status") == "completed":
            alignment_results.append({
                "item": {
                    "source": replay_trace.get("source"),
                    "format": replay_trace.get("format"),
                    "replay_hash": replay_trace.get("replay_sha256"),
                    "replay_path": replay_trace.get("replay_path"),
                    "chart_path": replay_trace.get("chart_path"),
                    "chart_hash": replay_trace.get("chart_hash"),
                    "player_name": player.get("name"),
                },
                "trace_replay_key": replay_key,
                "chart_fingerprint": replay_trace.get("chart_ref"),
                "alignment_module": alignment_trace.get("module", {}),
                "playback_rate": alignment_trace.get("playback_rate", 1.0),
            })
            continue

        rejection = replay_trace.get("rejection", {})
        if not isinstance(rejection, dict):
            continue
        reason = str(rejection.get("reason") or "")
        if replay_trace.get("status") == "excluded":
            if "vibro" in reason.casefold():
                policy_excluded_replays += 1
            elif rejection.get("stage") == "input_filter":
                replay_hash = replay_trace.get("replay_sha256")
                if replay_hash:
                    if "chart" in reason.casefold() or "谱面" in reason:
                        chart_blocked_hashes.append(str(replay_hash))
                    else:
                        blacklisted_hashes.append(str(replay_hash))
        elif replay_trace.get("status") == "rejected":
            replay_rejection_count += 1

    return {
        "policy_excluded_replays": policy_excluded_replays,
        "replay_rejection_count": replay_rejection_count,
        "blacklisted_hashes": blacklisted_hashes,
        "chart_blocked_hashes": chart_blocked_hashes,
        "aligned_replay_count": len(alignment_results),
    }


def _validate_classifier_output(raw_patterns: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_patterns, list):
        raise ValueError("分类器必须返回 raw 区间列表。")
    normalized: list[dict[str, Any]] = []
    for index, pattern in enumerate(raw_patterns):
        if not isinstance(pattern, dict):
            raise ValueError(f"分类器第 {index + 1} 项不是对象。")
        family = pattern.get("family")
        subtype = pattern.get("subtype")
        start_ms = _optional_finite_number(pattern.get("start_ms"), "classifier start_ms")
        end_ms = _optional_finite_number(pattern.get("end_ms"), "classifier end_ms")
        if not isinstance(family, str) or not family.strip():
            raise ValueError(f"分类器第 {index + 1} 项缺少 family。")
        if family.strip() not in RC_FAMILIES + LN_FAMILIES:
            raise ValueError(f"分类器第 {index + 1} 项 family 未知：{family}")
        if subtype is not None and not isinstance(subtype, str):
            raise ValueError(f"分类器第 {index + 1} 项 subtype 必须为文本或 null。")
        if start_ms is None or end_ms is None or end_ms < start_ms:
            raise ValueError(f"分类器第 {index + 1} 项时间区间无效。")
        normalized.append({
            **pattern,
            "family": family.strip(),
            "subtype": subtype,
            "start_ms": start_ms,
            "end_ms": end_ms,
        })
    return normalized


def _duration_bucket(
    duration_seconds: float,
    minimum_seconds: float,
    burst_max_seconds: float,
    regular_max_seconds: float,
) -> str | None:
    return classify_duration(
        duration_seconds,
        minimum_seconds,
        burst_max_seconds,
        regular_max_seconds,
    )


@lru_cache(maxsize=1)
def _fragment_cache_contract_fingerprint() -> str:
    return _digest({
        "cache_builder": inspect.getsource(_fragment_cache),
        "time_interval": inspect.getsource(TimeInterval),
        "segmenter_validation": inspect.getsource(_validate_segmenter_output),
        "finite_number_validation": inspect.getsource(_optional_finite_number),
        "duration_bucket": inspect.getsource(_duration_bucket),
        "classify_duration": inspect.getsource(classify_duration),
        "default_segmenter_adapter": inspect.getsource(_segment_interval),
        "default_segmenter": inspect.getsource(segment_note_runs),
    })


def _fragment_cache(
    store: Store,
    chart: dict[str, Any],
    chart_fingerprint: str,
    dimensions: dict[str, dict[str, Any]],
    break_gap_seconds: float,
    minimum_seconds: float,
    burst_max_seconds: float,
    regular_max_seconds: float,
    module_identity: dict[str, Any],
    segmenter: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    cache_dimensions = {
        key: [
            (interval.start_ms, interval.end_ms)
            for interval in value["intervals"]
        ]
        for key, value in dimensions.items()
    }
    key = _digest({
        "stage": "fragment",
        "format": "canonical-1",
        "chart": chart_fingerprint,
        "ranges": cache_dimensions,
        "break_gap_seconds": break_gap_seconds,
        "minimum_seconds": minimum_seconds,
        "burst_max_seconds": burst_max_seconds,
        "regular_max_seconds": regular_max_seconds,
        "module": module_fingerprint(module_identity),
        "fragment_contract": _fragment_cache_contract_fingerprint(),
    })
    cached = store.get_cache("fragment", key)
    if cached is not CACHE_MISS:
        return cached

    notes = chart.get("notes") or []
    source_interval = TimeInterval(
        min(float(note["start_ms"]) for note in notes),
        max(float(note.get("end_ms", note["start_ms"])) for note in notes),
    ) if notes else None
    ordered_notes = sorted(
        notes,
        key=lambda note: (
            float(note["start_ms"]),
            int(note.get("lane", 0)),
            str(note["id"]),
        ),
    )
    fragments_by_dimension: dict[str, list[dict[str, Any]]] = {}
    for dimension_id, dimension in dimensions.items():
        dimension_fragments: list[dict[str, Any]] = []
        note_index = 0
        excerpt_notes: list[dict[str, Any]] = []
        for interval in dimension["intervals"]:
            while (
                note_index < len(ordered_notes)
                and float(ordered_notes[note_index]["start_ms"]) < interval.start_ms
            ):
                note_index += 1
            interval_notes: list[dict[str, Any]] = []
            while (
                note_index < len(ordered_notes)
                and float(ordered_notes[note_index]["start_ms"]) <= interval.end_ms
            ):
                interval_notes.append(ordered_notes[note_index])
                note_index += 1
            if not interval_notes:
                continue
            excerpt_notes.extend(interval_notes)

        if excerpt_notes and source_interval is not None:
            excerpt_interval = source_interval
            if segmenter is None:
                segments = _segment_interval(excerpt_notes, excerpt_interval, break_gap_seconds)
            else:
                segments = _validate_segmenter_output(
                    segmenter({
                        "notes": copy.deepcopy(excerpt_notes),
                        "interval": {
                            "start_ms": excerpt_interval.start_ms,
                            "end_ms": excerpt_interval.end_ms,
                        },
                        "break_gap_seconds": break_gap_seconds,
                        "dimension_id": dimension_id,
                        "scope": dimension["scope"],
                    }),
                    excerpt_notes,
                    excerpt_interval,
                    break_gap_seconds,
                )
            for segment_index, segment in enumerate(segments):
                timeline_duration = max(0.0, segment["end_ms"] - segment["start_ms"]) / 1000.0
                note_start_ms = min(float(note["start_ms"]) for note in segment["notes"])
                note_end_ms = max(
                    float(note.get("end_ms", note["start_ms"]))
                    for note in segment["notes"]
                )
                duration = max(0.0, note_end_ms - note_start_ms) / 1000.0
                bucket = _duration_bucket(
                    duration,
                    minimum_seconds,
                    burst_max_seconds,
                    regular_max_seconds,
                )
                dimension_fragments.append({
                    "id": f"{dimension_id}:0:{segment_index}",
                    "dimension_id": dimension_id,
                    "start_ms": segment["start_ms"],
                    "end_ms": segment["end_ms"],
                    "duration_seconds": duration,
                    "timeline_duration_seconds": timeline_duration,
                    "duration_class": bucket,
                    "note_ids": [str(note["id"]) for note in segment["notes"]],
                })
        fragments_by_dimension[dimension_id] = dimension_fragments
    store.put_cache("fragment", key, fragments_by_dimension)
    return fragments_by_dimension


def _validate_segmenter_output(
    raw_segments: Any,
    notes: list[dict[str, Any]],
    interval: TimeInterval,
    break_gap_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    if not isinstance(raw_segments, list):
        raise ValueError("segmenter 必须返回片段列表。")
    eligible_notes = {
        str(note["id"]): note
        for note in notes
        if interval.start_ms <= float(note["start_ms"]) <= interval.end_ms
    }
    assigned_ids: set[str] = set()
    normalized_segments: list[dict[str, Any]] = []
    previous_start = float("-inf")
    previous_end = float("-inf")
    previous_run_end: float | None = None
    for segment_index, raw_segment in enumerate(raw_segments):
        if not isinstance(raw_segment, dict):
            raise ValueError(f"segmenter 第 {segment_index + 1} 项必须是对象。")
        raw_note_ids = raw_segment.get("note_ids")
        if not isinstance(raw_note_ids, list):
            raise ValueError(f"segmenter 第 {segment_index + 1} 项必须列出 note_ids。")
        note_ids = [str(note_id) for note_id in raw_note_ids]
        if len(note_ids) != len(set(note_ids)) or assigned_ids.intersection(note_ids):
            raise ValueError("segmenter 不得重复或跨片段重复分配 note。")
        try:
            segment_notes = [eligible_notes[note_id] for note_id in note_ids]
        except KeyError as error:
            raise ValueError(f"segmenter 返回了区间之外或不存在的 note_id：{error.args[0]}") from error
        if not segment_notes:
            raise ValueError(f"segmenter 第 {segment_index + 1} 项必须至少包含一个 note。")
        start_ms = _optional_finite_number(raw_segment.get("start_ms"), "segment start_ms")
        end_ms = _optional_finite_number(raw_segment.get("end_ms"), "segment end_ms")
        first_note_ms = min(float(note["start_ms"]) for note in segment_notes)
        last_note_end_ms = max(float(note.get("end_ms", note["start_ms"])) for note in segment_notes)
        ordered_segment_notes = sorted(
            segment_notes,
            key=lambda note: (
                float(note["start_ms"]),
                int(note.get("lane", 0)),
                str(note["id"]),
            ),
        )
        if segment_notes != ordered_segment_notes:
            raise ValueError(f"segmenter 第 {segment_index + 1} 项改变了 note 原有时间顺序。")
        run_end_ms = float(ordered_segment_notes[0].get("end_ms", ordered_segment_notes[0]["start_ms"]))
        for note in ordered_segment_notes[1:]:
            note_start_ms = float(note["start_ms"])
            if note_start_ms - run_end_ms > break_gap_seconds * 1000.0:
                raise ValueError(f"segmenter 第 {segment_index + 1} 项未切分超过空档阈值的无 note 空档。")
            run_end_ms = max(run_end_ms, float(note.get("end_ms", note["start_ms"])))
        if (
            previous_run_end is not None
            and first_note_ms - previous_run_end <= break_gap_seconds * 1000.0
        ):
            raise ValueError(f"segmenter 第 {segment_index + 1} 项不应在未超过空档阈值处切分。")
        if (
            start_ms is None
            or end_ms is None
            or start_ms < interval.start_ms
            or start_ms > first_note_ms
            or end_ms < last_note_end_ms
            or end_ms < start_ms
        ):
            raise ValueError(f"segmenter 第 {segment_index + 1} 项未保留有效边界和片段内空白。")
        if start_ms < previous_start:
            raise ValueError("segmenter 必须按片段时间顺序返回结果。")
        if start_ms < previous_end:
            raise ValueError("segmenter 片段时间区间不得重叠。")
        if math.isfinite(previous_end) and not math.isclose(
            start_ms,
            previous_end,
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            raise ValueError("segmenter 必须连续覆盖片段时间并保留相邻片段间空白。")
        previous_start = start_ms
        previous_end = end_ms
        previous_run_end = last_note_end_ms
        assigned_ids.update(note_ids)
        normalized_segments.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "notes": segment_notes,
        })
    if assigned_ids != set(eligible_notes):
        raise ValueError("segmenter 必须为区间内每个 note 分配且仅分配一次。")
    if normalized_segments and not math.isclose(
        float(normalized_segments[0]["start_ms"]),
        interval.start_ms,
        abs_tol=1e-6,
    ):
        raise ValueError("segmenter 必须保留分类区间开头的空白时间。")
    expected_final_end = max(
        interval.end_ms,
        max(
            (float(note.get("end_ms", note["start_ms"])) for note in eligible_notes.values()),
            default=interval.end_ms,
        ),
    )
    if normalized_segments and not math.isclose(
        float(normalized_segments[-1]["end_ms"]),
        expected_final_end,
        abs_tol=1e-6,
    ):
        raise ValueError("segmenter 必须保留分类区间结尾的空白时间。")
    return normalized_segments


def _segment_interval(
    notes: list[dict[str, Any]],
    interval: TimeInterval,
    break_gap_seconds: float,
) -> list[dict[str, Any]]:
    from backend.app.algorithms import segment_note_runs

    return segment_note_runs(notes, interval, break_gap_seconds)


def _render_notes_at_origin(
    notes: list[dict[str, Any]],
    origin_ms: float,
    overall_difficulty: float,
) -> str:
    normalized = []
    for note in notes:
        start_ms = float(note["start_ms"]) - origin_ms
        end_ms = float(note.get("end_ms", note["start_ms"])) - origin_ms
        normalized_note = {
            **note,
            "start_ms": start_ms,
            "end_ms": end_ms,
        }
        if note.get("kind") != "hold":
            normalized_note["end_ms"] = start_ms
        elif round(end_ms) <= round(start_ms):
            normalized_note["end_ms"] = round(start_ms) + 1.0
        normalized.append({
            **normalized_note,
        })
    return render_osu_chart(normalized, overall_difficulty)


def _classifier_osu_text(chart: dict[str, Any]) -> str:
    osu_text = chart.get("osu_text") or chart.get("raw_text")
    if not isinstance(osu_text, str) or not osu_text:
        raise ValueError("谱面内容不可用。")
    if str(chart.get("source", "")).casefold() != "malody":
        return osu_text

    notes = chart.get("notes") or []
    normalized_lines = osu_text.splitlines()
    section = ""
    note_index = 0
    for line_index, line in enumerate(normalized_lines):
        trimmed = line.strip()
        if trimmed.startswith("[") and trimmed.endswith("]"):
            section = trimmed[1:-1]
            continue
        if section != "HitObjects" or not trimmed or trimmed.startswith("//"):
            continue
        if note_index >= len(notes):
            raise ValueError("Malody 分类文本与规范化 note 数量不匹配。")
        columns = line.split(",")
        if len(columns) < 5:
            raise ValueError("Malody 分类文本包含无效 HitObject。")
        note = notes[note_index]
        note_index += 1
        start_ms = int(columns[2])
        is_hold = (
            note.get("kind") == "hold"
            or float(note.get("end_ms", note["start_ms"])) > float(note["start_ms"])
        )
        if not is_hold:
            columns[3] = "1"
            if len(columns) < 6:
                columns.append("")
            else:
                columns[5] = ""
        else:
            columns[3] = "128"
            if len(columns) < 6:
                columns.append("")
            try:
                end_ms = int(columns[5].split(":", 1)[0])
            except (TypeError, ValueError):
                end_ms = start_ms
            if end_ms <= start_ms:
                end_ms = start_ms + 1
            columns[5] = f"{end_ms}:0:0:0:0:"
        normalized_lines[line_index] = ",".join(columns)

    if note_index != len(notes):
        raise ValueError("Malody 分类文本与规范化 note 数量不匹配。")
    return "\n".join(normalized_lines)


@lru_cache(maxsize=1)
@lru_cache(maxsize=1)
def _difficulty_adapter_fingerprint() -> str:
    return _digest({
        "difficulty": inspect.getsource(_difficulty_for_notes),
        "render": inspect.getsource(_render_notes_at_origin),
        "render_osu_chart": inspect.getsource(render_osu_chart),
        "finite_number_validation": inspect.getsource(_optional_finite_number),
    })


def _difficulty_for_notes(
    store: Store,
    node_worker: Any,
    notes: list[dict[str, Any]],
    origin_ms: float,
    overall_difficulty: float,
    chart_fingerprint: str,
    node_fingerprint: str,
    calculator: Callable[[dict[str, Any]], Any] | None = None,
    module_identity: dict[str, Any] | None = None,
    end_ms: float | None = None,
    prefetched_cache: Any | None = None,
    cache_key_override: str | None = None,
) -> dict[str, float | None]:
    duration_ms = (
        None
        if end_ms is None
        else max(0.0, float(end_ms) - origin_ms)
    )
    if cache_key_override is None:
        difficulty_inputs, module, parameters = _difficulty_cache_contract(
            notes,
            origin_ms,
            overall_difficulty,
            chart_fingerprint,
            node_fingerprint,
            calculator,
            module_identity,
            duration_ms,
        )
        cache_key = _stage_cache_key("difficulty", difficulty_inputs, module, parameters)
    else:
        difficulty_inputs = None
        module = None
        parameters = None
        cache_key = cache_key_override

    def compute() -> dict[str, float | None]:
        if calculator is None:
            osu_text = _render_notes_at_origin(notes, origin_ms, overall_difficulty)
            result = node_worker.request("difficulty", osu_text, {"rate": 1.0})
        else:
            result = calculator({
                "notes": notes,
                "origin_ms": origin_ms,
                "duration_ms": duration_ms,
                "overall_difficulty": overall_difficulty,
                "rate": 1.0,
            })
        if not isinstance(result, dict):
            raise ValueError("难度模块必须返回 RC/LN 数值对象。")
        rc_raw = result.get("rcValue", result.get("rc"))
        ln_raw = result.get("lnValue", result.get("ln"))
        return {
            "rcValue": _optional_finite_number(rc_raw, "RC"),
            "lnValue": _optional_finite_number(ln_raw, "LN"),
        }

    if prefetched_cache is not None and cache_key in prefetched_cache:
        result = prefetched_cache[cache_key]
        if result is CACHE_MISS:
            result = compute()
            store.put_cache("difficulty", cache_key, result)
            prefetched_cache[cache_key] = result
    elif difficulty_inputs is None:
        result = store.get_cache("difficulty", cache_key)
        if result is CACHE_MISS:
            result = compute()
            store.put_cache("difficulty", cache_key, result)
    else:
        result, _ = _cached_stage(
            store,
            "difficulty",
            difficulty_inputs,
            module,
            parameters,
            compute,
        )
    return result


def _difficulty_cache_contract(
    notes: list[dict[str, Any]],
    origin_ms: float,
    overall_difficulty: float,
    chart_fingerprint: str,
    node_fingerprint: str,
    calculator: Callable[[dict[str, Any]], Any] | None,
    module_identity: dict[str, Any] | None,
    duration_ms: float | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    note_ids = [str(note["id"]) for note in notes]
    adapter_fingerprint = _difficulty_adapter_fingerprint()
    module = module_identity or {
        "id": "fixed-density",
        "fingerprint": node_fingerprint,
        "adapter_fingerprint": adapter_fingerprint,
    }
    module = {**module, "difficulty_adapter_fingerprint": adapter_fingerprint}
    parameters = {"rate": 1.0, "overall_difficulty": overall_difficulty}
    inputs: dict[str, Any] = {
        "chart": chart_fingerprint,
        "note_ids": note_ids,
        "note_count": len(note_ids),
        "origin_ms": origin_ms,
    }
    if calculator is not None:
        inputs["duration_ms"] = duration_ms
    return inputs, module, parameters


def _warm_builtin_difficulty_cache(
    store: Store,
    node_worker: Any,
    chart: dict[str, Any],
    chart_fingerprint: str,
    dimensions: dict[str, dict[str, Any]],
    fragments: dict[str, list[dict[str, Any]]],
    overall_difficulty: float,
    node_fingerprint: str,
) -> int:
    request_batch = getattr(node_worker, "request_batch_parallel", None)
    if not callable(request_batch):
        request_batch = getattr(node_worker, "request_batch", None)
    batch_size = getattr(node_worker, "MAX_BATCH_SIZE", 32)
    if not callable(request_batch) or not isinstance(batch_size, int) or batch_size < 1:
        return 0
    notes_by_id = {str(note["id"]): note for note in chart.get("notes", [])}
    pending_requests: list[tuple[str, str, dict[str, Any] | None]] = []
    pending_keys: set[str] = set()
    cache_probe: list[tuple[str, list[dict[str, Any]], float]] = []
    cache_probe_keys: set[str] = set()
    warmed_count = 0

    def flush() -> None:
        nonlocal warmed_count
        if not pending_requests:
            return
        results = request_batch(pending_requests)
        records: list[tuple[str, str, Any]] = []
        for (cache_key, _), result in zip(pending_request_keys, results):
            if not isinstance(result, dict):
                raise ValueError("难度模块必须返回 RC/LN 数值对象。")
            records.append((
                "difficulty",
                cache_key,
                {
                    "rcValue": _optional_finite_number(
                        result.get("rcValue", result.get("rc")), "RC",
                    ),
                    "lnValue": _optional_finite_number(
                        result.get("lnValue", result.get("ln")), "LN",
                    ),
                },
            ))
        store.put_cache_records(records)
        warmed_count += len(records)
        pending_requests.clear()
        pending_request_keys.clear()
        pending_keys.clear()

    pending_request_keys: list[tuple[str, str]] = []

    def flush_cache_probe() -> None:
        if not cache_probe:
            return
        cached_keys = store.get_cache_many(
            "difficulty",
            [cache_key for cache_key, _, _ in cache_probe],
        )
        for cache_key, notes, origin_ms in cache_probe:
            if cache_key in cached_keys or cache_key in pending_keys:
                continue
            pending_keys.add(cache_key)
            pending_request_keys.append((cache_key, ""))
            pending_requests.append((
                "difficulty",
                _render_notes_at_origin(notes, origin_ms, overall_difficulty),
                {"rate": 1.0},
            ))
            if len(pending_requests) >= batch_size:
                flush()
        cache_probe.clear()
        cache_probe_keys.clear()

    for dimension_id, dimension in dimensions.items():
        for template in fragments.get(dimension_id, []):
            if not template.get("duration_class"):
                continue
            note_ids = [str(note_id) for note_id in template.get("note_ids", [])]
            notes = [notes_by_id[note_id] for note_id in note_ids if note_id in notes_by_id]
            if not notes:
                continue
            origin_ms = float(template["start_ms"])
            inputs, module, parameters = _difficulty_cache_contract(
                notes,
                origin_ms,
                overall_difficulty,
                chart_fingerprint,
                node_fingerprint,
                None,
                None,
                max(0.0, float(template["end_ms"]) - origin_ms),
            )
            cache_key = _stage_cache_key("difficulty", inputs, module, parameters)
            if cache_key not in pending_keys and cache_key not in cache_probe_keys:
                cache_probe.append((cache_key, notes, origin_ms))
                cache_probe_keys.add(cache_key)
            if len(cache_probe) >= 256:
                flush_cache_probe()
    flush_cache_probe()
    flush()
    return warmed_count


def _validate_alignment_coverage(
    alignment: dict[str, Any],
    chart: dict[str, Any],
    alignment_source: str | None = None,
) -> None:
    timing_source = alignment_source or chart.get("source", "")

    def expected_judge_time(note: dict[str, Any], edge: str) -> float:
        chart_time = float(note[edge])
        if str(timing_source).casefold() == "malody":
            return float(round(chart_time))
        return chart_time

    expected_heads = {str(note["id"]) for note in chart.get("notes", [])}
    head_observations = alignment.get("observations")
    if not isinstance(head_observations, list):
        raise ReplayAlignmentError("对齐模块没有返回逐 note 头判观测。")
    observed_heads = [
        observation
        for observation in head_observations
        if isinstance(observation, dict)
    ]
    observed_ids = [str(observation.get("note_id")) for observation in observed_heads]
    if len(observed_ids) != len(set(observed_ids)) or set(observed_ids) != expected_heads:
        raise ReplayAlignmentError(
            "逐 note ACC 观测不完整或存在重复；不能把缺失观测默认为准确命中。"
        )
    expected_tails = {
        str(note["id"])
        for note in chart.get("notes", [])
        if note.get("kind") == "hold"
    }
    tail_observations = alignment.get("hold_tails")
    if not isinstance(tail_observations, list):
        raise ReplayAlignmentError("对齐模块没有返回 hold 尾部状态。")
    tail_ids = [str(observation.get("note_id")) for observation in tail_observations]
    if len(tail_ids) != len(set(tail_ids)) or set(tail_ids) != expected_tails:
        raise ReplayAlignmentError(
            "hold 尾部观测不完整；不能将缺失尾判当作准确命中。"
        )
    notes_by_id = {str(note["id"]): note for note in chart.get("notes", [])}
    for observation in observed_heads:
        note = notes_by_id[str(observation["note_id"])]
        if observation.get("kind") not in {"tap", "hold_head"}:
            raise ReplayAlignmentError("头判观测类型无效。")
        if (observation["kind"] == "hold_head") != (note.get("kind") == "hold"):
            raise ReplayAlignmentError("头判观测类型与谱面 note 不匹配。")
        try:
            lane = int(observation["lane"])
            event_time = float(observation["time_ms"])
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayAlignmentError("头判观测缺少轨道或事件时间。") from error
        if (
            isinstance(observation["lane"], bool)
            or lane != int(note["lane"])
            or not math.isfinite(event_time)
            or event_time != expected_judge_time(note, "start_ms")
        ):
            raise ReplayAlignmentError("头判观测轨道/时间与规范化谱面 note 不匹配。")
    for observation in tail_observations:
        if observation.get("kind") != "hold_tail":
            raise ReplayAlignmentError("hold 尾判观测类型无效。")
        note = notes_by_id[str(observation["note_id"])]
        try:
            lane = int(observation["lane"])
            event_time = float(observation["time_ms"])
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayAlignmentError("hold 尾判观测缺少轨道或事件时间。") from error
        if (
            isinstance(observation["lane"], bool)
            or lane != int(note["lane"])
            or not math.isfinite(event_time)
            or event_time != expected_judge_time(note, "end_ms")
        ):
            raise ReplayAlignmentError("hold 尾判观测轨道/时间与规范化谱面不匹配。")
    for observation in observed_heads + tail_observations:
        matched = observation.get("matched")
        if not isinstance(matched, bool):
            raise ReplayAlignmentError("判定观测必须明确标记 matched 状态。")
        delta = observation.get("delta_ms")
        if matched:
            if (
                delta is None
                or isinstance(delta, bool)
                or not isinstance(delta, (int, float))
                or not math.isfinite(float(delta))
            ):
                raise ReplayAlignmentError("命中观测没有有限 timing delta。")
            event_time = observation.get("event_time_ms")
            chart_time = observation.get("time_ms")
            if (
                isinstance(event_time, bool)
                or not isinstance(event_time, (int, float))
                or not math.isfinite(float(event_time))
                or not isinstance(chart_time, (int, float))
                or float(delta) != float(chart_time) - float(event_time)
            ):
                raise ReplayAlignmentError(
                    "命中观测的 timing delta 与谱面时间减去回放事件时间不一致。"
                )
        elif delta is not None or observation.get("event_time_ms") is not None:
            raise ReplayAlignmentError(
                "未命中观测不得包含回放事件时间或 timing delta。"
            )


def _apply_malody_transformed_hold_tail_rule(
    alignment: dict[str, Any],
    replay: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    mods = {
        str(mod).casefold()
        for mod in (replay.get("mods") or [])
        if isinstance(mod, str)
    }
    if (
        str(replay.get("source", "")).casefold() != "malody"
        or str(replay.get("format", "")).casefold() != "mrv"
        or not mods.intersection({"taps", "holds"})
    ):
        return alignment, False

    return {
        **alignment,
        "hold_tails": [
            {
                **tail,
                "scorable": False,
                "missing_reason": tail.get("missing_reason") or "transformed_hold_mod",
            }
            if isinstance(tail, dict)
            else tail
            for tail in alignment.get("hold_tails", [])
        ],
    }, True


def _accuracy_cache_key(
    alignment_key: str,
    note_ids: list[str],
    scope: str,
    miss_window_ms: int,
    accuracy_module_fingerprint: str,
    module_identity: dict[str, Any] | None = None,
) -> str:
    module_id = "baka-e-lower" if scope == "LN" else "baka-lower"
    module = module_identity or {
        "id": module_id,
        "version": "quadratic-v1",
        "fingerprint": accuracy_module_fingerprint,
    }
    module = {
        **module,
        "accuracy_adapter_fingerprint": _accuracy_adapter_fingerprint(),
    }
    parameters = {"miss_window_ms": miss_window_ms, "include_ln_tails": scope == "LN"}
    return _stage_cache_key(
        "accuracy",
        {"alignment": alignment_key, "note_ids": note_ids},
        module,
        parameters,
        Path(__file__).resolve().parent / "algorithms.py",
    )


def _accuracy_for_fragment(
    store: Store,
    observations: list[dict[str, Any]],
    alignment_key: str,
    note_ids: list[str],
    scope: str,
    miss_window_ms: int,
    accuracy_module_fingerprint: str,
    scorer: Callable[[dict[str, Any]], Any] | None = None,
    module_identity: dict[str, Any] | None = None,
    prefetched_cache: Any | None = None,
    cache_key_override: str | None = None,
    precomputed_value: Any = _NO_PRECOMPUTED_ACCURACY,
    precomputed_cache_miss: bool = False,
) -> float | None:
    module_id = "baka-e-lower" if scope == "LN" else "baka-lower"
    module = module_identity or {
        "id": module_id,
        "version": "quadratic-v1",
        "fingerprint": accuracy_module_fingerprint,
    }
    module = {
        **module,
        "accuracy_adapter_fingerprint": _accuracy_adapter_fingerprint(),
    }
    parameters = {"miss_window_ms": miss_window_ms, "include_ln_tails": scope == "LN"}

    def compute() -> float | None:
        if scope == "LN" and any(
            observation.get("kind") == "hold_tail"
            and observation.get("scorable") is False
            for observation in observations
        ):
            return None
        if scorer is None:
            return baka_accuracy(observations, miss_window_ms, include_ln_tails=scope == "LN")
        raw_value = scorer({
            "observations": observations,
            "miss_window_ms": miss_window_ms,
            "scope": scope,
            "include_ln_tails": scope == "LN",
        })
        value = _optional_finite_number(raw_value, "ACC")
        if value is None or not 0.0 <= value <= 1.0:
            raise ValueError("ACC 模块必须返回 [0, 1] 内的有限比例。")
        return value

    cache_key = cache_key_override or _accuracy_cache_key(
        alignment_key,
        note_ids,
        scope,
        miss_window_ms,
        accuracy_module_fingerprint,
        module,
    )
    if precomputed_value is not _NO_PRECOMPUTED_ACCURACY:
        value = precomputed_value
        if precomputed_cache_miss:
            store.put_cache("accuracy", cache_key, value)
            if prefetched_cache is not None:
                prefetched_cache[cache_key] = value
        return value
    if prefetched_cache is not None and cache_key in prefetched_cache:
        value = prefetched_cache[cache_key]
        if value is CACHE_MISS:
            value = compute()
            store.put_cache("accuracy", cache_key, value)
            prefetched_cache[cache_key] = value
    elif cache_key_override is not None:
        value = store.get_cache("accuracy", cache_key)
        if value is CACHE_MISS:
            value = compute()
            store.put_cache("accuracy", cache_key, value)
    else:
        value, _ = _cached_stage(
            store,
            "accuracy",
            {"alignment": alignment_key, "note_ids": note_ids},
            module,
            parameters,
            compute,
            Path(__file__).resolve().parent / "algorithms.py",
        )
    return value


def _fragment_observations(
    fragment_notes: list[dict[str, Any]],
    aligned: dict[str, Any],
    scope: str,
) -> list[dict[str, Any]]:
    note_ids = {str(note["id"]) for note in fragment_notes}
    observations = [
        observation
        for observation in aligned.get("observations", [])
        if str(observation.get("note_id")) in note_ids
    ]
    if scope == "LN":
        observations.extend(
            observation
            for observation in aligned.get("hold_tails", [])
            if str(observation.get("note_id")) in note_ids
        )
    return observations


def _fragment_observations_from_index(
    fragment_notes: list[dict[str, Any]],
    observations_by_note: dict[str, list[dict[str, Any]]],
    scope: str,
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    for note in fragment_notes:
        note_observations = observations_by_note.get(str(note["id"]), [])
        observations.extend(
            observation
            for observation in note_observations
            if scope == "LN" or observation.get("kind") != "hold_tail"
        )
    return observations


def _hydrate_fragment_for_joined_scoring(
    store: Store,
    fragment: dict[str, Any],
    chart_cache: dict[str, dict[str, Any]],
    alignment_cache: dict[str, dict[str, Any]],
) -> None:
    chart_fingerprint = str(fragment["chart_fingerprint"])
    chart = chart_cache.get(chart_fingerprint)
    if chart is None:
        chart = store.get_cache("chart_transform", chart_fingerprint)
        if chart is CACHE_MISS:
            raise sqlite3.OperationalError("拼接重算所需的谱面缓存暂时不可读取。")
        chart_cache[chart_fingerprint] = chart

    alignment_key = str(fragment["alignment_cache_key"])
    alignment = alignment_cache.get(alignment_key)
    if alignment is None:
        alignment = store.get_cache("alignment", alignment_key)
        if alignment is CACHE_MISS:
            raise sqlite3.OperationalError("拼接重算所需的逐回放对齐缓存暂时不可读取。")
        alignment, _ = _apply_malody_transformed_hold_tail_rule(
            alignment,
            fragment.get("replay_tail_metadata") or {},
        )
        alignment_cache[alignment_key] = alignment

    note_ids = [str(note_id) for note_id in fragment.get("note_ids", [])]
    note_id_set = set(note_ids)
    notes_by_id = {
        str(note["id"]): note
        for note in chart.get("notes", [])
        if str(note.get("id")) in note_id_set
    }
    if len(notes_by_id) != len(note_id_set):
        raise ValueError("拼接重算片段引用了缺失的 note。")
    notes = [notes_by_id[note_id] for note_id in note_ids]
    observations_by_note: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for observation in alignment.get("observations", []) + alignment.get("hold_tails", []):
        observations_by_note[str(observation.get("note_id"))].append(observation)
    observations = _fragment_observations_from_index(
        notes,
        observations_by_note,
        str(fragment["scope"]),
    )
    accuracy_observations, _ = _prepare_accuracy_observations(
        observations,
        str(fragment["scoring_alignment_key"]),
        str(fragment["scope"]),
    )
    fragment["notes"] = notes
    fragment["observations"] = accuracy_observations


def _prepare_accuracy_observations(
    observations: list[dict[str, Any]],
    alignment_key: str,
    scope: str,
) -> tuple[list[dict[str, Any]], str]:
    if scope != "LN":
        return observations, alignment_key

    missed_head_ids = {
        str(observation.get("note_id"))
        for observation in observations
        if observation.get("kind") == "hold_head"
        and observation.get("matched") is False
        and observation.get("delta_ms") is None
        and observation.get("event_time_ms") is None
    }
    scoreable_missed_tail_ids = {
        str(observation.get("note_id"))
        for observation in observations
        if observation.get("kind") == "hold_tail"
        and observation.get("scorable") is False
        and observation.get("matched") is False
        and observation.get("missing_reason") == "hold_head_missed"
        and str(observation.get("note_id")) in missed_head_ids
    }
    if not scoreable_missed_tail_ids:
        return observations, alignment_key

    normalized = [
        {**observation, "scorable": True}
        if (
            observation.get("kind") == "hold_tail"
            and str(observation.get("note_id")) in scoreable_missed_tail_ids
        )
        else observation
        for observation in observations
    ]
    scoring_alignment_key = _digest({
        "alignment": alignment_key,
        "missed_head_tail_policy": inspect.getsource(_prepare_accuracy_observations),
        "missed_head_note_ids": sorted(scoreable_missed_tail_ids),
    })
    return normalized, scoring_alignment_key


def _accuracy_prefetch_alignment_key(
    fragment_notes: list[dict[str, Any]],
    observations_by_note: dict[str, list[dict[str, Any]]],
    alignment_key: str,
    scope: str,
) -> str:
    if scope != "LN":
        return alignment_key
    observations = _fragment_observations_from_index(
        fragment_notes,
        observations_by_note,
        scope,
    )
    return _prepare_accuracy_observations(observations, alignment_key, scope)[1]


def _score_with_baka(
    toolkit: BakaToolkit,
    payload: dict[str, Any],
    *,
    include_ln_tails: bool,
) -> float:
    scored = toolkit.score_observations(
        payload["observations"],
        float(payload["miss_window_ms"]),
        include_ln_tails=include_ln_tails,
    )
    return float(scored["accuracy_fraction"])


@lru_cache(maxsize=1)
def _accuracy_adapter_fingerprint() -> str:
    return _digest({
        "fragment_accuracy": inspect.getsource(_accuracy_for_fragment),
        "fragment_observations": inspect.getsource(_fragment_observations),
        "fragment_observations_from_index": inspect.getsource(_fragment_observations_from_index),
        "baka_score_adapter": inspect.getsource(_score_with_baka),
        "baka_observation_scorer": inspect.getsource(_score_observations_without_event_payload),
        "baka_multi_window_observation_scorer": inspect.getsource(_score_observation_windows_without_event_payload),
        "finite_number_validation": inspect.getsource(_optional_finite_number),
    })


def _scorable_note_count(observations: list[dict[str, Any]]) -> int:
    return len({str(observation["note_id"]) for observation in observations})


def _select_for_dimension(
    fragments: Iterable[dict[str, Any]],
    target_seconds: float,
    duration_class: str,
) -> dict[str, Any]:
    eligible = [
        fragment
        for fragment in fragments
        if fragment.get("duration_class") == duration_class
        or (duration_class == "regular" and fragment.get("duration_class") == "endurance")
    ]
    ordered = sorted(
        eligible,
        key=lambda fragment: (-float(fragment.get("difficulty", 0.0)), str(fragment.get("id", ""))),
    )
    selected: list[dict[str, Any]] = []
    effective_seconds = 0.0
    for fragment in ordered:
        if effective_seconds >= target_seconds:
            break
        selected.append(fragment)
        effective_seconds += float(fragment["duration_seconds"])
    return {
        "ids": [fragment["id"] for fragment in selected],
        "effective_seconds": effective_seconds,
    }


def _validate_selection_difficulty_order(selected: list[dict[str, Any]]) -> None:
    if any(
        float(previous["difficulty"]) < float(current["difficulty"])
        for previous, current in zip(selected, selected[1:])
    ):
        raise ValueError("selector 必须按难度从高到低返回片段。")


def _analysis_segment_detail(
    dimension: dict[str, Any],
    fragment: dict[str, Any],
    miss_window: int,
    accuracy: float,
    custom_fusion_identity: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "id": f"{fragment['id']}:{miss_window}",
        "dimension_id": dimension["id"],
        "parent_id": dimension.get("parent_id"),
        "dimension_level": dimension["level"],
        "category": dimension["label"],
        "scope": dimension["scope"],
        "duration_class": fragment["duration_class"],
        "duration_seconds": fragment["duration_seconds"],
        "timeline_duration_seconds": fragment.get(
            "timeline_duration_seconds", fragment["duration_seconds"],
        ),
        "start_ms": fragment.get("start_ms"),
        "end_ms": fragment.get("end_ms"),
        "difficulty": fragment["difficulty"],
        "accuracy": accuracy * 100.0,
        "score": difficulty_accuracy_score(fragment["difficulty"], accuracy),
        "scorable_note_count": fragment.get("scorable_notes"),
        "window_ms": miss_window,
        "fusion": custom_fusion_identity["id"] if custom_fusion_identity else "weighted",
        "replay_name": fragment["replay_name"],
        "chart_name": fragment["chart_name"],
        "source": fragment["source"],
        "identity_source": fragment.get("identity_source", "replay"),
        "replay_id": fragment["replay_id"],
        "replay_sha256": fragment.get("replay_hash"),
        "trace_replay_ref": fragment.get("trace_replay_key"),
        "chart_hash": fragment["chart_hash"],
        "trace_ref": fragment.get("trace_ref"),
        "selected_for_budgets": [],
        "valid": True,
    }


def _stream_trace_bucket_selection(
    *,
    store: Store,
    trace_storage_id: str,
    dimension: dict[str, Any],
    bucket: str,
    miss_window: int,
    target_seconds: float,
    min_accuracy: float,
    weight_key: str,
    custom_fusion_identity: dict[str, Any] | None,
    trace_observer: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    return _stream_trace_bucket_selections(
        store=store,
        trace_storage_id=trace_storage_id,
        dimension=dimension,
        buckets=(bucket,),
        miss_windows=(miss_window,),
        target_seconds=target_seconds,
        min_accuracy=min_accuracy,
        weight_key=weight_key,
        custom_fusion_identity=custom_fusion_identity,
        trace_observer=trace_observer,
    )[(bucket, miss_window)]


def _stream_trace_bucket_selections(
    *,
    store: Store,
    trace_storage_id: str,
    dimension: dict[str, Any],
    buckets: tuple[str, ...],
    miss_windows: tuple[int, ...],
    target_seconds: float | dict[str, float],
    min_accuracy: float,
    weight_key: str,
    custom_fusion_identity: dict[str, Any] | None,
    trace_observer: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[tuple[str, int], dict[str, Any]]:
    if not miss_windows or not buckets:
        return {}
    states = {
        (bucket, window): {
            "selected": [],
            "candidate_count": 0,
            "eligible_count": 0,
            "unavailable_count": 0,
            "below_count": 0,
            "effective_seconds": 0.0,
            "total_weight": 0.0,
            "difficulty_rank": 0,
            "selection_rank": 0,
        }
        for bucket in buckets
        for window in miss_windows
    }
    detail_batch: list[dict[str, Any]] = []
    selection_batch: list[dict[str, Any]] = []

    def flush_batch() -> None:
        if not detail_batch:
            return
        store.put_analysis_segment_batch(
            trace_storage_id,
            detail_batch,
            selection_batch,
            recompute_selected=False,
        )
        detail_batch.clear()
        selection_batch.clear()

    total_candidates = store.count_analysis_trace_candidates(
        trace_storage_id,
        str(dimension["id"]),
        "all",
        miss_windows[0],
        min_accuracy,
    )["candidate_count"]
    processed_candidates = 0
    last_reported_candidates = 0
    if trace_observer is not None:
        trace_observer("selection_progress", {
            "dimension_id": dimension["id"],
            "scope": dimension["scope"],
            "processed": 0,
            "total": total_candidates,
        })

    for fragment_id, fragment in store.iter_analysis_trace_candidates(
        trace_storage_id,
        str(dimension["id"]),
        "all",
        miss_windows[0],
        None,
    ):
        processed_candidates += 1
        duration_seconds = float(fragment["duration_seconds"])
        weight = float(fragment[weight_key])
        difficulty = float(fragment["difficulty"])
        duration_class = str(fragment["duration_class"])
        matching_buckets = [
            bucket
            for bucket in buckets
            if duration_class == bucket
            or (bucket == "regular" and duration_class == "endurance")
        ]
        for miss_window in miss_windows:
            if len(detail_batch) >= 512 or len(selection_batch) + len(matching_buckets) > 512:
                flush_batch()
            raw_accuracy = fragment.get("accuracy_by_window", {}).get(str(miss_window))
            accuracy = float(raw_accuracy) if raw_accuracy is not None else None
            wrote_detail = False
            detail: dict[str, Any] | None = None
            selected_buckets: list[str] = []
            for bucket in matching_buckets:
                state = states[(bucket, miss_window)]
                state["candidate_count"] += 1
                if accuracy is None:
                    state["unavailable_count"] += 1
                    continue
                if accuracy < min_accuracy:
                    state["below_count"] += 1
                    continue

                state["eligible_count"] += 1
                state["difficulty_rank"] += 1
                before_seconds = state["effective_seconds"]
                budget = (
                    target_seconds[bucket]
                    if isinstance(target_seconds, dict)
                    else target_seconds
                )
                is_selected = before_seconds < budget
                if is_selected:
                    state["selected"].append({**fragment, "scope": dimension["scope"]})
                    state["selection_rank"] += 1
                    state["effective_seconds"] += duration_seconds
                    state["total_weight"] += weight
                    selected_buckets.append(bucket)
                selection = {
                    "segment_id": f"{fragment_id}:{miss_window}",
                    "dimension_id": str(dimension["id"]),
                    "bucket": bucket,
                    "window_ms": miss_window,
                    "difficulty_rank": state["difficulty_rank"],
                    "selected": is_selected,
                }
                if is_selected:
                    selection.update({
                        "reason": None,
                        "difficulty": difficulty,
                        "accuracy": accuracy,
                        "individual_score": difficulty_accuracy_score(difficulty, accuracy),
                        "duration_seconds": duration_seconds,
                        "scorable_note_count": fragment.get("scorable_notes"),
                        "selection_rank": state["selection_rank"],
                        "cumulative_seconds_before": before_seconds,
                        "cumulative_seconds_after": state["effective_seconds"],
                        "weight": weight,
                        "weight_fraction": None,
                    })
                else:
                    selection.update({
                        "reason": "budget_exhausted",
                        "cumulative_seconds_before": before_seconds,
                        "cumulative_seconds_after": before_seconds,
                    })
                selection_batch.append(selection)
                if not wrote_detail:
                    detail = _analysis_segment_detail(
                        dimension,
                        fragment,
                        miss_window,
                        accuracy,
                        custom_fusion_identity,
                    )
                    detail_batch.append(detail)
                    wrote_detail = True
            if detail is not None:
                detail["selected_for_budgets"] = selected_buckets
                if len(detail_batch) >= 512 or len(selection_batch) >= 512:
                    flush_batch()
        if (
            trace_observer is not None
            and processed_candidates - last_reported_candidates >= 256
        ):
            trace_observer("selection_progress", {
                "dimension_id": dimension["id"],
                "scope": dimension["scope"],
                "processed": processed_candidates,
                "total": total_candidates,
            })
            last_reported_candidates = processed_candidates

    if trace_observer is not None and processed_candidates != last_reported_candidates:
        trace_observer("selection_progress", {
            "dimension_id": dimension["id"],
            "scope": dimension["scope"],
            "processed": processed_candidates,
            "total": total_candidates,
        })

    flush_batch()
    results = {}
    for (bucket, miss_window), state in states.items():
        store.update_analysis_selection_weight_fractions(
            trace_storage_id,
            str(dimension["id"]),
            miss_window,
            bucket,
            state["total_weight"],
        )
        results[(bucket, miss_window)] = {
            "candidate_count": state["candidate_count"],
            "eligible_count": state["eligible_count"],
            "unavailable_count": state["unavailable_count"],
            "below_count": state["below_count"],
            "selected": state["selected"],
            "effective_seconds": state["effective_seconds"],
            "total_weight": state["total_weight"],
            "selection_cache_key": None,
        }
    return results


def _joined_notes(selected: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    joined_notes: list[dict[str, Any]] = []
    joined_observations: list[dict[str, Any]] = []
    cursor_ms = 0.0
    for fragment_index, fragment in enumerate(selected):
        segment_start = float(fragment["start_ms"])
        duration_ms = float(
            fragment.get("timeline_duration_seconds", fragment["duration_seconds"])
        ) * 1000.0
        joined_ids = {
            str(note["id"]): f"joined-{fragment_index}-{index}"
            for index, note in enumerate(fragment["notes"])
        }
        for note in fragment["notes"]:
            shift = cursor_ms - segment_start
            source_note_id = str(note["id"])
            joined_notes.append({
                **note,
                "id": joined_ids[source_note_id],
                "source_note_id": source_note_id,
                "start_ms": float(note["start_ms"]) + shift,
                "end_ms": float(note.get("end_ms", note["start_ms"])) + shift,
            })
        for observation in fragment["observations"]:
            source_note_id = str(observation.get("note_id"))
            if source_note_id not in joined_ids:
                raise ValueError("拼接重算观测引用了片段外的 note。")
            joined_observations.append({
                **observation,
                "note_id": joined_ids[source_note_id],
                "source_note_id": source_note_id,
            })
        cursor_ms += duration_ms
    return joined_notes, joined_observations, cursor_ms


def _recompute_joined(
    *,
    store: Store,
    node_worker: Any,
    node_fingerprint: str,
    selected: list[dict[str, Any]],
    scope: str,
    miss_window: int,
    od_weight_by: str = "notes",
    difficulty_calculator: Callable[[dict[str, Any]], Any] | None = None,
    difficulty_module_identity: dict[str, Any] | None = None,
    accuracy_calculator: Callable[[dict[str, Any]], Any] | None = None,
    accuracy_module_identity: dict[str, Any] | None = None,
    trace_sink: Callable[[dict[str, Any]], None] | None = None,
) -> float | None:
    joined_notes, joined_observations, joined_end_ms = _joined_notes(selected)
    if od_weight_by == "notes":
        od_weights = [float(len(fragment["notes"])) for fragment in selected]
    elif od_weight_by == "duration":
        od_weights = [float(fragment["duration_seconds"]) for fragment in selected]
    else:
        raise ValueError("拼接重算 OD 加权只支持 duration 或 notes。")
    total_od_weight = sum(od_weights)
    if total_od_weight <= 0:
        raise ValueError("拼接重算需要正数 OD 加权总量。")
    overall_difficulty = (
        sum(
            float(fragment["overall_difficulty"]) * weight
            for fragment, weight in zip(selected, od_weights)
        )
        / total_od_weight
    )
    joined_difficulty_values = _difficulty_for_notes(
        store,
        node_worker,
        joined_notes,
        0.0,
        overall_difficulty,
        _digest([fragment["chart_fingerprint"] for fragment in selected]),
        node_fingerprint,
        difficulty_calculator,
        difficulty_module_identity,
        end_ms=joined_end_ms,
    )
    joined_difficulty = (
        joined_difficulty_values["rcValue"]
        if scope == "RC"
        else joined_difficulty_values["lnValue"]
    )
    if accuracy_calculator is None:
        joined_accuracy = baka_accuracy(
            joined_observations,
            miss_window,
            include_ln_tails=scope == "LN",
        )
    else:
        joined_accuracy = accuracy_calculator({
            "observations": joined_observations,
            "miss_window_ms": miss_window,
            "scope": scope,
            "include_ln_tails": scope == "LN",
        })
        joined_accuracy = _optional_finite_number(joined_accuracy, "ACC")
        if joined_accuracy is not None and not 0.0 <= joined_accuracy <= 1.0:
            raise ValueError("ACC 模块必须返回 [0, 1] 内的有限比例。")
    score = (
        None if joined_accuracy is None or joined_difficulty is None
        else difficulty_accuracy_score(joined_difficulty, joined_accuracy)
    )
    if trace_sink is not None:
        trace_sink(joined_components(
            selected, od_weights, overall_difficulty, scope, miss_window,
            joined_difficulty_values, joined_accuracy, score,
            len(joined_notes), len(joined_observations), joined_end_ms, od_weight_by,
        ))
    return score


def _parameter_values(configuration: dict[str, Any]) -> dict[str, Any]:
    parameters = configuration.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {}

    def parameter_number(value: Any, label: str) -> float:
        normalized = _optional_finite_number(value, label)
        if normalized is None:
            raise ValueError(f"{label} 必须是有限数值。")
        return normalized

    try:
        min_accuracy = parameter_number(parameters.get("min_accuracy", 90), "ACC 阈值")
        break_gap_seconds = parameter_number(parameters.get("break_gap_seconds", 2), "分段空档")
        minimum_seconds = parameter_number(parameters.get("min_segment_seconds", 5), "最短片段")
        burst_max_seconds = parameter_number(parameters.get("burst_max_seconds", 10), "爆发时长")
        regular_max_seconds = parameter_number(parameters.get("regular_max_seconds", 30), "常规时长")
        raw_difficulty_od = parameters.get("difficulty_od")
        difficulty_od = None if raw_difficulty_od is None else parameter_number(raw_difficulty_od, "难度 OD")
        raw_miss_windows = parameters.get("miss_windows_ms", MISS_WINDOWS_DEFAULT)
        if not isinstance(raw_miss_windows, (list, tuple, set)):
            raise ValueError("Miss 窗口必须是数组。")
        normalized_miss_windows = set()
        for value in raw_miss_windows:
            numeric_window = _optional_finite_number(value, "Miss 窗口")
            if numeric_window is None or not numeric_window.is_integer():
                raise ValueError("Miss 窗口必须是整数。")
            normalized_miss_windows.add(int(numeric_window))
        miss_windows = tuple(sorted(normalized_miss_windows))
    except (TypeError, ValueError) as error:
        raise ValueError("分析参数格式无效。") from error
    if not 0 <= min_accuracy <= 100:
        raise ValueError("ACC 阈值必须位于 0–100%。")
    if break_gap_seconds <= 0 or minimum_seconds < 0 or burst_max_seconds <= minimum_seconds:
        raise ValueError("分段与时长参数不合理。")
    if regular_max_seconds <= burst_max_seconds:
        raise ValueError("常规时长上限必须大于爆发时长上限。")
    if difficulty_od is not None and not math.isfinite(difficulty_od):
        raise ValueError("难度算法 OD 参数必须为有限数值。")
    if difficulty_od is not None and not 0 <= difficulty_od <= 10:
        raise ValueError("难度算法 OD 覆盖必须位于 0–10，或设为 null 使用谱面 OD。")
    if not miss_windows or set(miss_windows) - set(MISS_WINDOWS_DEFAULT):
        raise ValueError("Miss 窗口只支持 50、100、200ms，且至少选择一个。")
    budgets = parameters.get("budgets") or {}
    default_budgets = {
        "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
        "parent": {"burst": 500.0, "regular": 1000.0, "endurance": 1000.0},
    }
    for level, values in default_budgets.items():
        supplied = budgets.get(level) if isinstance(budgets, dict) else None
        if isinstance(supplied, dict):
            for bucket in values:
                values[bucket] = parameter_number(
                    supplied.get(bucket, values[bucket]),
                    f"{level} {bucket} 预算",
                )
        if any(value <= 0 for value in values.values()):
            raise ValueError("时长预算必须大于零。")
    weight_by = str(parameters.get("weight_by", "duration"))
    if weight_by not in {"duration", "notes"}:
        raise ValueError("加权方式只支持 duration 或 notes。")
    joined_od_weight_by = str(parameters.get("joined_od_weight_by", "notes"))
    if joined_od_weight_by not in {"duration", "notes"}:
        raise ValueError("拼接重算 OD 加权只支持 duration 或 notes。")
    return {
        "min_accuracy": min_accuracy / 100.0,
        "break_gap_seconds": break_gap_seconds,
        "minimum_seconds": minimum_seconds,
        "burst_max_seconds": burst_max_seconds,
        "regular_max_seconds": regular_max_seconds,
        "difficulty_od": difficulty_od,
        "miss_windows": miss_windows,
        "budgets": default_budgets,
        "weight_by": weight_by,
        "joined_od_weight_by": joined_od_weight_by,
    }


def _trace_note_summary(notes: list[dict[str, Any]]) -> dict[str, Any]:
    lane_counts: Counter[str] = Counter()
    hold_count = 0
    start_ms: float | None = None
    end_ms: float | None = None
    for note in notes:
        note_start = float(note["start_ms"])
        note_end = float(note.get("end_ms", note["start_ms"]))
        lane_counts[str(note["lane"])] += 1
        hold_count += note.get("kind") == "hold"
        start_ms = note_start if start_ms is None else min(start_ms, note_start)
        end_ms = note_end if end_ms is None else max(end_ms, note_end)
    return {
        "note_count": len(notes),
        "tap_count": len(notes) - hold_count,
        "hold_count": hold_count,
        "lane_counts": dict(lane_counts),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "duration_seconds": (end_ms - start_ms) / 1000.0 if start_ms is not None else 0.0,
    }


def _trace_observation_summary(observations: list[dict[str, Any]]) -> dict[str, Any]:
    deltas_count = 0
    delta_min: float | None = None
    delta_max: float | None = None
    delta_sum = 0.0
    delta_absolute_sum = 0.0
    early_count = 0
    late_count = 0
    matched_count = 0
    unscorable_count = 0
    kind_counts: Counter[str] = Counter()
    category_counts: Counter[str] = Counter()
    missing_reason_counts: Counter[str] = Counter()
    for item in observations:
        matched_count += item.get("matched") is True
        unscorable_count += item.get("scorable") is False
        if item.get("kind") is not None:
            kind_counts[str(item["kind"])] += 1
        if item.get("category") is not None:
            category_counts[str(item["category"])] += 1
        if item.get("missing_reason"):
            missing_reason_counts[str(item["missing_reason"])] += 1
        raw_delta = item.get("delta_ms")
        if (
            isinstance(raw_delta, bool)
            or not isinstance(raw_delta, (int, float))
            or not math.isfinite(raw_delta)
        ):
            continue
        delta = float(raw_delta)
        deltas_count += 1
        delta_sum += delta
        delta_absolute_sum += abs(delta)
        delta_min = delta if delta_min is None else min(delta_min, delta)
        delta_max = delta if delta_max is None else max(delta_max, delta)
        early_count += delta > 0
        late_count += delta < 0
    return {
        "observation_count": len(observations),
        "matched_count": matched_count,
        "unmatched_count": len(observations) - matched_count,
        "unscorable_count": unscorable_count,
        "kind_counts": dict(kind_counts),
        "category_counts": dict(category_counts),
        "missing_reason_counts": dict(missing_reason_counts),
        "delta_ms": {
            "sign": "chart_minus_event",
            "count": deltas_count,
            "min": delta_min,
            "max": delta_max,
            "mean": delta_sum / deltas_count if deltas_count else None,
            "mean_absolute": delta_absolute_sum / deltas_count if deltas_count else None,
            "early_count": early_count,
            "late_count": late_count,
        },
    }


def _trace_chart_dimensions(
    chart: dict[str, Any],
    dimensions: dict[str, dict[str, Any]],
    fragments: dict[str, list[dict[str, Any]]],
    parameters: dict[str, Any],
) -> dict[str, Any]:
    source_summary = _trace_note_summary(chart["notes"])
    notes_by_id = {str(note["id"]): note for note in chart["notes"]}
    result = {}
    for dimension_id, dimension in dimensions.items():
        templates = fragments.get(dimension_id, [])
        retained_note_ids = {
            str(note_id)
            for fragment in templates
            for note_id in fragment["note_ids"]
        }
        retained_summary = _trace_note_summary([
            notes_by_id[note_id]
            for note_id in retained_note_ids
            if note_id in notes_by_id
        ])
        result[dimension_id] = {
            "labels": {
                "intervals_ms": [
                    [interval.start_ms, interval.end_ms] for interval in dimension["intervals"]
                ],
                "merged_interval_count": len(dimension["intervals"]),
                "covered_seconds": sum(
                    interval.end_ms - interval.start_ms for interval in dimension["intervals"]
                ) / 1000.0,
            },
            "sparse_excerpt": {
                "source": source_summary,
                "retained": retained_summary,
                "source_note_count": source_summary["note_count"],
                "retained_note_count": retained_summary["note_count"],
                "removed_note_count": (
                    source_summary["note_count"] - retained_summary["note_count"]
                ),
                "preserves_source_timeline": True,
            },
            "segmentation": {
                "break_gap_seconds": parameters["break_gap_seconds"],
                "minimum_seconds": parameters["minimum_seconds"],
                "burst_max_seconds": parameters["burst_max_seconds"],
                "regular_max_seconds": parameters["regular_max_seconds"],
                "fragment_count": len(templates),
                "rejected_short_count": sum(
                    fragment["duration_class"] is None for fragment in templates
                ),
                "duration_class_counts": dict(Counter(
                    fragment["duration_class"] or "too_short" for fragment in templates
                )),
            },
        }
    return result


def _load_scoring_layout(
    store: Store,
    node_worker: Any,
    chart: dict[str, Any],
    chart_trace: dict[str, Any],
    chart_fingerprint: str,
    classifier_fingerprint: str,
    classifier_module_identity: dict[str, Any],
    classifier: Callable[[dict[str, Any]], Any] | None,
    break_gap_seconds: float,
    minimum_seconds: float,
    burst_max_seconds: float,
    regular_max_seconds: float,
    segmenter_module_identity: dict[str, Any],
    segmenter: Callable[[dict[str, Any]], Any] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    classification = chart_trace.get("stages", {}).get("classification", {})
    cache_key = classification.get("cache_key") if isinstance(classification, dict) else None
    raw_patterns = (
        store.get_cache("classifier", str(cache_key))
        if isinstance(cache_key, str)
        else CACHE_MISS
    )
    if raw_patterns is CACHE_MISS:
        osu_text = _classifier_osu_text(chart)
        raw_patterns, _ = _cached_stage(
            store,
            "classifier",
            {
                "chart": chart_fingerprint,
                "classifier_input": _digest(osu_text),
            },
            classifier_module_identity,
            {"mode": "4k", "raw_intervals": True},
            lambda: _validate_classifier_output(
                classifier({
                    "chart": copy.deepcopy(chart),
                    "osu_text": osu_text,
                    "source": chart.get("source"),
                })
                if classifier is not None
                else node_worker.request("classify", osu_text)
            ),
        )
    raw_patterns = _validate_classifier_output(raw_patterns)
    first_note_ms = float(
        chart.get(
            "classifier_origin_ms",
            min(float(note["start_ms"]) for note in chart["notes"]),
        )
    )
    absolute_patterns = [
        {
            **pattern,
            "start_ms": first_note_ms + float(pattern["start_ms"]),
            "end_ms": first_note_ms + float(pattern["end_ms"]),
        }
        for pattern in raw_patterns
        if isinstance(pattern, dict)
        and isinstance(pattern.get("start_ms"), (int, float))
        and isinstance(pattern.get("end_ms"), (int, float))
    ]
    dimensions = _build_dimension_layout(absolute_patterns)
    fragments = _fragment_cache(
        store,
        chart,
        chart_fingerprint,
        dimensions,
        break_gap_seconds,
        minimum_seconds,
        burst_max_seconds,
        regular_max_seconds,
        segmenter_module_identity,
        segmenter,
    )
    return dimensions, fragments


def _dimension_values(
    *,
    store: Store,
    node_worker: Any,
    node_fingerprint: str,
    dimension: dict[str, Any],
    fragments: Iterable[dict[str, Any]],
    miss_windows: tuple[int, ...],
    parameters: dict[str, Any],
    fusion_ids: list[str],
    min_accuracy: float,
    accuracy_calculators: dict[str, Callable[[dict[str, Any]], Any]],
    accuracy_module_identities: dict[str, dict[str, Any]],
    difficulty_calculator: Callable[[dict[str, Any]], Any] | None,
    difficulty_module_identity: dict[str, Any],
    selector: Callable[[dict[str, Any]], Any] | None,
    selector_module_identity: dict[str, Any],
    custom_fusion: Callable[[dict[str, Any]], Any] | None,
    custom_fusion_identity: dict[str, Any] | None,
    trace_storage_id: str | None = None,
    hydrate_selected_fragments: Callable[[list[dict[str, Any]]], None] | None = None,
    trace_observer: Callable[[str, dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    scope = dimension["scope"]
    target_level = "sub" if dimension["level"] == "sub" else "parent"
    budgets = parameters["budgets"][target_level]
    values: dict[str, Any] = {}
    detail_segments: list[dict[str, Any]] = []
    quality: dict[str, Any] = {}
    displayed_segment_ids: set[str] = set()
    selected_fragment_buckets_by_window: dict[tuple[str, int], set[str]] = defaultdict(set)
    selection_traces: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    stream_trace_selection = bool(trace_storage_id and selector is None)
    streamed_selections = {}
    if stream_trace_selection:
        weight_key = "duration_seconds" if parameters["weight_by"] == "duration" else "scorable_notes"
        streamed_selections = _stream_trace_bucket_selections(
            store=store,
            trace_storage_id=str(trace_storage_id),
            dimension=dimension,
            buckets=("burst", "regular", "endurance"),
            miss_windows=miss_windows,
            target_seconds=budgets,
            min_accuracy=min_accuracy,
            weight_key=weight_key,
            custom_fusion_identity=custom_fusion_identity,
            trace_observer=trace_observer,
        )

    joined_payloads: dict[
        str,
        tuple[list[dict[str, Any]], list[dict[str, Any]]],
    ] = {}

    def hydrate_joined_payloads(selected_fragments: list[dict[str, Any]]) -> None:
        if hydrate_selected_fragments is None:
            return
        pending_by_id: dict[str, dict[str, Any]] = {}
        for fragment in selected_fragments:
            fragment_id = str(fragment["id"])
            notes = fragment.get("notes")
            observations = fragment.get("observations")
            if isinstance(notes, list) and isinstance(observations, list):
                joined_payloads.setdefault(fragment_id, (notes, observations))
            elif fragment_id in joined_payloads:
                fragment["notes"], fragment["observations"] = joined_payloads[fragment_id]
            else:
                pending_by_id.setdefault(fragment_id, fragment)
        if pending_by_id:
            hydrate_selected_fragments(list(pending_by_id.values()))
            for fragment_id, fragment in pending_by_id.items():
                notes = fragment.get("notes")
                observations = fragment.get("observations")
                if isinstance(notes, list) and isinstance(observations, list):
                    joined_payloads[fragment_id] = (notes, observations)
        for fragment in selected_fragments:
            payload = joined_payloads.get(str(fragment["id"]))
            if payload is not None:
                fragment["notes"], fragment["observations"] = payload

    for bucket in ("burst", "regular", "endurance"):
        values[bucket] = {}
        quality[bucket] = {}
        for miss_window in miss_windows:
            weight_key = "duration_seconds" if parameters["weight_by"] == "duration" else "scorable_notes"
            selection_parameters = {
                "target_seconds": budgets[bucket],
                "duration_class": bucket,
                "min_accuracy": min_accuracy,
                "miss_window_ms": miss_window,
                "scope": scope,
            }
            if stream_trace_selection:
                streamed = streamed_selections[(bucket, miss_window)]
                candidate_count = streamed["candidate_count"]
                eligible_count = streamed["eligible_count"]
                rejected_no_accuracy = streamed["unavailable_count"]
                rejected_below_accuracy = streamed["below_count"]
                selected = streamed["selected"]
                effective_seconds = streamed["effective_seconds"]
                total_weight = streamed["total_weight"]
                selection_cache_key = streamed["selection_cache_key"]
            else:
                valid: list[dict[str, Any]] = []
                valid_ids: set[str] = set()
                candidate_count = 0
                rejected_no_accuracy = 0
                rejected_below_accuracy = 0
                signature = hashlib.sha256()
                for fragment in fragments:
                    if not (
                        fragment["duration_class"] == bucket
                        or bucket == "regular" and fragment["duration_class"] == "endurance"
                    ):
                        continue
                    candidate_count += 1
                    accuracy = fragment["accuracy_by_window"].get(str(miss_window))
                    if accuracy is None:
                        rejected_no_accuracy += 1
                        continue
                    if accuracy < min_accuracy:
                        rejected_below_accuracy += 1
                        continue
                    candidate = {
                        "id": str(fragment["id"]),
                        "difficulty": float(fragment["difficulty"]),
                        "accuracy": float(accuracy),
                        "duration_seconds": float(fragment["duration_seconds"]),
                        "scorable_notes": fragment.get("scorable_notes"),
                        "duration_class": fragment["duration_class"],
                    }
                    valid.append(candidate)
                    valid_ids.add(candidate["id"])
                    signature.update(json.dumps({
                        "id": candidate["id"],
                        "duration_seconds": candidate["duration_seconds"],
                        "difficulty": candidate["difficulty"],
                        "accuracy": candidate["accuracy"],
                        "scorable_notes": candidate["scorable_notes"],
                        "duration_class": candidate["duration_class"],
                    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))
                    signature.update(b"\n")
                selection_signature = signature.hexdigest()
                selector_payload = {
                    "fragments": valid,
                    "target_seconds": budgets[bucket],
                    "duration_class": bucket,
                    "min_accuracy": min_accuracy,
                    "miss_window_ms": miss_window,
                    "scope": scope,
                }

                def select_fragments() -> dict[str, Any]:
                    if selector is None:
                        result = _select_for_dimension(valid, budgets[bucket], bucket)
                        return {"ids": result["ids"]}
                    raw_ids = selector(selector_payload)
                    if not isinstance(raw_ids, list) or any(not isinstance(item, str) for item in raw_ids):
                        raise ValueError("selector 必须返回由片段 ID 组成的列表。")
                    if len(raw_ids) != len(set(raw_ids)):
                        raise ValueError("selector 不得返回重复片段 ID。")
                    if set(raw_ids) - valid_ids:
                        raise ValueError("selector 返回了不属于当前有效候选集的片段 ID。")
                    return {"ids": raw_ids}

                selection, selection_cache_key = _cached_stage(
                    store,
                    "selection",
                    {"candidate_fragments": selection_signature},
                    selector_module_identity,
                    selection_parameters,
                    select_fragments,
                    Path(__file__).resolve().parent / "algorithms.py" if selector is None else None,
                )
                selection_ids = selection.get("ids")
                if not isinstance(selection_ids, list) or len(selection_ids) != len(set(selection_ids)):
                    raise ValueError("selection cache 中片段 ID 列表无效。")
                if set(selection_ids) - valid_ids:
                    raise ValueError("selection cache 引用了当前候选集外的片段。")
                selected_ids = set(selection_ids)
                selected_by_id: dict[str, dict[str, Any]] = {}
                for fragment in fragments:
                    fragment_id = str(fragment["id"])
                    if fragment_id in selected_ids:
                        selected_by_id[fragment_id] = {
                            **fragment,
                            "scope": scope,
                        }
                if len(selected_by_id) != len(selection_ids):
                    raise ValueError("selector 选择的片段在当前候选数据中缺失。")
                selected = [selected_by_id[identifier] for identifier in selection_ids]
                _validate_selection_difficulty_order(selected)
                for fragment in selected:
                    selected_fragment_buckets_by_window[(str(fragment["id"]), miss_window)].add(bucket)
                if sum(fragment["duration_seconds"] for fragment in selected[:-1]) >= budgets[bucket]:
                    raise ValueError("selector 只能在预算尚未满足时加入整个片段，不得继续超额选择。")
                effective_seconds = sum(float(fragment["duration_seconds"]) for fragment in selected)
                valid.sort(key=lambda fragment: (-float(fragment["difficulty"]), str(fragment["id"])))
                difficulty_ranks = {fragment["id"]: rank for rank, fragment in enumerate(valid, start=1)}
                selected_positions = {}
                cumulative_seconds = 0.0
                total_weight = sum(float(fragment[weight_key]) for fragment in selected)
                for rank, fragment in enumerate(selected, start=1):
                    selected_positions[fragment["id"]] = {
                        "selection_rank": rank,
                        "cumulative_seconds_before": cumulative_seconds,
                        "cumulative_seconds_after": cumulative_seconds + float(fragment["duration_seconds"]),
                        "weight": float(fragment[weight_key]),
                        "weight_fraction": float(fragment[weight_key]) / total_weight if total_weight else None,
                    }
                    cumulative_seconds += float(fragment["duration_seconds"])
                for candidate in valid:
                    position = selected_positions.get(candidate["id"])
                    accuracy = float(candidate["accuracy"])
                    selection_traces[(candidate["id"], miss_window)].append({
                        "bucket": bucket,
                        "window_ms": miss_window,
                        "difficulty_rank": difficulty_ranks[candidate["id"]],
                        "selected": position is not None,
                        "reason": None if position is not None else "not_selected_by_selector",
                        "difficulty": candidate["difficulty"],
                        "accuracy": accuracy,
                        "individual_score": difficulty_accuracy_score(
                            candidate["difficulty"], accuracy,
                        ),
                        "duration_seconds": candidate["duration_seconds"],
                        "scorable_note_count": candidate.get("scorable_notes"),
                        **(position or {
                            "selection_rank": None,
                            "cumulative_seconds_before": None,
                            "cumulative_seconds_after": None,
                            "weight": None,
                            "weight_fraction": None,
                        }),
                    })
                eligible_count = len(valid)
            coverage = summarize_coverage(effective_seconds, budgets[bucket])
            quality[bucket][str(miss_window)] = {
                **coverage,
                "candidate_segments": candidate_count,
                "eligible_segments": eligible_count,
                "selected_segments": len(selected),
                "selected_replay_count": len({
                    fragment["replay_hash"]
                    for fragment in selected
                    if isinstance(fragment.get("replay_hash"), str) and fragment["replay_hash"]
                }),
                "selected_chart_count": len({fragment["chart_hash"] for fragment in selected}),
                "selected_replay_ids": sorted({
                    fragment["replay_hash"]
                    for fragment in selected
                    if isinstance(fragment.get("replay_hash"), str) and fragment["replay_hash"]
                }),
                "selected_chart_hashes": sorted({fragment["chart_hash"] for fragment in selected}),
                "rejected_no_accuracy": rejected_no_accuracy,
                "rejected_below_accuracy": rejected_below_accuracy,
                "rejected_low_accuracy": rejected_below_accuracy,
                "rejected_unavailable_accuracy": rejected_no_accuracy,
                "not_selected_by_budget": eligible_count - len(selected),
                "selection_cache_key": selection_cache_key,
                "selection_module": selector_module_identity,
            }
            if trace_observer is not None:
                trace_observer("selection", {
                    "dimension_id": dimension["id"],
                    "scope": scope,
                    "bucket": bucket,
                    "window_ms": miss_window,
                    "candidate_count": candidate_count,
                    "eligible_count": eligible_count,
                    "selected_count": len(selected),
                    "rejected_no_accuracy": rejected_no_accuracy,
                    "rejected_below_accuracy": rejected_below_accuracy,
                    "not_selected_by_budget": eligible_count - len(selected),
                    "effective_seconds": effective_seconds,
                    "target_seconds": budgets[bucket],
                })
            selected_payload = [
                {
                    "difficulty": fragment["difficulty"],
                    "accuracy": fragment["accuracy_by_window"][str(miss_window)],
                    "duration_seconds": fragment["duration_seconds"],
                    "scorable_notes": fragment["scorable_notes"],
                }
                for fragment in selected
            ]
            weighted_value: float | None = None
            fusion_cache_keys: dict[str, str] = {}
            if "weighted-mean" in fusion_ids or custom_fusion is not None:
                weighted_value, weighted_cache_key = _cached_stage(
                    store,
                    "fusion_weighted",
                    {
                        "selected": [
                            (
                                fragment["id"],
                                fragment["difficulty"],
                                fragment["accuracy_by_window"][str(miss_window)],
                                fragment["duration_seconds"],
                                fragment["scorable_notes"],
                            )
                            for fragment in selected
                        ],
                    },
                    {"id": "weighted-mean", "version": "1.1.0"},
                    {
                        "weight_by": parameters["weight_by"],
                        "miss_window_ms": miss_window,
                        "accuracy_anchor": 0.95,
                        "score_formula": "difficulty+abs(difficulty)*(accuracy/0.95-1)",
                    },
                    lambda: weighted_fusion(selected_payload, parameters["weight_by"]),
                    Path(__file__).resolve().parent / "algorithms.py",
                )
                fusion_cache_keys["weighted"] = weighted_cache_key
            custom_value: float | None = None
            if custom_fusion is not None and custom_fusion_identity is not None:
                custom_value, custom_cache_key = _cached_stage(
                    store,
                    "fusion_custom",
                    {
                        "selected": [
                            (
                                fragment["id"],
                                fragment["difficulty"],
                                fragment["accuracy_by_window"][str(miss_window)],
                                fragment["duration_seconds"],
                                fragment["scorable_notes"],
                            )
                            for fragment in selected
                        ],
                    },
                    custom_fusion_identity,
                    {"weight_by": parameters["weight_by"], "miss_window_ms": miss_window, "scope": scope},
                    lambda: _optional_finite_number(
                        custom_fusion({
                            "fragments": selected_payload,
                            "weight_by": parameters["weight_by"],
                            "miss_window_ms": miss_window,
                            "scope": scope,
                        }),
                        "fusion",
                    ),
                )
                fusion_cache_keys[custom_fusion_identity["id"]] = custom_cache_key
            recomputed_value: float | None = None
            recomputed_components: dict[str, Any] = {}
            if "recompute-joined" in fusion_ids and selected:
                if hydrate_selected_fragments is not None:
                    hydrate_joined_payloads(selected)
                recomputed_value, recomputed_cache_key = _cached_stage(
                    store,
                    "fusion_recomputed",
                    {
                        "selected": [
                            {
                                "id": fragment["id"],
                                "notes": [
                                    (note["id"], note["lane"], note["start_ms"], note.get("end_ms"))
                                    for note in fragment["notes"]
                                ],
                                "observations": fragment["observations"],
                                "duration_seconds": fragment["duration_seconds"],
                                "timeline_duration_seconds": fragment.get(
                                    "timeline_duration_seconds",
                                    fragment["duration_seconds"],
                                ),
                                "overall_difficulty": fragment["overall_difficulty"],
                            }
                            for fragment in selected
                        ],
                    },
                    {
                        "id": "recompute-joined",
                        "version": "1.1.0",
                        "node_fingerprint": node_fingerprint,
                        "difficulty_module": difficulty_module_identity,
                        "accuracy_module": accuracy_module_identities.get(scope),
                        "baka_fingerprint": _source_digest([Path(__file__).resolve().parent / "algorithms.py"]),
                    },
                    {
                        "miss_window_ms": miss_window,
                        "scope": scope,
                        "od_weight_by": parameters["joined_od_weight_by"],
                    },
                    lambda: _recompute_joined(
                        store=store,
                        node_worker=node_worker,
                        node_fingerprint=node_fingerprint,
                        selected=selected,
                        scope=scope,
                        miss_window=miss_window,
                        od_weight_by=parameters["joined_od_weight_by"],
                        difficulty_calculator=difficulty_calculator,
                        difficulty_module_identity=difficulty_module_identity,
                        accuracy_calculator=accuracy_calculators.get(scope),
                        accuracy_module_identity=accuracy_module_identities.get(scope),
                        trace_sink=recomputed_components.update,
                    ),
                    Path(__file__).resolve().parent / "pipeline.py",
                )
                fusion_cache_keys["recomputed"] = recomputed_cache_key
                if recomputed_components:
                    store.put_cache("fusion_recomputed_trace", recomputed_cache_key, recomputed_components)
                else:
                    saved_components = store.get_cache("fusion_recomputed_trace", recomputed_cache_key)
                    if isinstance(saved_components, dict):
                        recomputed_components = saved_components

            window_values = {
                "weighted": weighted_value,
                "recomputed": recomputed_value,
            }
            if custom_fusion is not None and custom_fusion_identity is not None:
                window_values[custom_fusion_identity["id"]] = custom_value
            values[bucket][str(miss_window)] = window_values
            selected_notes_available = all(
                isinstance(fragment.get("notes"), list)
                for fragment in selected
            )
            quality[bucket][str(miss_window)]["fusion_trace"] = {
                "weight_by": parameters["weight_by"],
                "total_weight": total_weight,
                "selected_timeline_seconds": sum(
                    float(fragment.get("timeline_duration_seconds", fragment["duration_seconds"]))
                    for fragment in selected
                ),
                "selected_note_count": (
                    sum(len(fragment["notes"]) for fragment in selected)
                    if selected_notes_available
                    else None
                ),
                "values": window_values,
                "cache_keys": fusion_cache_keys,
                "formula": (
                    "difficulty+abs(difficulty)*(accuracy/0.95-1)"
                    if "weighted-mean" in fusion_ids
                    else None
                ),
                "fusion_modules": [
                    custom_fusion_identity
                    if custom_fusion_identity is not None and fusion_id == custom_fusion_identity["id"]
                    else {"id": fusion_id, "version": "1.1.0"}
                    for fusion_id in fusion_ids
                ],
                "joined_components_available": bool(recomputed_components),
                "joined_components": recomputed_components or None,
                "joined_components_missing_reason": (
                    None if recomputed_components else
                    "拼接重算缓存只保存最终分值，未保存重算难度和 ACC 的独立分量。"
                    if "recompute-joined" in fusion_ids else "未选择拼接重算。"
                ),
            }
            if trace_observer is not None:
                trace_observer("fusion", {
                    "dimension_id": dimension["id"],
                    "scope": scope,
                    "bucket": bucket,
                    "window_ms": miss_window,
                    "fusion_ids": list(fusion_ids),
                    "available_values": {
                        key: value for key, value in window_values.items() if value is not None
                    },
                    "unavailable_values": [
                        key for key, value in window_values.items() if value is None
                    ],
                })
            if stream_trace_selection:
                continue
            for fragment in fragments:
                if str(fragment["id"]) not in valid_ids:
                    continue
                acc_value = fragment["accuracy_by_window"].get(str(miss_window))
                reason = None
                if acc_value is None:
                    reason = "无法计算 ACC"
                elif acc_value < min_accuracy:
                    reason = "ACC 低于筛选阈值"
                if reason is not None:
                    continue
                detail_id = f"{fragment['id']}:{miss_window}"
                if detail_id in displayed_segment_ids:
                    continue
                displayed_segment_ids.add(detail_id)
                detail_segments.append({
                    "id": detail_id,
                    "dimension_id": dimension["id"],
                    "parent_id": dimension.get("parent_id"),
                    "dimension_level": dimension["level"],
                    "category": dimension["label"],
                    "scope": scope,
                    "duration_class": fragment["duration_class"],
                    "duration_seconds": fragment["duration_seconds"],
                    "timeline_duration_seconds": fragment.get(
                        "timeline_duration_seconds",
                        fragment["duration_seconds"],
                    ),
                    "start_ms": fragment.get("start_ms"),
                    "end_ms": fragment.get("end_ms"),
                    "difficulty": fragment["difficulty"],
                    "accuracy": None if acc_value is None else acc_value * 100.0,
                    "score": None if acc_value is None else difficulty_accuracy_score(
                        fragment["difficulty"],
                        acc_value,
                    ),
                    "window_ms": miss_window,
                    "fusion": custom_fusion_identity["id"] if custom_fusion_identity else "weighted",
                    "replay_name": fragment["replay_name"],
                    "chart_name": fragment["chart_name"],
                    "source": fragment["source"],
                    "identity_source": fragment.get("identity_source", "replay"),
                    "replay_id": fragment["replay_id"],
                    "replay_sha256": fragment.get("replay_hash"),
                    "trace_replay_ref": fragment.get("trace_replay_key"),
                    "chart_hash": fragment["chart_hash"],
                    "trace_ref": fragment.get("trace_ref"),
                    "_fragment_id": fragment["id"],
                    "valid": True,
                })

    for segment in detail_segments:
        fragment_id = str(segment["_fragment_id"])
        segment["selection_trace"] = selection_traces.get(
            (fragment_id, int(segment["window_ms"])), []
        )
        selected_buckets = selected_fragment_buckets_by_window.get(
            (str(segment.pop("_fragment_id")), int(segment["window_ms"])),
            set(),
        )
        segment["selected_for_budgets"] = [
            bucket
            for bucket in ("burst", "regular", "endurance")
            if bucket in selected_buckets
        ]

    return {"values": values, "quality": quality}, detail_segments


def run_player_analysis(
    *,
    store: Store,
    node_worker: Any,
    module_registry: Any,
    trusted_modules: dict[str, Any],
    scan: dict[str, Any],
    player: dict[str, Any],
    configuration: dict[str, Any],
    progress: Callable[[int, str], None] | None = None,
    trace_progress: Callable[[dict[str, Any]], None] | None = None,
    resume_workflow: dict[str, Any] | None = None,
    trace_storage_id: str | None = None,
) -> dict[str, Any]:
    trace_storage_id = str(trace_storage_id).strip() if trace_storage_id else None
    trace_store = store
    if trace_storage_id:
        if not isinstance(resume_workflow, dict):
            trace_store.delete_analysis_trace_records(trace_storage_id)
        trace: dict[str, Any] = {
            "schema_version": 1,
            "storage_id": trace_storage_id,
            "replays": _AnalysisTraceMap(trace_store, trace_storage_id, "replay"),
            "charts": _AnalysisTraceMap(trace_store, trace_storage_id, "chart"),
            "fragments": _AnalysisTraceMap(trace_store, trace_storage_id, "fragment"),
        }
    else:
        trace = {
            "schema_version": 1,
            "replays": {},
            "charts": {},
            "fragments": {},
        }

    def trace_payload() -> dict[str, Any]:
        if trace_storage_id:
            for kind in ("replays", "charts", "fragments"):
                trace[kind].flush()
        return (
            {"schema_version": 1, "storage_id": trace_storage_id}
            if trace_storage_id
            else trace
        )
    phase_ids = (
        "input_filter", "chart_parse", "replay_parse", "alignment", "classification",
        "labels", "segmentation", "accuracy", "difficulty", "selection", "fusion",
    )
    resume_checkpoint_stage = (
        resume_workflow.get("resume_checkpoint_stage")
        if isinstance(resume_workflow, dict)
        else None
    )
    resume_from_scoring = (
        isinstance(resume_checkpoint_stage, str)
        and resume_checkpoint_stage in phase_ids
        and phase_ids.index(resume_checkpoint_stage) >= phase_ids.index("accuracy")
    )
    resume_from_selection = (
        resume_from_scoring
        and isinstance(resume_checkpoint_stage, str)
        and phase_ids.index(resume_checkpoint_stage) >= phase_ids.index("selection")
    )
    phase_states = {
        phase: {
            "stage": phase,
            "status": "pending",
            "unit": (
                "replay"
                if phase in {"input_filter", "chart_parse", "replay_parse", "alignment"}
                else "chart_variant"
                if phase in {"classification", "labels", "segmentation"}
                else "fragment_window"
                if phase == "accuracy"
                else "fragment"
                if phase == "difficulty"
                else "dimension_bucket_window"
            ),
            "processed": 0,
            "total": None,
            "rejected": 0,
            "rejection_reasons": {},
        }
        for phase in phase_ids
    }
    resumable_phases = {
        "input_filter", "chart_parse", "replay_parse", "alignment",
        "classification", "labels", "segmentation", "accuracy", "difficulty",
    }
    reused_phases: set[str] = set()
    if isinstance(resume_workflow, dict):
        previous_stages = {
            str(stage.get("stage")): stage
            for stage in resume_workflow.get("stages", [])
            if isinstance(stage, dict) and isinstance(stage.get("stage"), str)
        }
        for phase in resumable_phases:
            previous = previous_stages.get(phase)
            if previous is None:
                continue
            if previous.get("status") not in {"completed", "reused"}:
                if resume_from_scoring and phase in {"accuracy", "difficulty"}:
                    phase_states[phase].update({
                        key: previous[key]
                        for key in (
                            "unit", "processed", "total", "rejected", "rejection_reasons", "last_item"
                        )
                        if key in previous
                    })
                    phase_states[phase]["status"] = "running"
                continue
            phase_states[phase].update({
                key: previous[key]
                for key in ("unit", "processed", "total", "rejected", "rejection_reasons", "last_item")
                if key in previous
            })
            phase_states[phase]["status"] = "reused"
            reused_phases.add(phase)
        for phase in ("selection", "fusion"):
            phase_states[phase]["status"] = "pending"
    cache_missed_phases: set[str] = set()

    def record_resume_cache_miss(phase: str) -> None:
        if phase in cache_missed_phases:
            return
        cache_missed_phases.add(phase)
        if phase_states[phase]["status"] == "reused":
            if resume_from_scoring:
                return
            phase_states[phase]["status"] = "running"
            phase_states[phase]["processed"] = 0
            phase_states[phase]["rejected"] = 0
            phase_states[phase]["rejection_reasons"] = {}
            reused_phases.discard(phase)
            publish_trace()

    if reused_phases:
        store = _ResumeCacheStore(store, reused_phases, record_resume_cache_miss)
    active_phase = "input_filter"
    activity_context: dict[str, Any] = {}
    last_reported_progress: float | None = None
    last_persisted_stage_progress = time.monotonic() - 2.0
    last_persisted_progress_value: float | None = None
    last_trace_snapshot_time = time.monotonic() - TRACE_SNAPSHOT_INTERVAL_SECONDS

    def publish_trace(status: str = "running") -> dict[str, Any]:
        nonlocal last_trace_snapshot_time
        workflow = {
            "schema_version": 1,
            "status": status,
            "current_stage": active_phase,
            "current_item": activity_snapshot(active_phase, activity_context, trace),
            "stages": [
                {**state, "rejection_reasons": dict(state["rejection_reasons"])}
                for state in phase_states.values()
            ],
        }
        if trace_progress is not None:
            trace_progress(workflow)
        last_trace_snapshot_time = time.monotonic()
        return workflow

    def update_phase(
        phase: str,
        *,
        processed: int = 0,
        rejected: int = 0,
        total: int | None = None,
        rejection_reason: str | None = None,
        rejection_reasons: dict[str, int] | None = None,
        status: str | None = None,
    ) -> None:
        nonlocal active_phase, last_persisted_stage_progress, last_persisted_progress_value
        active_phase = phase
        state = phase_states[phase]
        if phase in reused_phases:
            return
        if state["status"] == "pending":
            state["status"] = "running"
        state["processed"] += processed
        state["rejected"] += rejected
        if total is not None:
            state["total"] = total
        reasons = state["rejection_reasons"]
        if rejection_reason:
            reasons[rejection_reason] = reasons.get(rejection_reason, 0) + rejected
        for reason, count in (rejection_reasons or {}).items():
            if count:
                reasons[reason] = reasons.get(reason, 0) + count
        if status is not None:
            state["status"] = status
        snapshot = activity_snapshot(phase, activity_context, trace)
        if snapshot is not None:
            state["last_item"] = snapshot
        now = time.monotonic()
        if status is not None or now - last_trace_snapshot_time >= TRACE_SNAPSHOT_INTERVAL_SECONDS:
            publish_trace()
        if (
            progress is not None
            and phase in {"accuracy", "difficulty"}
            and last_reported_progress is not None
            and now - last_persisted_stage_progress >= 2.0
        ):
            processed_count = state["processed"] + state["rejected"]
            progress(
                last_reported_progress,
                f"計算片段难度与 ACC {processed_count}/{state.get('total') or '…'}",
            )
            last_persisted_stage_progress = time.monotonic()
            last_persisted_progress_value = float(last_reported_progress)

    def finish_phase(phase: str, total: int | None = None) -> None:
        nonlocal active_phase
        active_phase = phase
        state = phase_states[phase]
        if total is not None and phase not in reused_phases:
            state["total"] = total
        state["status"] = (
            "reused"
            if phase in reused_phases and phase not in cache_missed_phases
            else "completed"
        )
        publish_trace()

    def stage_progress(progress_value: int, message: str) -> None:
        nonlocal last_reported_progress, last_persisted_stage_progress, last_persisted_progress_value
        if progress is not None:
            if isinstance(resume_workflow, dict) and progress_value < 100:
                resume_progress = resume_workflow.get("resume_progress")
                if isinstance(resume_progress, (int, float)) and not isinstance(resume_progress, bool):
                    resume_progress = min(max(float(resume_progress), 0.0), 99.0)
                    progress_value = resume_progress + (
                        min(max(float(progress_value), 0.0), 100.0)
                        * (100.0 - resume_progress)
                        / 100.0
                    )
                else:
                    progress_value = 78 + min(max(float(progress_value), 0.0), 100.0) * 0.22
            now = time.monotonic()
            if progress_value < 100 and last_persisted_progress_value is not None:
                progress_delta = abs(float(progress_value) - last_persisted_progress_value)
                if (
                    now - last_persisted_stage_progress < PROGRESS_PERSIST_INTERVAL_SECONDS
                    and progress_delta < 0.25
                ):
                    return
            publish_trace()
            progress(progress_value, message)
            last_reported_progress = progress_value
            last_persisted_stage_progress = now
            last_persisted_progress_value = float(progress_value)

    params = _parameter_values(configuration)
    module_selection = configuration.get("module_selection") or {}
    if not isinstance(module_selection, dict):
        module_selection = {}
    supplied_module_parameters = configuration.get("module_parameters")
    if not isinstance(supplied_module_parameters, dict):
        supplied_module_parameters = {}
    scan_module_config = scan.get("module_config")
    if not isinstance(scan_module_config, dict):
        scan_module_config = {}
    scan_module_selection = scan_module_config.get("module_selection")
    if not isinstance(scan_module_selection, dict):
        scan_module_selection = {}
    scan_module_parameters = scan_module_config.get("module_parameters")
    if not isinstance(scan_module_parameters, dict):
        scan_module_parameters = {}
    parser_modules: dict[str, dict[str, Any]] = {}
    scanned_parser_snapshots = scan_module_config.get("modules")
    if not isinstance(scanned_parser_snapshots, dict):
        scanned_parser_snapshots = {}
    for stage, default_id in (
        ("replay_parser", "auto-replay-parser"),
        ("chart_parser", "auto-chart-parser"),
    ):
        selected_parser = str(module_selection.get(stage, default_id))
        scanned_parser = str(scan_module_selection.get(stage, default_id))
        if selected_parser != scanned_parser:
            raise ValueError(f"{stage} 模块在扫描后发生变化，请重新扫描以使用所选解析器。")
        parser_modules[stage] = resolve_stage_module(
            module_registry,
            trusted_modules,
            node_worker,
            stage,
            scanned_parser,
            scan_module_parameters.get(scanned_parser, {}),
        )
        scanned_snapshot = scanned_parser_snapshots.get(stage)
        if (
            isinstance(scanned_snapshot, dict)
            and scanned_snapshot.get("fingerprint")
            != parser_modules[stage]["snapshot"].get("fingerprint")
            and not parser_modules[stage].get("builtin", False)
        ):
            raise ValueError(f"{stage} 模块源码在扫描后发生变化，请重新扫描。")
        requested_parser_parameters = supplied_module_parameters.get(selected_parser, {})
        scanned_parser_parameters = scan_module_parameters.get(scanned_parser, {})
        if requested_parser_parameters is None:
            requested_parser_parameters = {}
        if scanned_parser_parameters is None:
            scanned_parser_parameters = {}
        if not isinstance(requested_parser_parameters, dict):
            raise ValueError("解析模块参数必须是对象。")
        if not isinstance(scanned_parser_parameters, dict):
            raise ValueError("解析模块参数必须是对象。")
        parameters_match = (
            _parser_parameter_maps_match(
                requested_parser_parameters,
                scanned_parser_parameters,
            )
            if selected_parser in supplied_module_parameters
            else not scanned_parser_parameters
        )
        if not parameters_match:
            raise ValueError(f"{stage} 模块参数在扫描后发生变化，请重新扫描。")
    builtin_modules = {
        "alignment": "replay-alignment",
        "segmenter": "note-gap-segmenter",
        "selector": "difficulty-rank-truncate",
        "classifier": "rework-pattern",
        "difficulty": "fixed-density",
        "rc_accuracy": "baka-lower",
        "ln_accuracy": "baka-e-lower",
        "fusion": {"weighted-mean", "recompute-joined"},
    }
    available_modules = {
        module["id"]: module
        for module in module_registry.list_modules(trusted_modules)
    }
    custom_modules: dict[str, dict[str, Any]] = {}
    for stage in (
        "alignment",
        "segmenter",
        "selector",
        "classifier",
        "difficulty",
        "rc_accuracy",
        "ln_accuracy",
        "fusion",
    ):
        selected_id = str(module_selection.get(
            stage,
            "weighted-mean" if stage == "fusion" else builtin_modules[stage],
        ))
        builtin = (
            selected_id in builtin_modules[stage]
            if isinstance(builtin_modules[stage], set)
            else selected_id == builtin_modules[stage]
        )
        if builtin:
            continue
        definition = available_modules.get(selected_id)
        if definition is None or definition.get("stage") != stage:
            raise ValueError(f"当前 {stage} 模块未受信任或阶段不匹配：{selected_id}")
        loaded_plugin = module_registry.load_module(selected_id, trusted_modules)
        if str(definition.get("language", "")).casefold() in {"javascript", "js"}:
            if not isinstance(loaded_plugin, dict) or not loaded_plugin.get("entrypoint_path"):
                raise ValueError(f"JavaScript 模块 {selected_id} 没有安全的入口路径。")
            entrypoint = str(loaded_plugin["entrypoint_path"])
            source_fingerprint = str(loaded_plugin["source_sha256"])
            runner = lambda payload, path=entrypoint, fingerprint=source_fingerprint: node_worker.request_custom_module(
                path,
                payload,
                fingerprint,
            )
        else:
            runner = getattr(loaded_plugin, "run", None)
            if not callable(runner):
                raise ValueError(f"自定义模块 {selected_id} 必须提供 run(payload) 函数。")
        module_parameter_values = _validate_custom_module_parameters(
            definition.get("parameters", {}),
            supplied_module_parameters.get(selected_id, {}),
        )
        trust_record = trusted_modules.get(selected_id, {})
        custom_modules[stage] = {
            "id": selected_id,
            "run": lambda payload, run=runner, values=module_parameter_values: run({
                **payload,
                "parameters": values,
            }),
            "identity": {
                "id": selected_id,
                "version": definition.get("version", "unknown"),
                "source_sha256": trust_record.get("source_sha256"),
                "manifest_sha256": trust_record.get("manifest_sha256"),
                "parameters": module_parameter_values,
            },
            "parameter_values": module_parameter_values,
        }
    selected_fusion = str(module_selection.get("fusion", "weighted-mean"))
    compare_fusion = bool(configuration.get("compare_fusion"))
    custom_fusion = custom_modules.get("fusion")
    fusion_ids = ["weighted-mean", "recompute-joined"] if compare_fusion and custom_fusion is None else [
        selected_fusion if selected_fusion in FUSION_IDS or custom_fusion is not None else "weighted-mean"
    ]
    if selected_fusion == "recompute-joined" and not compare_fusion:
        fusion_ids = ["recompute-joined"]

    manual_player_selection = player.get("identity_selection") == "manual"
    selected_player_keys = (
        list(player["original_player_keys"])
        if manual_player_selection
        else [player.get("key")]
    )
    if scan.get("inventory_storage_id"):
        requested_replay_count, _ = store.count_scan_items(
            str(scan["inventory_storage_id"]),
            selected_player_keys,
            eligible_only=True,
        )
    else:
        requested_replay_count = int(player.get("replay_count") or 0)
        if requested_replay_count <= 0 and isinstance(scan.get("items"), (list, tuple)):
            requested_replay_count = sum(1 for _ in _selected_player_items(scan, player))
    if requested_replay_count <= 0:
        raise ValueError("所选玩家没有合格且已匹配谱面的回放。")
    selected_items = _selected_player_items(scan, player)
    policy_snapshot = configuration.get("exclusion_policy") or exclusion_settings(store)
    replay_blacklist = {
        str(entry["replay_sha256"]).casefold()
        for entry in store.list_replay_blacklist()
    }
    chart_blacklist = {
        str(entry["chart_hash"]).casefold()
        for entry in store.list_chart_blacklist()
    }
    blacklisted_hashes: list[str] = []
    chart_blocked_replay_count = 0
    chart_blocked_hashes: list[str] = []
    filtered_replay_count = 0
    input_filtered_replay_count = 0
    policy_excluded_replays = 0
    if "input_filter" not in reused_phases:
        phase_states["input_filter"].update({
            "status": "running",
            "processed": 0,
            "total": requested_replay_count,
            "rejected": 0,
            "rejection_reasons": {},
        })
    publish_trace()
    for phase in ("chart_parse", "replay_parse", "alignment"):
        if phase not in reused_phases:
            phase_states[phase]["total"] = requested_replay_count

    classifier_fingerprint = (
        custom_modules["classifier"]["identity"]["source_sha256"]
        if "classifier" in custom_modules
        else _node_source_fingerprint(node_worker, ("parser", "patterns"))
    )
    difficulty_fingerprint = (
        custom_modules["difficulty"]["identity"]["source_sha256"]
        if "difficulty" in custom_modules
        else _node_source_fingerprint(node_worker, ("fixedDensity", "parser"))
    )
    ensure_source_fingerprint = getattr(node_worker, "ensure_source_fingerprint", None)
    if callable(ensure_source_fingerprint):
        ensure_source_fingerprint(_digest({
            "classifier": classifier_fingerprint,
            "difficulty": difficulty_fingerprint,
            "parser_modules": {
                stage: module["identity"]
                for stage, module in parser_modules.items()
            },
            "custom_modules": {
                stage: {
                    "id": module["identity"].get("id"),
                    "source_sha256": module["identity"].get("source_sha256"),
                    "manifest_sha256": module["identity"].get("manifest_sha256"),
                }
                for stage, module in custom_modules.items()
            },
        }))
    node_fingerprint = difficulty_fingerprint or "custom-difficulty"
    alignment_source_path = Path(__file__).resolve().parent / "alignment.py"
    osu_alignment_source_path = Path(__file__).resolve().parent / "adapters" / "osu_stable.py"
    toolkit = BakaToolkit()
    alignment_source_fingerprint = _source_digest([alignment_source_path])
    custom_alignment_identity = custom_modules.get("alignment", {}).get("identity")
    malody_alignment_module = custom_alignment_identity or {
        "id": "replay-alignment",
        "version": "2.3.0",
        "source_sha256": alignment_source_fingerprint,
    }
    alignment_modules_by_source = {
        "malody": malody_alignment_module,
    }
    if custom_alignment_identity is not None:
        alignment_modules_by_source["osu"] = custom_alignment_identity

    def alignment_module_for_source(source: str) -> dict[str, Any]:
        if source == "osu" and source not in alignment_modules_by_source:
            alignment_modules_by_source[source] = {
                "id": "replay-alignment",
                "version": "2.3.0",
                "source_sha256": _digest({
                    "local_alignment": alignment_source_fingerprint,
                    "stable_adapter": _source_digest([osu_alignment_source_path]),
                    "authorized_matcher": toolkit.fingerprint(),
                }),
            }
        return alignment_modules_by_source[source]

    alignment_results = _DiskBackedSequence(
        store.database_path.parent,
        "malody-alignment-queue-",
    )
    replay_rejection_details: list[dict[str, str]] = []
    replay_rejection_count = 0
    raw_scan_exclusions = scan.get("exclusions")
    scan_exclusions = (
        {str(reason): int(count) for reason, count in raw_scan_exclusions.items()}
        if isinstance(raw_scan_exclusions, dict)
        else {}
    )
    raw_scan_exclusion_units = scan.get("exclusion_units")
    scan_exclusion_units = (
        {str(reason): str(unit) for reason, unit in raw_scan_exclusion_units.items()}
        if isinstance(raw_scan_exclusion_units, dict)
        else {}
    )
    exclusions: dict[str, int] = {}
    exclusion_units: dict[str, str] = {}

    def record_exclusion(reason: str, unit: str, count: int = 1) -> None:
        exclusions[reason] = exclusions.get(reason, 0) + count
        exclusion_units[reason] = unit

    def reject_replay(item: dict[str, Any], error: Exception) -> str:
        nonlocal replay_rejection_count
        replay_rejection_count += 1
        replay_path = Path(str(item.get("replay_path", "")))
        chart_path = Path(str(item.get("chart_path", "")))
        reason_text = str(error).strip() or type(error).__name__
        for source_path in (replay_path, chart_path):
            try:
                resolved_path = str(source_path.resolve())
            except OSError:
                resolved_path = str(source_path)
            for path_text in {str(source_path), resolved_path, source_path.name}:
                reason_text = re.sub(
                    re.escape(path_text),
                    source_path.name,
                    reason_text,
                    flags=re.IGNORECASE,
                )
        record_exclusion("回放对齐或谱面分析失败", "回放")
        safe_reason = _bounded_rejection_text(
            reason_text,
            MAX_REJECTION_REASON_LENGTH,
        ) or type(error).__name__
        replay_rejection_details.append({
            "replay": _bounded_rejection_text(
                replay_path.name,
                MAX_REJECTION_FILENAME_LENGTH,
            ) or "未知回放",
            "chart": _bounded_rejection_text(
                chart_path.name,
                MAX_REJECTION_FILENAME_LENGTH,
            ) or "未知谱面",
            "reason": safe_reason,
        })
        return safe_reason

    def unrecord_exclusion_counts(counts: dict[str, int]) -> None:
        for reason, count in counts.items():
            remaining = exclusions.get(reason, 0) - count
            if remaining > 0:
                exclusions[reason] = remaining
            else:
                exclusions.pop(reason, None)
                exclusion_units.pop(reason, None)

    total_items = requested_replay_count
    if (
        isinstance(resume_workflow, dict)
        and resume_from_scoring
        and any(phase in reused_phases for phase in (
            "input_filter", "chart_parse", "replay_parse", "alignment",
            "classification", "labels", "segmentation",
        ))
    ):
        last_reported_progress = float(resume_workflow.get("resume_progress", 78.0))
    saved_chart_variants: set[str] = set()
    chart_parse_cache = _ChartParseLRU()
    calculation_chart_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
    malody_mod_chart_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
    processed_chart_fingerprints: set[str] = set()
    node_source_hash = classifier_fingerprint
    algorithms_source_fingerprint = _source_digest([
        Path(__file__).resolve().parent / "algorithms.py"
    ])
    player_sources = player.get("sources")
    if not isinstance(player_sources, (list, tuple, set)) or not player_sources:
        player_sources = [player.get("source")]
    source_types = {str(source).casefold() for source in player_sources}
    default_accuracy_fingerprint = _digest({
        "quadratic_implementation": algorithms_source_fingerprint,
        "authorized_baka_scoring": toolkit.scoring_fingerprint(
            include_osu_parser=source_types != {"malody"},
        ),
        "local_accuracy_adapter": _accuracy_adapter_fingerprint(),
    })
    accuracy_calculators = {
        scope: custom_modules[stage]["run"]
        for scope, stage in (("RC", "rc_accuracy"), ("LN", "ln_accuracy"))
        if stage in custom_modules
    }
    accuracy_module_identities = {
        scope: custom_modules[stage]["identity"]
        for scope, stage in (("RC", "rc_accuracy"), ("LN", "ln_accuracy"))
        if stage in custom_modules
    }
    for scope, module_id in (("RC", "baka-lower"), ("LN", "baka-e-lower")):
        if scope not in accuracy_calculators:
            include_tails = scope == "LN"

            def score_with_baka(payload: dict[str, Any], tails: bool = include_tails) -> float:
                return _score_with_baka(
                    toolkit,
                    payload,
                    include_ln_tails=tails,
                )

            accuracy_calculators[scope] = score_with_baka
            accuracy_module_identities[scope] = {
                "id": module_id,
                "version": "authorized-lowercase-quadratic",
                "source_sha256": default_accuracy_fingerprint,
            }
    accuracy_module_fingerprints = {
        "RC": (
            custom_modules["rc_accuracy"]["identity"]["source_sha256"]
            if "rc_accuracy" in custom_modules
            else default_accuracy_fingerprint
        ),
        "LN": (
            custom_modules["ln_accuracy"]["identity"]["source_sha256"]
            if "ln_accuracy" in custom_modules
            else default_accuracy_fingerprint
        ),
    }
    difficulty_calculator = custom_modules.get("difficulty", {}).get("run")
    difficulty_module_identity = custom_modules.get("difficulty", {}).get("identity")
    segmenter = custom_modules.get("segmenter", {}).get("run")
    selector = custom_modules.get("selector", {}).get("run")
    resume_from_persisted_candidates = bool(
        resume_from_selection
        and trace_storage_id
        and selector is None
    )
    segmenter_module_identity = custom_modules.get("segmenter", {}).get("identity") or {
        "id": "note-gap-segmenter",
        "version": "1.0.0",
        "source_sha256": algorithms_source_fingerprint,
    }
    selector_module_identity = custom_modules.get("selector", {}).get("identity") or {
        "id": "difficulty-rank-truncate",
        "version": "1.0.0",
        "source_sha256": hashlib.sha256(
            inspect.getsource(_select_for_dimension).encode("utf-8")
        ).hexdigest(),
    }
    classifier_module_identity = custom_modules.get("classifier", {}).get("identity") or {
        "id": "rework-pattern",
        "fingerprint": classifier_fingerprint,
    }
    if resume_from_persisted_candidates:
        previous_stages = {
            str(stage.get("stage")): stage
            for stage in resume_workflow.get("stages", [])
            if isinstance(stage, dict) and isinstance(stage.get("stage"), str)
        }
        input_stage = previous_stages.get("input_filter", {})
        alignment_stage = previous_stages.get("alignment", {})
        filtered_replay_count = int(input_stage.get("processed") or 0)
        input_filtered_replay_count = int(input_stage.get("rejected") or 0)
        input_rejections = input_stage.get("rejection_reasons", {})
        if not isinstance(input_rejections, dict):
            input_rejections = {}
        chart_blocked_replay_count = int(input_rejections.get("global_chart_blacklist") or 0)
        alignment_rejections = alignment_stage.get("rejection_reasons", {})
        if not isinstance(alignment_rejections, dict):
            alignment_rejections = {}
        policy_excluded_replays = sum(
            int(count or 0)
            for reason, count in alignment_rejections.items()
            if "vibro" in str(reason).casefold()
        )
        for stage in previous_stages.values():
            reasons = stage.get("rejection_reasons", {})
            if not isinstance(reasons, dict):
                continue
            unit = str(stage.get("unit") or "回放")
            for reason, count in reasons.items():
                if count:
                    record_exclusion(str(reason), unit, int(count))

    for index, item in enumerate(
        () if resume_from_persisted_candidates else selected_items
    ):
        replay_hash = str(item.get("replay_hash") or "").casefold()
        if replay_hash and replay_hash in replay_blacklist:
            blacklisted_hashes.append(replay_hash)
            input_filtered_replay_count += 1
            trace["replays"][replay_hash] = {
                "replay_sha256": replay_hash,
                "status": "excluded",
                "rejection": {"stage": "input_filter", "reason": "global_replay_blacklist"},
                "stages": {},
            }
            continue
        chart_hash = str(item.get("chart_hash") or "").casefold()
        if chart_hash and chart_hash in chart_blacklist:
            chart_blocked_replay_count += 1
            if replay_hash:
                chart_blocked_hashes.append(replay_hash)
            input_filtered_replay_count += 1
            trace["replays"][replay_hash or str(item.get("replay_path"))] = {
                "replay_sha256": replay_hash or None,
                "file_name": Path(str(item.get("replay_path") or "")).name,
                "chart_hash": chart_hash,
                "status": "excluded",
                "rejection": {"stage": "input_filter", "reason": "global_chart_blacklist"},
                "stages": {},
            }
            continue
        filtered_replay_count += 1
        replay_path = Path(item["replay_path"])
        chart_path = Path(item["chart_path"])
        trace_replay_key = (
            (
                f"{index:08d}:{replay_hash[:16]}"
                if replay_hash
                else f"{index:08d}:unhashed"
            )
            if trace_storage_id
            else replay_hash or f"unhashed-{index}"
        )
        prior_replay_trace = trace["replays"].get(trace_replay_key) if trace_storage_id else None
        if resume_from_scoring and trace_storage_id and replay_hash and not isinstance(prior_replay_trace, dict):
            traced = store.get_analysis_replay_trace_by_sha256(trace_storage_id, replay_hash)
            if traced is not None:
                trace_replay_key, prior_replay_trace = traced
        prior_rejection = (
            prior_replay_trace.get("rejection")
            if isinstance(prior_replay_trace, dict)
            else None
        )
        prior_rejection = prior_rejection if isinstance(prior_rejection, dict) else {}
        prior_rejection_stage = str(prior_rejection.get("stage") or "")
        prior_rejection_reason = str(prior_rejection.get("reason") or "此前记录为已排除")
        if resume_from_scoring and trace_storage_id:
            try:
                restored = _restore_traced_alignment_item(
                    item=item,
                    trace=trace,
                    trace_replay_key=trace_replay_key,
                    replay_trace=prior_replay_trace,
                    custom_alignment=custom_modules.get("alignment"),
                    alignment_source_path=alignment_source_path,
                )
                if restored is None and scan.get("inventory_storage_id"):
                    restored = _restore_cached_alignment_item(
                        store=store,
                        scan_id=str(scan["inventory_storage_id"]),
                        item=item,
                        index=index,
                        parser_modules=parser_modules,
                        alignment_modules_by_source=alignment_modules_by_source,
                        custom_alignment=custom_modules.get("alignment"),
                        classifier_module_identity=classifier_module_identity,
                        parameters=params,
                        alignment_source_path=alignment_source_path,
                    )
            except Exception:
                restored = None
            if (
                restored is None
                and isinstance(prior_replay_trace, dict)
                and prior_replay_trace.get("status") in {"rejected", "excluded"}
                and prior_rejection_stage in phase_ids
                and phase_ids.index(prior_rejection_stage) < phase_ids.index("accuracy")
            ):
                if prior_replay_trace.get("status") == "excluded":
                    policy_excluded_replays += 1
                    record_exclusion(prior_rejection_reason, "回放")
                else:
                    replay_rejection_count += 1
                    record_exclusion("回放对齐或谱面分析失败", "回放")
                update_phase(
                    prior_rejection_stage,
                    rejected=1,
                    rejection_reason=prior_rejection_reason,
                )
                stage_progress(
                    10 + (index + 1) / total_items * 25,
                    f"复用已保存排除项 {index + 1}/{total_items}",
                )
                continue
            if restored is None and isinstance(prior_replay_trace, dict):
                raise sqlite3.OperationalError(
                    f"续算缺少已保存的谱面/回放/对齐缓存：{Path(str(item.get('replay_path') or '')).name}"
                )
            if restored is not None:
                aligned_item, restored_chart_trace, restored_replay_trace = restored
                chart_fingerprint = str(aligned_item["chart_fingerprint"])
                current_chart_trace = trace["charts"].get(chart_fingerprint)
                if isinstance(current_chart_trace, dict):
                    restored_chart_trace = {
                        **restored_chart_trace,
                        **current_chart_trace,
                        "stages": {
                            **restored_chart_trace.get("stages", {}),
                            **current_chart_trace.get("stages", {}),
                        },
                    }
                replay_trace_key = str(aligned_item["trace_replay_key"])
                current_replay_trace = trace["replays"].get(replay_trace_key)
                if isinstance(current_replay_trace, dict):
                    restored_replay_trace = {
                        **current_replay_trace,
                        **restored_replay_trace,
                        "fragment_refs": current_replay_trace.get("fragment_refs", []),
                        "stages": {
                            **current_replay_trace.get("stages", {}),
                            **restored_replay_trace.get("stages", {}),
                        },
                    }
                trace["charts"][chart_fingerprint] = restored_chart_trace
                trace["replays"].set_current(replay_trace_key, restored_replay_trace)
                alignment_results.append(aligned_item)
                saved_chart_variants.add(chart_fingerprint)
                processed_chart_fingerprints.add(chart_fingerprint)
                aligned = (
                    None
                    if resume_from_selection and restored_replay_trace.get("status") == "completed"
                    else store.get_cache("alignment", aligned_item["alignment_cache_key"])
                )
                if isinstance(aligned, dict):
                    aligned, _ = _apply_malody_transformed_hold_tail_rule(
                        aligned,
                        aligned_item["replay_tail_metadata"],
                    )
                    for tail in aligned.get("hold_tails", []):
                        if not isinstance(tail, dict) or tail.get("scorable", True) is not False:
                            continue
                        if tail.get("missing_reason") == "hold_head_missed":
                            continue
                        record_exclusion(
                            f"LN 尾判无法可靠重建：{tail.get('missing_reason') or '尾判证据不足'}",
                            "LN 尾判",
                        )
                stage_progress(
                    10 + (index + 1) / total_items * 25,
                    f"复用已完成阶段缓存 {index + 1}/{total_items}",
                )
                continue
        replay_trace = {
            "replay_sha256": replay_hash or None,
            "file_name": replay_path.name,
            "source": item.get("source"),
            "format": item.get("format"),
            "replay_path": str(replay_path),
            "chart_path": str(chart_path),
            "chart_hash": item.get("chart_hash"),
            "chart_ref": None,
            "status": "processing",
            "fragment_id_scheme": (
                "composite-v1"
                if trace_storage_id and not isinstance(resume_workflow, dict)
                else "legacy-sha256-v1"
            ),
            "stages": {},
        }
        replay_trace["trace_key"] = trace_replay_key
        if trace_storage_id:
            trace["replays"].set_current(trace_replay_key, replay_trace)
        else:
            trace["replays"][trace_replay_key] = replay_trace
        chart_fingerprint: str | None = None
        chart_trace: dict[str, Any] | None = None
        chart_trace_dirty = False
        activity_context.clear()
        activity_context["replay_ref"] = trace_replay_key
        current_replay_stage = "chart_parse"
        try:
            chart, chart_input_fingerprint, chart_parse_key = _load_chart(
                store,
                chart_path,
                parser_modules["chart_parser"],
                chart_parse_cache,
            )
            parsed_chart_summary = _trace_note_summary(chart.get("notes", []))
            parsed_chart_hash = chart.get("chart_hash")
            replay_trace["stages"]["chart_parse"] = {
                "available": True,
                "module": parser_modules["chart_parser"]["identity"],
                "cache_key": chart_parse_key,
                "input_sha256": chart_input_fingerprint,
                "chart_hash": parsed_chart_hash,
                "key_count": chart.get("key_count"),
                "mode": chart.get("mode"),
                "overall_difficulty": chart.get("overall_difficulty"),
                "notes": parsed_chart_summary,
            }
            update_phase("chart_parse", processed=1)
            current_replay_stage = "replay_parse"
            replay, replay_fingerprint, replay_parse_key = _load_replay(
                store,
                replay_path,
                parser_modules["replay_parser"],
            )
            replay_trace.update({
                "source": replay.get("source"),
                "format": replay.get("format"),
                "player_name": replay.get("player_name"),
                "user_id": replay.get("user_id"),
            })
            replay_trace["stages"]["replay_parse"] = {
                "available": True,
                "module": parser_modules["replay_parser"]["identity"],
                "cache_key": replay_parse_key,
                "file_sha256": replay_fingerprint,
                "source": replay.get("source"),
                "format": replay.get("format"),
                "chart_hash": replay.get("chart_hash"),
                "player_name": replay.get("player_name"),
                "user_id": replay.get("user_id"),
                "mods": [
                    str(mod)
                    for mod in replay.get("mods", [])
                    if isinstance(mod, (str, int, float)) and not isinstance(mod, bool)
                ],
                "record_count": (
                    len(replay["records"]) if isinstance(replay.get("records"), list) else None
                ),
                "frame_count": (
                    len(replay["frames"]) if isinstance(replay.get("frames"), list) else None
                ),
            }
            update_phase("replay_parse", processed=1)
            current_replay_stage = "alignment"
            chart_fingerprint = _digest([chart_input_fingerprint, chart_parse_key])
            replay = _validate_scanned_replay(item, replay, replay_fingerprint, player)
            if str(replay.get("chart_hash", "")).casefold() != str(chart.get("chart_hash", "")).casefold():
                raise ReplayAlignmentError("回放哈希在扫描后发生变化，谱面配对已失效。")

            transform_identity = None
            if replay.get("source") == "malody" and replay.get("format") == "mrv":
                transform_identity = malody_mod_transform_cache_identity(replay)
                if transform_identity is not None:
                    chart_fingerprint = _transformed_chart_fingerprint(
                        chart_fingerprint,
                        transform_identity,
                    )

            alignment_chart_fingerprint = chart_fingerprint
            playback_rate = malody_playback_rate(replay)
            if playback_rate != 1.0:
                chart_fingerprint = _digest({
                    "chart": alignment_chart_fingerprint,
                    "playback_time_transform": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
                    "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
                    "playback_rate": playback_rate,
                })
            cached_chart_transform: Any = CACHE_MISS
            calculation_chart = calculation_chart_cache.get(chart_fingerprint)
            if calculation_chart is None:
                cached_chart_transform = _load_chart_transform(store, chart_fingerprint, chart)
                if isinstance(cached_chart_transform, dict):
                    calculation_chart = cached_chart_transform
                    if isinstance(cached_chart_transform.get("malody_mod_transform"), dict):
                        chart["malody_mod_transform"] = cached_chart_transform["malody_mod_transform"]
                else:
                    if transform_identity is not None:
                        chart = _cached_malody_mod_chart(
                            chart,
                            _digest([chart_input_fingerprint, chart_parse_key]),
                            replay,
                            malody_mod_chart_cache,
                        )
                    calculation_chart = scale_malody_chart_timeline(chart, playback_rate)
                calculation_chart_cache[chart_fingerprint] = calculation_chart
                if len(calculation_chart_cache) > 2:
                    calculation_chart_cache.popitem(last=False)
            else:
                calculation_chart_cache.move_to_end(chart_fingerprint)

            if chart_fingerprint not in saved_chart_variants:
                if not isinstance(cached_chart_transform, dict):
                    store.put_cache(
                        "chart_transform",
                        chart_fingerprint,
                        _chart_transform_cache_value(calculation_chart),
                    )
                saved_chart_variants.add(chart_fingerprint)
            chart_trace = trace["charts"].get(chart_fingerprint)
            if chart_trace is None:
                chart_trace = {
                    "chart_ref": chart_fingerprint,
                    "chart_hash": parsed_chart_hash,
                    "stages": {},
                    "dimensions": {},
                }
                trace["charts"].setdefault(chart_fingerprint, chart_trace)
                chart_trace_dirty = True
            if "chart_parse" not in chart_trace["stages"]:
                chart_trace["stages"]["chart_parse"] = {
                    "available": True,
                    "module": parser_modules["chart_parser"]["identity"],
                    "cache_key": chart_parse_key,
                    "input_sha256": chart_input_fingerprint,
                    "chart_hash": parsed_chart_hash,
                    "key_count": chart.get("key_count"),
                    "mode": chart.get("mode"),
                    "overall_difficulty": chart.get("overall_difficulty"),
                    "notes": parsed_chart_summary,
                }
                chart_trace_dirty = True
            if "chart_transform" not in chart_trace["stages"]:
                chart_trace["stages"]["chart_transform"] = {
                    "available": True,
                    "cache_key": chart_fingerprint,
                    "mod_transform": chart.get("malody_mod_transform"),
                    "playback_rate": playback_rate,
                    "playback_time_transform": (
                        {
                            "id": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
                            "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
                        }
                        if playback_rate != 1.0 else None
                    ),
                    "notes_after_transform": _trace_note_summary(calculation_chart["notes"]),
                }
                chart_trace_dirty = True
            replay_trace["chart_ref"] = chart_fingerprint
            custom_alignment = custom_modules.get("alignment")
            if custom_alignment is not None:
                alignment_cache_module = custom_alignment["identity"]

                def compute_alignment() -> dict[str, Any]:
                    return custom_alignment["run"]({
                        "chart": copy.deepcopy(calculation_chart),
                        "replay": replay,
                        "source": replay.get("source"),
                    })
            elif replay.get("source") == "malody":
                alignment_cache_module = alignment_modules_by_source["malody"]

                def compute_alignment() -> dict[str, Any]:
                    if replay.get("format") == "mr":
                        return align_malody_legacy_replay(calculation_chart, replay)
                    return align_malody_key_replay(
                        calculation_chart,
                        replay,
                        mod_transforms={
                            "chart_transformed": isinstance(
                                chart.get("malody_mod_transform"), dict
                            ),
                            "source_lane_mapping": (
                                (chart.get("malody_mod_transform") or {})
                                .get("lane_mapping", {})
                                .get("source_to_play_lane")
                            ) if isinstance(chart.get("malody_mod_transform"), dict) else None,
                        },
                    )

            else:
                alignment_cache_module = alignment_module_for_source("osu")

                def compute_alignment() -> dict[str, Any]:
                    raw_match = toolkit.align_osu_replay(
                        chart_path,
                        replay_path,
                    )
                    return align_osu_stable_replay(calculation_chart, replay, raw_match)

            timing_delta_rule = None
            if custom_alignment is None:
                timing_delta_rule = (
                    MALODY_ALIGNMENT_RULE_VERSION
                    if replay.get("source") == "malody"
                    else OSU_STABLE_ALIGNMENT_RULE_VERSION
                )

            validate_alignment_source = (
                toolkit.validate_alignment_source_snapshot
                if replay.get("source") == "osu" and custom_alignment is None
                else None
            )
            alignment_resume = isinstance(resume_workflow, dict)
            aligned, alignment_cache_key, alignment_cache_hit = _cached_alignment_stage(
                store,
                {
                    "replay": replay_parse_key,
                    "chart": chart_parse_key,
                    "transformed_chart": chart_fingerprint,
                    "source": replay.get("source"),
                    "legacy_confirmation": item.get("legacy_confirmation"),
                    "identity_source": item.get("identity_source", "replay"),
                },
                alignment_cache_module,
                {
                    "format": "canonical-1",
                    "timing_delta_rule": timing_delta_rule,
                    "mod_transform_version": MALODY_MOD_TRANSFORM_VERSION
                    if replay.get("source") == "malody"
                    else None,
                    **({
                        "playback_time_transform": {
                            "id": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
                            "version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
                            "rate": playback_rate,
                        },
                    } if playback_rate != 1.0 else {}),
                },
                compute_alignment,
                None if custom_alignment is not None else alignment_source_path,
                validate_alignment_source,
                skip_cached_validation=alignment_resume,
            )
            alignment_key = alignment_cache_key
            if not isinstance(aligned, dict):
                raise ReplayAlignmentError("对齐模块必须返回 observation 对象。")
            aligned, suppress_hold_tails = _apply_malody_transformed_hold_tail_rule(
                aligned,
                replay,
            )
            if suppress_hold_tails:
                alignment_key = _digest([
                    alignment_key,
                    "malody-mrv-taps-holds-hold-tail-unscorable-v1",
                ])
            if not (alignment_resume and alignment_cache_hit):
                _validate_alignment_coverage(
                    aligned,
                    calculation_chart,
                    alignment_source=str(replay.get("source", "")),
                )
            replay_trace["stages"]["alignment"] = {
                "available": True,
                "module": alignment_cache_module,
                "cache_key": alignment_key,
                "rule_version": timing_delta_rule,
                "playback_rate": playback_rate,
                "validated": aligned.get("validated", True),
                "head_observations": _trace_observation_summary(
                    aligned.get("observations", [])
                ),
                "hold_tail_observations": _trace_observation_summary(
                    aligned.get("hold_tails", [])
                ),
            }
            replay_trace["status"] = "aligned"
            update_phase("alignment", processed=1)
            if policy_snapshot["exclude_vibro"]:
                chart_tags, _ = _cached_stage(
                    store, "chart_metadata_tags",
                    {"file_sha256": chart_input_fingerprint},
                    {"id": "chart-metadata-tags", "version": "1.0.0"},
                    {}, lambda: read_chart_tags(chart_path),
                )
                replay_trace["stages"]["chart_parse"]["metadata_tags"] = chart_tags
                if vibro_labels({**chart, "tags": chart_tags}):
                    raise ChartPolicyExclusion("Vibro 标签谱面")

            chart_id = chart_fingerprint
            if chart_id not in processed_chart_fingerprints:
                chart_trace_dirty = True
                current_replay_stage = "classification"
                osu_text = _classifier_osu_text(calculation_chart)
                classify = custom_modules.get("classifier", {}).get("run")
                raw_patterns, classifier_cache_key = _cached_stage(
                    store,
                    "classifier",
                    {
                        "chart": chart_fingerprint,
                        "classifier_input": _digest(osu_text),
                    },
                    classifier_module_identity,
                    {"mode": "4k", "raw_intervals": True},
                    lambda: _validate_classifier_output(
                        classify({
                            "chart": copy.deepcopy(calculation_chart),
                            "osu_text": osu_text,
                            "source": calculation_chart.get("source"),
                        })
                        if classify is not None
                        else node_worker.request("classify", osu_text)
                    ),
                )
                raw_patterns = _validate_classifier_output(raw_patterns)
                if policy_snapshot["exclude_vibro"] and vibro_labels(chart, raw_patterns):
                    raise ChartPolicyExclusion("Vibro 标签谱面")
                first_note_ms = float(
                    calculation_chart.get(
                        "classifier_origin_ms",
                        min(float(note["start_ms"]) for note in calculation_chart["notes"]),
                    )
                )
                absolute_patterns = [
                    {
                        **pattern,
                        "start_ms": first_note_ms + float(pattern["start_ms"]),
                        "end_ms": first_note_ms + float(pattern["end_ms"]),
                    }
                    for pattern in raw_patterns
                    if isinstance(pattern, dict)
                    and isinstance(pattern.get("start_ms"), (int, float))
                    and isinstance(pattern.get("end_ms"), (int, float))
                ]
                chart_trace["stages"]["classification"] = {
                    "available": True,
                    "module": classifier_module_identity,
                    "cache_key": classifier_cache_key,
                    "mode": "4k",
                    "raw_intervals": True,
                    "interval_count": len(absolute_patterns),
                    "family_counts": dict(Counter(
                        str(pattern.get("family", "unknown"))
                        for pattern in absolute_patterns
                    )),
                    "subtype_counts": dict(Counter(
                        str(pattern.get("subtype") or "untyped")
                        for pattern in absolute_patterns
                    )),
                }
                update_phase("classification", processed=1)
                current_replay_stage = "labels"
                dimensions = _build_dimension_layout(absolute_patterns)
                update_phase("labels", processed=1)
                current_replay_stage = "segmentation"
                fragments = _fragment_cache(
                    store,
                    calculation_chart,
                    chart_fingerprint,
                    dimensions,
                    params["break_gap_seconds"],
                    params["minimum_seconds"],
                    params["burst_max_seconds"],
                    params["regular_max_seconds"],
                    segmenter_module_identity,
                    segmenter,
                )
                chart_trace["dimensions"] = _trace_chart_dimensions(
                    calculation_chart,
                    dimensions,
                    fragments,
                    params,
                )
                chart_trace["stages"]["labels"] = {
                    "available": True,
                    "dimension_count": len(dimensions),
                    "dimensions": [
                        {
                            "dimension_id": dimension_id,
                            "label": dimension["label"],
                            "level": dimension["level"],
                            "scope": dimension["scope"],
                            "interval_count": len(dimension["intervals"]),
                        }
                        for dimension_id, dimension in dimensions.items()
                    ],
                }
                duration_class_counts = Counter(
                    fragment["duration_class"] or "too_short"
                    for dimension_fragments in fragments.values()
                    for fragment in dimension_fragments
                )
                chart_trace["stages"]["segmentation"] = {
                    "available": True,
                    "module": segmenter_module_identity,
                    "break_gap_seconds": params["break_gap_seconds"],
                    "minimum_seconds": params["minimum_seconds"],
                    "burst_max_seconds": params["burst_max_seconds"],
                    "regular_max_seconds": params["regular_max_seconds"],
                    "fragment_count": sum(map(len, fragments.values())),
                    "duration_class_counts": dict(duration_class_counts),
                }
                update_phase("segmentation", processed=1)
                processed_chart_fingerprints.add(chart_id)

            alignment_results.append({
                "item": item,
                "trace_replay_key": trace_replay_key,
                "chart_fingerprint": chart_fingerprint,
                "playback_rate": playback_rate,
                "alignment_key": alignment_key,
                "alignment_cache_key": alignment_cache_key,
                "replay_tail_metadata": {
                    "source": replay.get("source"),
                    "format": replay.get("format"),
                    "mods": replay.get("mods"),
                },
                "alignment_module": alignment_cache_module,
            })
            for tail in aligned.get("hold_tails", []):
                if not isinstance(tail, dict) or tail.get("scorable", True) is not False:
                    continue
                if tail.get("missing_reason") == "hold_head_missed":
                    continue
                reason = str(tail.get("missing_reason") or "尾判证据不足")
                record_exclusion(
                    f"LN 尾判无法可靠重建：{reason}",
                    "LN 尾判",
                )
            current_replay_stage = "alignment"
        except ChartPolicyExclusion as error:
            policy_excluded_replays += 1
            record_exclusion(str(error), "回放")
            replay_trace["status"] = "excluded"
            replay_trace["rejection"] = {"stage": current_replay_stage, "reason": str(error)}
            update_phase(current_replay_stage, rejected=1, rejection_reason=str(error))
        except NodeWorkerInitializationError:
            raise
        except sqlite3.Error:
            raise
        except Exception as error:
            safe_reason = reject_replay(item, error)
            replay_trace["status"] = "rejected"
            replay_trace["rejection"] = {
                "stage": current_replay_stage,
                "reason": safe_reason,
            }
            if current_replay_stage in replay_trace["stages"]:
                replay_trace["stages"][current_replay_stage]["rejection"] = safe_reason
                replay_trace["stages"][current_replay_stage]["available"] = False
            update_phase(
                current_replay_stage,
                rejected=1,
                rejection_reason=safe_reason,
            )
        if trace_storage_id:
            if chart_trace_dirty and chart_trace is not None and chart_fingerprint is not None:
                trace["charts"][chart_fingerprint] = chart_trace
            trace["replays"][trace_replay_key] = replay_trace
        stage_progress(
            10 + (index + 1) / total_items * 25,
            f"对齐回放 {filtered_replay_count}/{total_items}",
        )

    blacklisted_hashes.sort()
    chart_blocked_hashes.sort()
    input_rejection_reasons = {}
    if blacklisted_hashes:
        input_rejection_reasons["global_replay_blacklist"] = len(blacklisted_hashes)
        exclusions["回放位于全局黑名单"] = len(blacklisted_hashes)
        exclusion_units["回放位于全局黑名单"] = "回放"
    if chart_blocked_replay_count:
        input_rejection_reasons["global_chart_blacklist"] = chart_blocked_replay_count
        exclusions["谱面位于全局黑名单"] = chart_blocked_replay_count
        exclusion_units["谱面位于全局黑名单"] = "回放"
    if "input_filter" not in reused_phases:
        phase_states["input_filter"].update({
            "status": "completed",
            "processed": filtered_replay_count,
            "rejected": input_filtered_replay_count,
            "rejection_reasons": input_rejection_reasons,
        })
    publish_trace()

    for phase in (
        "chart_parse", "replay_parse", "alignment", "classification", "labels", "segmentation",
    ):
        finish_phase(
            phase,
            total_items if phase in {"chart_parse", "replay_parse", "alignment"}
            else len(processed_chart_fingerprints),
        )

    if not resume_from_persisted_candidates and (
        not alignment_results
        and (policy_excluded_replays or input_filtered_replay_count)
        and not replay_rejection_count
    ):
        for phase in phase_ids:
            phase_states[phase]["status"] = (
                "completed" if phase_states[phase].get("processed") else "skipped"
            )
        active_phase = "complete"
        return {
            "dimensions": [], "segments": [], "trace": trace_payload(),
            "workflow": publish_trace("completed"),
            "summary": {
                **summarize_coverage(0.0, 0.0),
                "segment_count": 0, "replay_count": 0, "chart_count": 0,
                "requested_replay_count": requested_replay_count,
                "blacklisted_replay_count": len(blacklisted_hashes),
                "chart_blacklisted_replay_count": chart_blocked_replay_count,
                "policy_excluded_replay_count": policy_excluded_replays,
            },
            "exclusions": exclusions, "exclusion_units": exclusion_units,
            "scan_exclusions": scan_exclusions, "scan_exclusion_units": scan_exclusion_units,
            "configuration_snapshot": {
                "selected_fusion": selected_fusion,
                "compare_fusion": compare_fusion,
                "parameters": params,
                "blacklisted_replay_sha256": blacklisted_hashes,
                "chart_blacklisted_replay_sha256": chart_blocked_hashes,
                "exclusion_policy": policy_snapshot,
            },
            "alignment": {
                "validated_replays": 0,
                "rejected_replays": 0,
                "excluded_replays": input_filtered_replay_count,
            },
        }
    if not alignment_results and not resume_from_persisted_candidates:
        if replay_rejection_details:
            details = "；".join(
                f"{index}. {detail['replay']}：{detail['reason']}"
                for index, detail in enumerate(
                    replay_rejection_details[:MAX_REPLAY_REJECTION_DETAILS],
                    start=1,
                )
            )
            omitted_count = replay_rejection_count - len(replay_rejection_details)
            omitted_count += max(0, len(replay_rejection_details) - MAX_REPLAY_REJECTION_DETAILS)
            omitted = f"；另有 {omitted_count} 个回放的原因未显示" if omitted_count else ""
            raise ValueError(
                f"没有回放通过逐 note 输入事件对齐（拒绝 {replay_rejection_count} 个）。"
                f"逐文件原因（最多显示 {MAX_REPLAY_REJECTION_DETAILS} 条）：{details}{omitted}"
            )
        raise ValueError("没有回放通过逐 note 输入事件对齐；未获得可展示的逐文件拒绝原因。")

    combined_dimensions: dict[str, dict[str, Any]] = {}
    fragments_by_dimension: dict[str, list[dict[str, Any]]] = defaultdict(list)
    pending_replay_candidates: list[tuple[str, dict[str, Any]]] = []
    pending_replay_notes: list[tuple[str, dict[str, Any]]] = []
    current_scoring_phase = "accuracy"

    if resume_from_persisted_candidates:
        restored_checkpoint = _restore_selection_checkpoint_records(
            trace_store,
            trace_storage_id,
            player,
            combined_dimensions,
            alignment_results,
        )
        policy_excluded_replays = restored_checkpoint["policy_excluded_replays"]
        replay_rejection_count += restored_checkpoint["replay_rejection_count"]
        blacklisted_hashes.extend(restored_checkpoint["blacklisted_hashes"])
        chart_blocked_hashes.extend(restored_checkpoint["chart_blocked_hashes"])
        if not chart_blocked_replay_count:
            chart_blocked_replay_count = len(restored_checkpoint["chart_blocked_hashes"])

    def fragments_for_dimension(dimension_id: str) -> Iterable[dict[str, Any]]:
        if not trace_storage_id:
            return fragments_by_dimension.get(dimension_id, [])
        if selector is None:
            return []
        return _AnalysisTraceCandidates(
            trace_store,
            trace_storage_id,
            f"candidate:{dimension_id}",
        )

    def collect_replay_fragments(aligned_item: dict[str, Any], cache_store: Any) -> None:
        nonlocal current_scoring_phase
        activity_context["replay_ref"] = aligned_item["trace_replay_key"]
        chart = aligned_item["chart"]
        item = aligned_item["item"]
        chart_fingerprint = aligned_item["chart_fingerprint"]
        alignment_key = aligned_item["alignment_key"]
        alignment = aligned_item["alignment"]
        replay_hash = str(item.get("replay_hash") or "").casefold()
        replay_trace_key = aligned_item["trace_replay_key"]
        replay_trace = trace["replays"].get(replay_trace_key, {})
        chart_id = chart_fingerprint
        dimension_layout = aligned_item["dimensions"]
        fragment_layout = aligned_item["fragments"]
        observations_by_note: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for observation in chain(
            alignment.get("observations", []),
            alignment.get("hold_tails", []),
        ):
            observations_by_note[str(observation.get("note_id"))].append(observation)
        notes_by_id = {str(note["id"]): note for note in chart["notes"]}
        replay_id = str(item.get("replay_path"))
        replay_name = Path(replay_id).name
        chart_name = Path(str(item.get("chart_path"))).name
        accuracy_prefetched_cache: Any | None = None
        difficulty_prefetched_cache: Any | None = None
        get_cache_many = getattr(cache_store, "get_cache_many", None)
        if callable(get_cache_many):
            def accuracy_cache_entries() -> Iterator[tuple[tuple[str, str, int], str]]:
                for dimension_id, dimension in dimension_layout.items():
                    scope = str(dimension["scope"])
                    for template in fragment_layout.get(dimension_id, []):
                        if not template.get("duration_class"):
                            continue
                        template_note_ids = [str(note_id) for note_id in template["note_ids"]]
                        template_notes = [
                            notes_by_id[note_id]
                            for note_id in template_note_ids
                            if note_id in notes_by_id
                        ]
                        if not template_notes:
                            continue
                        accuracy_alignment_key = _accuracy_prefetch_alignment_key(
                            template_notes,
                            observations_by_note,
                            alignment_key,
                            scope,
                        )
                        for miss_window in params["miss_windows"]:
                            yield (
                                (dimension_id, str(template["id"]), miss_window),
                                _accuracy_cache_key(
                                    accuracy_alignment_key,
                                    template_note_ids,
                                    scope,
                                    miss_window,
                                    accuracy_module_fingerprints[scope],
                                    accuracy_module_identities[scope],
                                ),
                            )

            accuracy_prefetched_cache = _ChunkedCachePrefetch(
                cache_store,
                "accuracy",
                accuracy_cache_entries(),
            )
            difficulty_od = (
                float(chart.get("overall_difficulty", 8.0))
                if params["difficulty_od"] is None
                else params["difficulty_od"]
            )
            def difficulty_cache_entries() -> Iterator[tuple[tuple[str, str], str]]:
                for dimension_id in dimension_layout:
                    for template in fragment_layout.get(dimension_id, []):
                        if not template.get("duration_class"):
                            continue
                        template_notes = [
                            notes_by_id[str(note_id)]
                            for note_id in template["note_ids"]
                            if str(note_id) in notes_by_id
                        ]
                        if not template_notes:
                            continue
                        origin_ms = float(template["start_ms"])
                        duration_ms = max(0.0, float(template["end_ms"]) - origin_ms)
                        difficulty_inputs, difficulty_module, difficulty_parameters = _difficulty_cache_contract(
                            template_notes,
                            origin_ms,
                            difficulty_od,
                            chart_fingerprint,
                            node_fingerprint,
                            difficulty_calculator,
                            difficulty_module_identity,
                            duration_ms,
                        )
                        yield (
                            (dimension_id, str(template["id"])),
                            _stage_cache_key(
                                "difficulty",
                                difficulty_inputs,
                                difficulty_module,
                                difficulty_parameters,
                            ),
                        )

            difficulty_prefetched_cache = _ChunkedCachePrefetch(
                cache_store,
                "difficulty",
                difficulty_cache_entries(),
            )

        for dimension_id, dimension in dimension_layout.items():
            combined_dimensions.setdefault(dimension_id, {
                key: value for key, value in dimension.items() if key != "intervals"
            })
            for fragment_template in fragment_layout.get(dimension_id, []):
                if not fragment_template.get("duration_class"):
                    if dimension["level"] == "total":
                        record_exclusion("片段长度小于或等于阈值", "分类范围片段")
                    continue
                note_ids = [str(note_id) for note_id in fragment_template["note_ids"]]
                fragment_notes = [notes_by_id[note_id] for note_id in note_ids if note_id in notes_by_id]
                if not fragment_notes:
                    continue
                fragment_observations = _fragment_observations_from_index(
                    fragment_notes,
                    observations_by_note,
                    dimension["scope"],
                )
                fragment_id = _fragment_trace_id(
                    chart_fingerprint,
                    str(item.get("replay_path")),
                    str(fragment_template["id"]),
                    replay_trace_key,
                    replay_trace.get("fragment_id_scheme")
                    if trace_storage_id else None,
                )
                fragment_trace = {
                    "fragment_id": fragment_id,
                    "replay_ref": replay_trace_key if trace_storage_id else replay_hash or None,
                    "chart_ref": chart_fingerprint,
                    "dimension_id": dimension_id,
                    "template_id": fragment_template["id"],
                    "status": "scoring",
                    "input": {
                        "note_count": len(fragment_notes),
                        "notes": _trace_note_summary(fragment_notes),
                        "observations": _trace_observation_summary(fragment_observations),
                        "duration_seconds": fragment_template["duration_seconds"],
                        "timeline_duration_seconds": fragment_template.get(
                            "timeline_duration_seconds",
                            fragment_template["duration_seconds"],
                        ),
                        "scope": dimension["scope"],
                    },
                    "stages": {},
                }
                if trace_storage_id:
                    trace["fragments"].set_current(fragment_id, fragment_trace)
                else:
                    trace["fragments"][fragment_id] = fragment_trace
                activity_context["fragment_ref"] = fragment_id
                replay_trace.setdefault("fragment_refs", []).append(fragment_id)
                fragment_trace["stages"]["alignment"] = {
                    "available": True,
                    "alignment_key": alignment_key,
                    "observation_summary": fragment_trace["input"]["observations"],
                    "timing_delta_sign": "chart_minus_event",
                }
                playback_rate = float(aligned_item.get("playback_rate", 1.0))
                scoring_alignment_key = alignment_key
                accuracy_observations, accuracy_alignment_key = _prepare_accuracy_observations(
                    fragment_observations,
                    scoring_alignment_key,
                    dimension["scope"],
                )
                accuracy_by_window: dict[str, float | None] = {}
                unscorable_ln_tail = (
                    dimension["scope"] == "LN"
                    and any(
                        observation.get("kind") == "hold_tail"
                        and observation.get("scorable") is False
                        for observation in accuracy_observations
                    )
                )
                accuracy_cache_keys: dict[int, str] = {}
                batched_accuracy_values: dict[int, float | None] = {}
                cache_misses: list[int] = []
                accuracy_stage = "ln_accuracy" if dimension["scope"] == "LN" else "rc_accuracy"
                if (
                    len(params["miss_windows"]) > 1
                    and accuracy_stage not in custom_modules
                    and accuracy_prefetched_cache is not None
                ):
                    for miss_window in params["miss_windows"]:
                        cache_key = accuracy_prefetched_cache.get_cache_key((
                            dimension_id,
                            str(fragment_template["id"]),
                            miss_window,
                        ))
                        accuracy_cache_keys[miss_window] = cache_key
                        cached_accuracy = accuracy_prefetched_cache[cache_key]
                        if cached_accuracy is CACHE_MISS:
                            cache_misses.append(miss_window)
                            batched_accuracy_values[miss_window] = CACHE_MISS
                        else:
                            batched_accuracy_values[miss_window] = cached_accuracy
                    if cache_misses:
                        if unscorable_ln_tail:
                            computed_accuracy = {float(window): None for window in cache_misses}
                        else:
                            computed_accuracy = toolkit.score_observations_many(
                                accuracy_observations,
                                tuple(float(window) for window in cache_misses),
                                include_ln_tails=dimension["scope"] == "LN",
                            )
                        for miss_window in cache_misses:
                            accuracy_value = _optional_finite_number(
                                computed_accuracy[float(miss_window)],
                                "ACC",
                            )
                            if accuracy_value is not None and not 0.0 <= accuracy_value <= 1.0:
                                raise ValueError("ACC 模块必须返回 [0, 1] 内的有限比例。")
                            batched_accuracy_values[miss_window] = accuracy_value
                for miss_window in params["miss_windows"]:
                    current_scoring_phase = "accuracy"
                    accuracy_cache_key_override = (
                        accuracy_cache_keys[miss_window]
                        if miss_window in accuracy_cache_keys
                        else accuracy_prefetched_cache.get_cache_key((
                                dimension_id,
                                str(fragment_template["id"]),
                                miss_window,
                            ))
                            if accuracy_prefetched_cache is not None
                            else None
                    )
                    accuracy_by_window[str(miss_window)] = _accuracy_for_fragment(
                        cache_store,
                        accuracy_observations,
                        accuracy_alignment_key,
                        note_ids,
                        dimension["scope"],
                        miss_window,
                        accuracy_module_fingerprints[dimension["scope"]],
                        scorer=accuracy_calculators.get(dimension["scope"]),
                        module_identity=accuracy_module_identities.get(dimension["scope"]),
                        prefetched_cache=accuracy_prefetched_cache,
                        cache_key_override=accuracy_cache_key_override,
                        precomputed_value=batched_accuracy_values.get(
                            miss_window,
                            _NO_PRECOMPUTED_ACCURACY,
                        ),
                        precomputed_cache_miss=miss_window in cache_misses,
                    )
                    accuracy_value = accuracy_by_window[str(miss_window)]
                    accuracy_stages = fragment_trace["stages"]
                    if "accuracy" not in accuracy_stages:
                        accuracy_stages["accuracy"] = {
                            "available": True,
                            "scope": dimension["scope"],
                            "module": accuracy_module_identities[dimension["scope"]],
                            "observations": _trace_observation_summary(accuracy_observations),
                            "windows": {},
                        }
                    accuracy_trace = accuracy_stages["accuracy"]
                    accuracy_trace["windows"][str(miss_window)] = {
                        "available": accuracy_value is not None,
                        "miss_window_ms": miss_window,
                        "value_fraction": accuracy_value,
                        "value_percent": (
                            accuracy_value * 100.0 if accuracy_value is not None else None
                        ),
                        "missing_reason": (
                            "LN 尾判观测不可评分。"
                            if accuracy_value is None and unscorable_ln_tail
                            else "ACC 模块未返回有效值。"
                            if accuracy_value is None
                            else None
                        ),
                    }
                    if accuracy_value is None:
                        accuracy_trace["available"] = False
                    update_phase(
                        "accuracy",
                        processed=1,
                        rejected=int(accuracy_value is None),
                        rejection_reason=(
                            "accuracy_unavailable" if accuracy_value is None else None
                        ),
                    )

                difficulty_od = (
                    float(chart.get("overall_difficulty", 8.0))
                    if params["difficulty_od"] is None
                    else params["difficulty_od"]
                )
                current_scoring_phase = "difficulty"
                difficulty_identity = (dimension_id, str(fragment_template["id"]))
                difficulty_values = difficulty_values_by_template.get(difficulty_identity)
                if difficulty_values is None:
                    difficulty_cache_key_override = (
                        difficulty_prefetched_cache.get_cache_key(difficulty_identity)
                        if difficulty_prefetched_cache is not None
                        else None
                    )
                    difficulty_values = _difficulty_for_notes(
                        cache_store,
                        node_worker,
                        fragment_notes,
                        float(fragment_template["start_ms"]),
                        difficulty_od,
                        chart_fingerprint,
                        difficulty_fingerprint,
                        difficulty_calculator,
                        difficulty_module_identity,
                        end_ms=float(fragment_template["end_ms"]),
                        prefetched_cache=difficulty_prefetched_cache,
                        cache_key_override=difficulty_cache_key_override,
                    )
                    if isinstance(difficulty_values, dict):
                        difficulty_values_by_template[difficulty_identity] = difficulty_values
                if not isinstance(difficulty_values, dict):
                    difficulty_values = {}
                difficulty = (
                    difficulty_values["rcValue"]
                    if dimension["scope"] == "RC"
                    else difficulty_values["lnValue"]
                )
                fragment_trace["stages"]["difficulty"] = {
                    "available": (
                        difficulty is not None
                        and isinstance(difficulty, (int, float))
                        and math.isfinite(difficulty)
                    ),
                    "module": difficulty_module_identity or {
                        "id": "fixed-density",
                        "source_sha256": difficulty_fingerprint,
                    },
                    "scope": dimension["scope"],
                    "overall_difficulty": difficulty_od,
                    "note_count": len(fragment_notes),
                    "duration_seconds": fragment_template["duration_seconds"],
                    "rc_value": difficulty_values.get("rcValue"),
                    "ln_value": difficulty_values.get("lnValue"),
                    "used_value": difficulty,
                }
                update_phase(
                    "difficulty",
                    processed=1,
                    rejected=int(
                        difficulty is None
                        or not isinstance(difficulty, (int, float))
                        or not math.isfinite(difficulty)
                    ),
                    rejection_reason=(
                        "difficulty_unavailable"
                        if (
                            difficulty is None
                            or not isinstance(difficulty, (int, float))
                            or not math.isfinite(difficulty)
                        )
                        else None
                    ),
                )
                if difficulty is None or not math.isfinite(difficulty):
                    fragment_trace["status"] = "rejected"
                    fragment_trace["rejection"] = "难度模块未返回该范围的有限数值。"
                    if dimension["level"] == "total":
                        record_exclusion("难度模块返回非有限值", "分类范围片段")
                    if trace_storage_id:
                        trace["fragments"][fragment_id] = fragment_trace
                    continue
                fragment_trace["status"] = "scored"
                fragment = {
                    **fragment_template,
                    "id": fragment_id,
                    "trace_ref": fragment_id,
                    "accuracy_by_window": accuracy_by_window,
                    "difficulty": difficulty,
                    "scorable_notes": _scorable_note_count(fragment_observations),
                    "overall_difficulty": difficulty_od,
                    "chart_fingerprint": chart_fingerprint,
                    "alignment_cache_key": aligned_item.get(
                        "alignment_cache_key",
                        alignment_key,
                    ),
                    "scoring_alignment_key": alignment_key,
                    "accuracy_alignment_key": accuracy_alignment_key,
                    "replay_tail_metadata": aligned_item.get("replay_tail_metadata"),
                    "note_ids": note_ids,
                    "replay_id": replay_id,
                    "replay_name": replay_name,
                    "chart_name": chart_name,
                    "chart_hash": chart.get("chart_hash"),
                    "source": item.get("source"),
                    "identity_source": item.get("identity_source", "replay"),
                    "replay_hash": item.get("replay_hash"),
                    "trace_replay_key": replay_trace_key,
                    "playback_rate": playback_rate,
                }
                fragment["scope"] = dimension["scope"]
                if trace_storage_id:
                    pending_replay_notes.append((
                        fragment_id,
                        {"note_ids": fragment.pop("note_ids")},
                    ))
                    pending_replay_candidates.append((dimension_id, fragment))
                else:
                    fragments_by_dimension[dimension_id].append(fragment)
                if trace_storage_id:
                    trace["fragments"][fragment_id] = fragment_trace

        if trace_storage_id:
            trace["replays"].set_current(replay_trace_key, replay_trace)

    aligned_total = len(alignment_results)
    processed_alignment_results = (
        alignment_results
        if resume_from_persisted_candidates
        else _DiskBackedSequence(
            store.database_path.parent,
            "malody-scored-queue-",
        )
    )
    scoring_layout_cache: OrderedDict[
        str,
        tuple[
            dict[str, Any],
            dict[str, dict[str, Any]],
            dict[str, list[dict[str, Any]]],
            dict[tuple[str, str], dict[str, Any]],
        ],
    ] = OrderedDict()
    cache_batch = _AnalysisCacheBatch(store)
    trace_write_batch = (
        _AnalysisTraceWriteBatch(trace_store, trace_storage_id)
        if trace_storage_id else None
    )
    for replay_index, aligned_item in enumerate(
        () if resume_from_persisted_candidates else alignment_results
    ):
        pending_replay_candidates.clear()
        pending_replay_notes.clear()
        current_scoring_phase = "accuracy"
        previous_replay_trace = (
            trace["replays"].get(aligned_item["trace_replay_key"])
            if trace_storage_id and resume_from_scoring
            else None
        )
        previous_scoring_completed = _replay_scoring_is_complete(previous_replay_trace)
        dimensions_before = set(combined_dimensions)
        fragment_counts_before = {
            dimension_id: len(fragments)
            for dimension_id, fragments in fragments_by_dimension.items()
        }
        exclusions_before = dict(exclusions)
        try:
            if resume_from_selection and previous_scoring_completed:
                chart_trace = trace["charts"].get(aligned_item["chart_fingerprint"], {})
                if isinstance(chart_trace, dict):
                    _merge_traced_dimensions(combined_dimensions, chart_trace)
                processed_alignment_results.append(aligned_item)
                activity_context["replay_ref"] = aligned_item["trace_replay_key"]
                activity_context.pop("fragment_ref", None)
                stage_progress(
                    38 + round((replay_index + 1) / aligned_total * 38),
                    f"复用已完成评分回放 {replay_index + 1}/{aligned_total}",
                )
                continue

            chart_fingerprint = str(aligned_item["chart_fingerprint"])
            cached_layout = scoring_layout_cache.get(chart_fingerprint)
            if cached_layout is None:
                chart = _load_chart_transform(
                    store,
                    chart_fingerprint,
                    {"source": aligned_item.get("source")},
                )
                if chart is CACHE_MISS:
                    raise sqlite3.OperationalError(
                        "续算所需的逐回放谱面缓存暂时不可读取。"
                    )
                chart_trace = trace["charts"].get(chart_fingerprint, {})
                dimensions, fragments = _load_scoring_layout(
                    store,
                    node_worker,
                    chart,
                    chart_trace,
                    chart_fingerprint,
                    classifier_fingerprint,
                    classifier_module_identity,
                    custom_modules.get("classifier", {}).get("run"),
                    params["break_gap_seconds"],
                    params["minimum_seconds"],
                    params["burst_max_seconds"],
                    params["regular_max_seconds"],
                    segmenter_module_identity,
                    segmenter,
                )
                difficulty_values_by_template: dict[tuple[str, str], dict[str, Any]] = {}
                scoring_layout_cache[chart_fingerprint] = (
                    chart,
                    dimensions,
                    fragments,
                    difficulty_values_by_template,
                )
                if difficulty_calculator is None and not previous_scoring_completed:
                    difficulty_od = (
                        float(chart.get("overall_difficulty", 8.0))
                        if params["difficulty_od"] is None
                        else float(params["difficulty_od"])
                    )
                    _warm_builtin_difficulty_cache(
                        cache_batch,
                        node_worker,
                        chart,
                        chart_fingerprint,
                        dimensions,
                        fragments,
                        difficulty_od,
                        node_fingerprint,
                    )
                if len(scoring_layout_cache) > 2:
                    scoring_layout_cache.popitem(last=False)
            else:
                chart, dimensions, fragments, difficulty_values_by_template = cached_layout
                scoring_layout_cache.move_to_end(chart_fingerprint)
            if previous_scoring_completed:
                for dimension_id, dimension in dimensions.items():
                    combined_dimensions.setdefault(
                        dimension_id,
                        {key: value for key, value in dimension.items() if key != "intervals"},
                    )
                processed_alignment_results.append(aligned_item)
                activity_context["replay_ref"] = aligned_item["trace_replay_key"]
                activity_context.pop("fragment_ref", None)
                stage_progress(
                    38 + round((replay_index + 1) / aligned_total * 38),
                    f"复用已完成评分回放 {replay_index + 1}/{aligned_total}",
                )
                continue
            aligned_item["chart"] = chart
            aligned_item["dimensions"] = dimensions
            aligned_item["fragments"] = fragments
            aligned = store.get_cache(
                "alignment",
                aligned_item["alignment_cache_key"],
            )
            if aligned is CACHE_MISS:
                raise sqlite3.OperationalError(
                    "续算所需的逐回放对齐缓存暂时不可读取。"
                )
            aligned, _ = _apply_malody_transformed_hold_tail_rule(
                aligned,
                aligned_item["replay_tail_metadata"],
            )
            aligned_item["alignment"] = aligned
            collect_replay_fragments(aligned_item, cache_batch)
            aligned_item.pop("alignment", None)
        except NodeWorkerInitializationError:
            cache_batch.flush()
            if trace_write_batch is not None:
                trace_write_batch.flush()
            raise
        except sqlite3.Error:
            cache_batch.flush()
            if trace_write_batch is not None:
                trace_write_batch.flush()
            raise
        except Exception as error:
            for dimension_id in list(fragments_by_dimension):
                baseline = fragment_counts_before.get(dimension_id, 0)
                del fragments_by_dimension[dimension_id][baseline:]
                if dimension_id not in fragment_counts_before and not fragments_by_dimension[dimension_id]:
                    del fragments_by_dimension[dimension_id]
            for dimension_id in set(combined_dimensions) - dimensions_before:
                del combined_dimensions[dimension_id]
            unrecord_exclusion_counts({
                reason: count - exclusions_before.get(reason, 0)
                for reason, count in exclusions.items()
                if count > exclusions_before.get(reason, 0)
            })
            safe_reason = reject_replay(aligned_item["item"], error)
            replay_trace = trace["replays"].get(aligned_item["trace_replay_key"], {})
            replay_trace["status"] = "rejected"
            replay_trace["rejection"] = {
                "stage": current_scoring_phase,
                "reason": safe_reason,
            }
            for fragment_id in replay_trace.get("fragment_refs", []):
                fragment_trace = trace["fragments"].get(fragment_id)
                if isinstance(fragment_trace, dict) and fragment_trace.get("status") == "scored":
                    fragment_trace["status"] = "discarded_with_replay"
                    if trace_storage_id:
                        trace["fragments"][fragment_id] = fragment_trace
            update_phase(
                current_scoring_phase,
                rejected=1,
                rejection_reason=safe_reason,
            )
            if trace_storage_id:
                trace["replays"][aligned_item["trace_replay_key"]] = replay_trace
        else:
            aligned_item.pop("chart", None)
            aligned_item.pop("dimensions", None)
            aligned_item.pop("fragments", None)
            processed_alignment_results.append(aligned_item)
            replay_trace = trace["replays"].get(aligned_item["trace_replay_key"], {})
            replay_trace["status"] = "completed"
            if trace_storage_id:
                trace["replays"].set_current(aligned_item["trace_replay_key"], replay_trace)
                candidates_by_dimension: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
                for dimension_id, fragment in pending_replay_candidates:
                    candidates_by_dimension[dimension_id].append((str(fragment["id"]), fragment))
                trace_groups = [
                    (f"candidate:{dimension_id}", candidate_records)
                    for dimension_id, candidate_records in candidates_by_dimension.items()
                ]
                trace_groups.append(("fragment-notes", pending_replay_notes))
                trace_groups.append((
                    "replay",
                    [(aligned_item["trace_replay_key"], replay_trace)],
                ))
                try:
                    trace_write_batch.append(trace_groups)
                except sqlite3.Error:
                    cache_batch.flush()
                    raise
        finally:
            if (replay_index + 1) % ANALYSIS_CACHE_FLUSH_REPLAY_INTERVAL == 0:
                cache_batch.flush()
            aligned_item.pop("alignment", None)
            aligned_item.pop("chart", None)
            aligned_item.pop("dimensions", None)
            aligned_item.pop("fragments", None)
            aligned_item.pop("chart_patterns", None)
            pending_replay_candidates.clear()
            pending_replay_notes.clear()
        try:
            stage_progress(
                38 + round((replay_index + 1) / aligned_total * 38),
                f"计算片段难度与 ACC {replay_index + 1}/{aligned_total}",
            )
        except Exception:
            cache_batch.flush()
            raise

    cache_batch.flush()
    if trace_write_batch is not None:
        trace_write_batch.flush()

    for phase in ("accuracy", "difficulty"):
        finish_phase(
            phase,
            phase_states[phase]["processed"] + phase_states[phase]["rejected"],
        )

    if not resume_from_persisted_candidates:
        alignment_results.close()
        alignment_results = processed_alignment_results

    rejected_below_accuracy_by_window: Counter[int] = Counter()
    for dimension_id, dimension in combined_dimensions.items():
        if dimension["level"] != "total":
            continue
        if trace_storage_id and selector is None:
            for window_ms in params["miss_windows"]:
                counts = trace_store.count_analysis_trace_candidates(
                    trace_storage_id,
                    dimension_id,
                    "all",
                    window_ms,
                    params["min_accuracy"],
                )
                rejected_below_accuracy_by_window[window_ms] += counts["below_count"]
        else:
            for fragment in fragments_for_dimension(dimension_id):
                for window_ms in params["miss_windows"]:
                    accuracy = fragment["accuracy_by_window"].get(str(window_ms))
                    if accuracy is not None and accuracy < params["min_accuracy"]:
                        rejected_below_accuracy_by_window[window_ms] += 1
    for window_ms in params["miss_windows"]:
        rejected = rejected_below_accuracy_by_window[window_ms]
        if rejected:
            record_exclusion(
                f"ACC 低于 {params['min_accuracy'] * 100:g}%（baka-{window_ms}）",
                "分类范围片段",
                rejected,
            )

    dimensions: list[dict[str, Any]] = []
    segment_details: list[dict[str, Any]] = []
    selected_fusions = fusion_ids
    fused_quality_ids: dict[str, list[str]] = {}
    fused_chart_ids: dict[str, list[str]] = {}
    aggregation_operations = 0
    aggregation_operations_total = max(
        1,
        len(combined_dimensions) * 3 * len(params["miss_windows"]) * 2,
    )
    def hydrate_selected_fragments(selected_fragments: list[dict[str, Any]]) -> None:
        pending_fragments = [
            fragment
            for fragment in selected_fragments
            if not isinstance(fragment.get("notes"), list)
            or not isinstance(fragment.get("observations"), list)
        ]
        if not pending_fragments:
            return
        chart_by_fingerprint: dict[str, dict[str, Any]] = {}
        alignment_by_key: dict[str, dict[str, Any]] = {}
        for fragment in pending_fragments:
            if trace_storage_id and "note_ids" not in fragment:
                note_record = trace_store.get_analysis_trace_record(
                    trace_storage_id,
                    "fragment-notes",
                    str(fragment["id"]),
                )
                note_ids = note_record.get("note_ids") if isinstance(note_record, dict) else None
                if not isinstance(note_ids, list):
                    raise sqlite3.OperationalError(
                        "拼接重算所需的片段音符索引缓存暂时不可读取。"
                    )
                fragment["note_ids"] = note_ids
            _hydrate_fragment_for_joined_scoring(
                store,
                fragment,
                chart_by_fingerprint,
                alignment_by_key,
            )
            if trace_storage_id:
                fragment.pop("note_ids", None)

    def observe_dimension_stage(stage: str, detail: dict[str, Any]) -> None:
        nonlocal aggregation_operations
        activity_context["aggregation"] = detail
        if stage == "selection_progress":
            total = detail["total"]
            selection_fraction = detail["processed"] / total if total else 1.0
            selection_operations = 3 * len(params["miss_windows"])
            aggregation_progress = 78 + round(
                (
                    aggregation_operations
                    + selection_operations * selection_fraction
                )
                / aggregation_operations_total
                * 17
            )
            label = combined_dimensions.get(detail["dimension_id"], {}).get(
                "label",
                detail["dimension_id"],
            )
            stage_progress(
                aggregation_progress,
                f"排序截断 · {detail['scope']} · {label} · 候选 {detail['processed']}/{total}",
            )
            return

        aggregation_operations += 1
        if stage == "selection":
            rejected = (
                detail["rejected_no_accuracy"]
                + detail["rejected_below_accuracy"]
                + detail["not_selected_by_budget"]
            )
            update_phase(
                "selection",
                processed=detail["candidate_count"],
                rejected=rejected,
                rejection_reasons={
                    "accuracy_unavailable": detail["rejected_no_accuracy"],
                    "below_accuracy_threshold": detail["rejected_below_accuracy"],
                    "not_selected_by_budget": detail["not_selected_by_budget"],
                },
            )
        elif stage == "fusion":
            unavailable_count = len(detail["unavailable_values"])
            update_phase(
                "fusion",
                processed=len(detail["fusion_ids"]),
                rejected=unavailable_count,
                rejection_reasons=(
                    {"fusion_value_unavailable": unavailable_count}
                    if unavailable_count else {}
                ),
            )
        label = combined_dimensions.get(detail["dimension_id"], {}).get(
            "label",
            detail["dimension_id"],
        )
        stage_label = "排序截断" if stage == "selection" else "分值融合"
        aggregation_progress = 78 + round(
            aggregation_operations / aggregation_operations_total * 17
        )
        stage_progress(
            aggregation_progress,
            f"{stage_label} · {label} · {detail['bucket']} · {detail['window_ms']}ms",
        )

    for index, (dimension_id, dimension) in enumerate(combined_dimensions.items()):
        activity_context.clear()
        fused_data, dimension_segment_details = _dimension_values(
            store=store,
            node_worker=node_worker,
            node_fingerprint=node_fingerprint,
            dimension=dimension,
            fragments=(
                [] if trace_storage_id and selector is None
                else fragments_for_dimension(dimension_id)
            ),
            miss_windows=params["miss_windows"],
            parameters=params,
            fusion_ids=selected_fusions,
            min_accuracy=params["min_accuracy"],
            accuracy_calculators=accuracy_calculators,
            accuracy_module_identities=accuracy_module_identities,
            difficulty_calculator=difficulty_calculator,
            difficulty_module_identity=difficulty_module_identity or {
                "id": "fixed-density",
                "fingerprint": node_fingerprint,
            },
            selector=selector,
            selector_module_identity=selector_module_identity,
            custom_fusion=custom_fusion["run"] if custom_fusion else None,
            custom_fusion_identity=custom_fusion["identity"] if custom_fusion else None,
            trace_storage_id=trace_storage_id,
            hydrate_selected_fragments=hydrate_selected_fragments,
            trace_observer=observe_dimension_stage,
        )
        values = fused_data["values"]
        default_bucket_values = values.get("regular", {}).get("100", {})
        if not default_bucket_values and params["miss_windows"]:
            default_bucket_values = values.get("regular", {}).get(str(params["miss_windows"][0]), {})
        default_method = (
            selected_fusion
            if custom_fusion
            else "recomputed" if selected_fusion == "recompute-joined" else "weighted"
        )
        score = default_bucket_values.get(default_method)
        stats = fused_data["quality"]
        selected_fusion_key = (
            "recomputed" if selected_fusion == "recompute-joined"
            else "weighted" if selected_fusion == "weighted-mean"
            else selected_fusion
        )
        for segment in dimension_segment_details:
            fragment_trace = trace["fragments"].get(segment.get("trace_ref"))
            if not isinstance(fragment_trace, dict):
                continue
            selection_trace = segment.get("selection_trace", [])
            selected_buckets = segment.get("selected_for_budgets", [])
            fragment_trace["stages"]["selection"] = {
                "available": bool(selection_trace),
                "selected_for_budgets": selected_buckets,
                "window_ms": segment.get("window_ms"),
                "order_and_rejections": selection_trace,
            }
            fusion_contributions = []
            for bucket in selected_buckets:
                bucket_values = values.get(bucket, {}).get(str(segment["window_ms"]), {})
                fusion_contributions.append({
                    "bucket": bucket,
                    "window_ms": segment["window_ms"],
                    "selected_fusion": selected_fusion,
                    "selected_score": bucket_values.get(selected_fusion_key),
                    "fusion_values": bucket_values,
                    "aggregation_ref": {
                        "dimension_id": dimension["id"],
                        "bucket": bucket,
                        "window_ms": segment["window_ms"],
                    },
                })
            fragment_trace["stages"]["fusion"] = {
                "available": bool(fusion_contributions),
                "selected_fusion": selected_fusion,
                "contributions": fusion_contributions,
                "missing_reason": (
                    None if fusion_contributions
                    else "该片段没有进入任何预算桶，不参与融合分值。"
                ),
            }
            if trace_storage_id:
                trace["fragments"][str(segment.get("trace_ref"))] = fragment_trace
        primary_quality = stats.get("regular", {}).get("100")
        if primary_quality is None and stats.get("regular"):
            primary_quality = next(iter(stats["regular"].values()))
        selected_replay_ids = sorted({
            replay_hash
            for bucket_metrics in stats.values()
            for metric in bucket_metrics.values()
            for replay_hash in metric.get("selected_replay_ids", [])
            if isinstance(replay_hash, str) and replay_hash
        })
        selected_chart_hashes = sorted({
            chart_hash
            for bucket_metrics in stats.values()
            for metric in bucket_metrics.values()
            for chart_hash in metric.get("selected_chart_hashes", [])
            if isinstance(chart_hash, str) and chart_hash
        })
        replay_count = len(selected_replay_ids)
        chart_count = len(selected_chart_hashes)
        fused_quality_ids[dimension_id] = selected_replay_ids
        fused_chart_ids[dimension_id] = selected_chart_hashes
        dimensions.append({
            **dimension,
            "score": score,
            "values": values,
            "coverage": {
                bucket: {
                    window: metric["coverage"]
                    for window, metric in bucket_values.items()
                }
                for bucket, bucket_values in stats.items()
            },
            "quality": stats,
            "target_seconds": (
                params["budgets"]["sub" if dimension["level"] == "sub" else "parent"]["regular"]
            ),
            "effective_seconds": (
                primary_quality.get("effective_seconds", 0.0) if primary_quality else 0.0
            ),
            "segment_count": (
                primary_quality.get("selected_segments", 0) if primary_quality else 0
            ),
            "replay_count": replay_count,
            "chart_count": chart_count,
        })
        if trace_storage_id:
            for segment in dimension_segment_details:
                segment.pop("selection_trace", None)
            if dimension_segment_details:
                trace_store.put_analysis_segments(trace_storage_id, dimension_segment_details)
        else:
            segment_details.extend(dimension_segment_details)
        stage_progress(
            78 + round((index + 1) / len(combined_dimensions) * 17),
            "融合维度分数",
        )

    for phase in ("selection", "fusion"):
        finish_phase(phase, phase_states[phase]["processed"])

    if not dimensions:
        raise ValueError("没有可展示的 RC/LN 分类维度。")

    default_target = sum(item.get("target_seconds", 0.0) for item in dimensions if item.get("level") == "total")
    default_effective = sum(item.get("effective_seconds", 0.0) for item in dimensions if item.get("level") == "total")
    contributing_replays = {
        replay_id
        for dimension_id in fused_quality_ids
        for replay_id in (
            fused_quality_ids.get(dimension_id, [])
        )
    }
    contributing_charts = {
        chart_hash
        for dimension_id in fused_chart_ids
        for chart_hash in fused_chart_ids.get(dimension_id, [])
    }
    default_total_replays = {
        replay_hash
        for dimension in dimensions
        if dimension.get("level") == "total"
        for replay_hash in (
            dimension.get("quality", {})
            .get("regular", {})
            .get("100", {})
            .get("selected_replay_ids", [])
        )
    }
    aligned_summary = _summarize_aligned_replays(alignment_results)
    for source, source_metadata in aligned_summary["sources"].items():
        alignment_modules_by_source.setdefault(
            source,
            source_metadata["alignment_module"],
        )
    summary = {
        **summarize_coverage(default_effective, default_target),
        "segment_count": sum(item.get("segment_count", 0) for item in dimensions if item.get("level") == "total"),
        "replay_count": len(contributing_replays),
        "chart_count": len(contributing_charts),
        "default_total_replay_count": len(default_total_replays),
        "aligned_replay_count": aligned_summary["aligned_replay_count"],
        "requested_replay_count": requested_replay_count,
        "blacklisted_replay_count": len(blacklisted_hashes),
        "chart_blacklisted_replay_count": chart_blocked_replay_count,
        "policy_excluded_replay_count": policy_excluded_replays,
        "manually_attributed_legacy_replay_count": len(
            aligned_summary["manually_attributed_legacy_replays"]
        ),
        "fusion_methods": selected_fusions,
        "custom_fusion_id": custom_fusion["id"] if custom_fusion else None,
        "acc_windows_ms": list(params["miss_windows"]),
        "ability_interpretation": "按难度筛选的有效曝光表现指标",
    }
    module_identities = {
        "replay_parser": parser_modules["replay_parser"]["identity"],
        "chart_parser": parser_modules["chart_parser"]["identity"],
        "segmenter": segmenter_module_identity,
        "selector": selector_module_identity,
        "classifier": custom_modules.get("classifier", {}).get("identity") or {
            "id": "rework-pattern",
            "source_sha256": classifier_fingerprint,
        },
        "difficulty": custom_modules.get("difficulty", {}).get("identity") or {
            "id": "fixed-density",
            "source_sha256": difficulty_fingerprint,
        },
        "rc_accuracy": accuracy_module_identities["RC"],
        "ln_accuracy": accuracy_module_identities["LN"],
        "alignment": custom_alignment_identity or {
            "id": "replay-alignment",
            "version": "2.3.0",
            "source_sha256": _digest({
                source: identity.get("source_sha256")
                for source, identity in alignment_modules_by_source.items()
            }),
        },
        "fusion": [
            custom_fusion["identity"]
            if custom_fusion is not None
            else {
                "id": fusion_id,
                "version": "1.1.0",
                "accuracy_anchor": 0.95,
                "score_formula": "difficulty+abs(difficulty)*(accuracy/0.95-1)",
            }
            for fusion_id in selected_fusions
        ],
    }
    source_rules: dict[str, Any] = {}
    for source, source_metadata in sorted(aligned_summary["sources"].items()):
        alignment_identity = source_metadata["alignment_module"]
        source_rules[source] = {
            "alignment_module": alignment_identity.get("id"),
            "alignment_module_version": alignment_identity.get("version"),
            "alignment_module_fingerprint": alignment_identity.get("source_sha256"),
        }
        if "alignment" in custom_modules:
            source_rules[source]["timing_delta_rule"] = (
                f"custom:{alignment_identity.get('id')}@{alignment_identity.get('version')}"
            )
        if source == "malody":
            if "alignment" not in custom_modules:
                source_rules[source]["timing_delta_rule"] = MALODY_ALIGNMENT_RULE_VERSION
            source_rules[source].update({
                "client_versions": sorted({
                    int(version)
                    for version in source_metadata["client_versions"]
                }),
                "legacy_miss_window_rules": sorted({
                    str(rule)
                    for rule in source_metadata["legacy_miss_window_rules"]
                }),
            })
        elif source == "osu":
            source_rules[source].update({
                **(
                    {"timing_delta_rule": OSU_STABLE_ALIGNMENT_RULE_VERSION}
                    if "alignment" not in custom_modules
                    else {}
                ),
                "game_versions": sorted({
                    int(version)
                    for version in source_metadata["game_versions"]
                }),
            })
    for phase in phase_ids:
        if phase_states[phase]["status"] == "pending":
            phase_states[phase]["status"] = "skipped"
            phase_states[phase]["missing_reason"] = "该分析未执行此阶段。"
        elif phase_states[phase]["status"] == "running":
            phase_states[phase]["status"] = "completed"
        if phase_states[phase]["total"] is None:
            phase_states[phase]["total"] = (
                phase_states[phase]["processed"] + phase_states[phase]["rejected"]
            )
    active_phase = "complete"
    workflow = publish_trace("completed")
    result = {
        "dimensions": dimensions,
        "segments": segment_details,
        "trace": trace_payload(),
        "workflow": workflow,
        "summary": summary,
        "exclusions": dict(sorted(exclusions.items())),
        "exclusion_units": dict(sorted(exclusion_units.items())),
        "scan_exclusions": dict(sorted(scan_exclusions.items())),
        "scan_exclusion_units": dict(sorted(scan_exclusion_units.items())),
        "configuration_snapshot": {
            "algorithm_protocol_version": ALGORITHM_PROTOCOL_VERSION,
            "data_format_version": "canonical-1",
            **({
                "player_selection": {
                    "mode": "manual",
                    "original_player_keys": list(selected_player_keys),
                },
            } if manual_player_selection else {}),
            "selected_fusion": selected_fusion,
            "compare_fusion": compare_fusion,
            "manual_legacy_attributions": aligned_summary["manually_attributed_legacy_replays"],
            "source_types": aligned_summary["source_types"],
            "source_rules": source_rules,
            "blacklisted_replay_sha256": blacklisted_hashes,
            "chart_blacklisted_replay_sha256": chart_blocked_hashes,
            "exclusion_policy": policy_snapshot,
            "parameters": params,
            "module_selection": {
                stage: identity.get("id")
                for stage, identity in module_identities.items()
                if stage in {
                    "replay_parser",
                    "chart_parser",
                    "alignment",
                    "segmenter",
                    "selector",
                    "classifier",
                    "difficulty",
                    "rc_accuracy",
                    "ln_accuracy",
                }
            } | {"fusion": [identity.get("id") for identity in module_identities["fusion"]]},
            "modules": module_identities,
            "playback_rate_summary": {
                "transform_id": MALODY_PLAYBACK_TIME_TRANSFORM_ID,
                "transform_version": MALODY_PLAYBACK_TIME_TRANSFORM_VERSION,
                "malody_replay_count": aligned_summary["malody_replay_count"],
                "non_1x_replay_count": aligned_summary["non_1x_replay_count"],
                "rates": {
                    f"{rate:g}x": count
                    for rate, count in sorted(aligned_summary["playback_rates"].items())
                },
            },
        },
        "alignment": {
            "validated_replays": aligned_summary["aligned_replay_count"],
            "rejected_replays": max(0, filtered_replay_count - aligned_summary["aligned_replay_count"] - policy_excluded_replays),
            "policy_excluded_replays": policy_excluded_replays,
            "replay_rejections": replay_rejection_details,
            "rule": (
                "Malody 按 indexed 按下/抬起事件和谱面顺序重建 timing，不使用回放保存的判定信息；"
                "旧 .mr 需人工确认玩家身份、Mod 与完整 4K 按键映射，且仅支持单键谱面；"
                "osu!mania 按按键事件对齐，忽略 .osr 保存的判定计数。"
            ),
        },
    }
    alignment_results.close()
    return result
