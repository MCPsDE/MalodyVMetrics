from __future__ import annotations

import base64
import contextvars
import functools
import hashlib
import json
import os
import sqlite3
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterator

from backend.app.adapters.malody import MalodyFormatError
from backend.app.adapters.osu import ReplayFormatError
from backend.app.fingerprints import (
    FileChangedDuringReadError,
    _legacy_file_index_cache_key,
    _revision_for_open_file,
    content_fingerprint_with_revision,
    refresh_trusted_fingerprint_after_parse_miss,
)
from backend.app.module_runtime import (
    _FILE_CONTENT_SHA256_VERIFIED,
    execute_chart_parser,
    execute_replay_parser,
    parser_cache_key,
    resolve_stage_module,
)
from backend.app.mods import MALODY_INPUT_COMPATIBLE_MODS, MALODY_MRV_INPUT_COMPATIBLE_MODS
from backend.app.modules import ModuleRegistry
from backend.app.node_worker import NodeWorkerRequestError, NodeWorkerTransportError
from backend.app.store import CACHE_MISS, Store
from backend.formats import FormatError, parse_replay_metadata_dict


_active_scan_inventories: contextvars.ContextVar[list[_FileInventory] | None] = contextvars.ContextVar(
    "active_scan_inventories",
    default=None,
)
_active_scan_output_batch: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "active_scan_output_batch",
    default=None,
)
_SCAN_CHART_LOOKUP_CACHE_ENTRIES = 1024
_SCAN_CACHE_PREFETCH_BATCH_SIZE = 64
_PARSE_REJECTION_CACHE_KEY = "__scan_parse_rejection_v1__"


SUPPORTED_REPLAY_SUFFIXES = {".mrv", ".mr", ".osr"}
SUPPORTED_CHART_SUFFIXES = {".mc", ".mc_", ".osu"}
OSU_SUPPORTED_MOD_MASK = 0


class ScanCancelledError(Exception):
    pass


def _parser_payload(
    path: Path,
    content: bytes | None,
    fingerprint: str,
    *,
    include_content: bool = True,
) -> dict[str, Any]:
    file_format = path.suffix.casefold().lstrip(".")
    source = {
        "mrv": "malody",
        "mr": "malody",
        "osr": "osu",
        "mc": "malody",
        "mc_": "malody",
        "osu": "osu",
    }.get(file_format)
    if source is None:
        raise ValueError(f"不支持的文件后缀：{path.suffix or '<none>'}")
    payload = {
        "path": str(path),
        "format": file_format,
        "file_sha256": fingerprint,
        "source": source,
    }
    if include_content:
        if content is None:
            raise ValueError("自定义解析模块需要文件内容。")
        payload["content_base64"] = base64.b64encode(content).decode("ascii")
    return payload


def _verify_resolved_file_revision(
    path: Path,
    expected: tuple[int, int, int, int],
) -> None:
    with path.open("rb") as source:
        revision, _, _ = _revision_for_open_file(path, source)
    if revision != expected:
        raise FileChangedDuringReadError(f"文件分析期间发生变化，请重新扫描：{path.name}")


def _cache_parse_rejection(
    store: Store,
    stage: str,
    cache_key: str,
    path: Path,
    revision: tuple[int, int, int, int],
    module: dict[str, Any],
    error: Exception,
) -> None:
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (FileChangedDuringReadError, OSError, NodeWorkerTransportError)):
            return
        cause = cause.__cause__ or cause.__context__
    builtin = module.get("builtin") is True
    if isinstance(error, (MalodyFormatError, ReplayFormatError, FormatError)):
        pass
    elif isinstance(error, NodeWorkerRequestError) and builtin:
        pass
    elif isinstance(error, ValueError) and builtin:
        pass
    else:
        return
    _verify_resolved_file_revision(path, revision)
    if isinstance(error, MalodyFormatError):
        error_type = "malody_format"
    elif isinstance(error, ReplayFormatError):
        error_type = "replay_format"
    elif isinstance(error, FormatError):
        error_type = "format"
    elif isinstance(error, NodeWorkerRequestError):
        error_type = "node_worker_request"
    else:
        error_type = "value_error"
    store.put_cache(stage, cache_key, {
        _PARSE_REJECTION_CACHE_KEY: {
            "error_type": error_type,
            "message": str(error),
            "path": str(path),
        },
    })


def _raise_cached_parse_rejection(cached: Any, path: Path) -> None:
    if not isinstance(cached, dict):
        return
    rejection = cached.get(_PARSE_REJECTION_CACHE_KEY)
    if not isinstance(rejection, dict):
        return
    message = rejection.get("message")
    if not isinstance(message, str):
        return
    original_path = rejection.get("path")
    if isinstance(original_path, str) and original_path != str(path):
        message = message.replace(original_path, str(path))
    error_type = rejection.get("error_type")
    error_class = {
        "malody_format": MalodyFormatError,
        "replay_format": ReplayFormatError,
        "format": FormatError,
        "node_worker_request": NodeWorkerRequestError,
        "value_error": ValueError,
    }.get(error_type, ValueError)
    raise error_class(message)


def _read_chart(
    path: Path,
    store: Store,
    module: dict[str, Any],
    *,
    path_is_resolved: bool = False,
    fingerprint_details: tuple[str, tuple[int, int, int, int], bool] | None = None,
) -> dict[str, Any]:
    if not path_is_resolved:
        path = path.resolve(strict=True)
    fingerprint, revision, trusted_cache_hit = fingerprint_details or content_fingerprint_with_revision(
        store, path, path_is_resolved=True,
    )
    file_format = path.suffix.casefold().lstrip(".")
    expected_source = {
        "mc": "malody",
        "mc_": "malody",
        "osu": "osu",
    }.get(file_format)
    if expected_source is None:
        raise ValueError(f"不支持的谱面格式：{path.suffix or '<none>'}")
    payload = {
        "path": str(path),
        "format": file_format,
        "file_sha256": fingerprint,
        "source": expected_source,
    }
    key = parser_cache_key(module, payload)
    cached = store.get_cache("chart_parse", key)
    if cached is CACHE_MISS and trusted_cache_hit:
        fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
            store, path, fingerprint, revision, trusted_cache_hit,
        )
        payload["file_sha256"] = fingerprint
        key = parser_cache_key(module, payload)
        cached = store.get_cache("chart_parse", key)
    if cached is not CACHE_MISS:
        _verify_resolved_file_revision(path, revision)
        _raise_cached_parse_rejection(cached, path)
        return {
            **cached,
            "path": str(path),
            "file_fingerprint": fingerprint,
        }
    else:
        if module.get("builtin") is True:
            payload = _parser_payload(path, None, fingerprint, include_content=False)
        else:
            content = path.read_bytes()
            payload = _parser_payload(
                path,
                content,
                fingerprint,
            )
        try:
            parsed = execute_chart_parser(
                module,
                payload,
                _verified_content_token=_FILE_CONTENT_SHA256_VERIFIED,
            )
        except (ValueError, NodeWorkerRequestError) as error:
            _cache_parse_rejection(store, "chart_parse", key, path, revision, module, error)
            raise
        _verify_resolved_file_revision(path, revision)
        cached_chart = dict(parsed)
        cached_chart.pop("raw_text", None)
        cached_chart.pop("raw_mc_data", None)
        cached_chart.pop("path", None)
        store.put_cache("chart_parse", key, cached_chart)
    parsed["path"] = str(path)
    parsed["file_fingerprint"] = fingerprint
    return parsed


def _read_replay(
    path: Path,
    store: Store,
    module: dict[str, Any],
    *,
    path_is_resolved: bool = False,
    fingerprint_details: tuple[str, tuple[int, int, int, int], bool] | None = None,
) -> dict[str, Any]:
    if not path_is_resolved:
        path = path.resolve(strict=True)
    fingerprint, revision, trusted_cache_hit = fingerprint_details or content_fingerprint_with_revision(
        store, path, path_is_resolved=True,
    )
    file_format = path.suffix.casefold().lstrip(".")
    expected_source = {
        "mrv": "malody",
        "mr": "malody",
        "osr": "osu",
    }.get(file_format)
    if expected_source is None:
        raise ValueError(f"不支持的回放格式：{path.suffix or '<none>'}")
    payload = {
        "path": str(path),
        "format": file_format,
        "file_sha256": fingerprint,
        "source": expected_source,
    }
    key = parser_cache_key(module, payload)
    cached = store.get_cache("replay_parse", key)
    if cached is CACHE_MISS and trusted_cache_hit:
        fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
            store, path, fingerprint, revision, trusted_cache_hit,
        )
        payload["file_sha256"] = fingerprint
        key = parser_cache_key(module, payload)
        cached = store.get_cache("replay_parse", key)
    if cached is not CACHE_MISS:
        _verify_resolved_file_revision(path, revision)
        _raise_cached_parse_rejection(cached, path)
        return {
            **cached,
            "path": str(path),
            "file_fingerprint": fingerprint,
        }
    else:
        if module.get("builtin") is True:
            payload = _parser_payload(path, None, fingerprint, include_content=False)
        else:
            content = path.read_bytes()
            payload = _parser_payload(
                path,
                content,
                fingerprint,
            )
        try:
            parsed = execute_replay_parser(
                module,
                payload,
                _verified_content_token=_FILE_CONTENT_SHA256_VERIFIED,
            )
        except (ValueError, NodeWorkerRequestError) as error:
            _cache_parse_rejection(store, "replay_parse", key, path, revision, module, error)
            raise
        _verify_resolved_file_revision(path, revision)
        cached_replay = dict(parsed)
        cached_replay.pop("path", None)
        store.put_cache("replay_parse", key, cached_replay)
    parsed["path"] = str(path)
    parsed["file_fingerprint"] = fingerprint
    return parsed


def _read_replay_metadata(
    path: Path,
    store: Store,
    module: dict[str, Any],
    *,
    path_is_resolved: bool = False,
    fingerprint_details: tuple[str, tuple[int, int, int, int], bool] | None = None,
) -> dict[str, Any]:
    """Read scan-stage replay metadata without expanding Malody event cells."""
    if not module.get("builtin") or path.suffix.casefold() != ".mrv":
        return _read_replay(
            path,
            store,
            module,
            path_is_resolved=path_is_resolved,
            fingerprint_details=fingerprint_details,
        )
    if not path_is_resolved:
        path = path.resolve(strict=True)
    fingerprint, revision, trusted_cache_hit = fingerprint_details or content_fingerprint_with_revision(
        store, path, path_is_resolved=True,
    )
    payload = {
        "path": str(path),
        "format": "mrv",
        "file_sha256": fingerprint,
        "source": "malody",
    }
    key = parser_cache_key(module, payload)
    metadata_key = f"metadata-v1:{key}"
    cached = store.get_cache("replay_metadata_parse", metadata_key)
    if cached is CACHE_MISS and trusted_cache_hit:
        fingerprint, revision = refresh_trusted_fingerprint_after_parse_miss(
            store, path, fingerprint, revision, trusted_cache_hit,
        )
        payload["file_sha256"] = fingerprint
        metadata_key = f"metadata-v1:{parser_cache_key(module, payload)}"
        cached = store.get_cache("replay_metadata_parse", metadata_key)
    if cached is CACHE_MISS:
        try:
            cached = parse_replay_metadata_dict(path)
        except (ValueError, NodeWorkerRequestError) as error:
            _cache_parse_rejection(
                store,
                "replay_metadata_parse",
                metadata_key,
                path,
                revision,
                module,
                error,
            )
            raise
        _verify_resolved_file_revision(path, revision)
        store.put_cache("replay_metadata_parse", metadata_key, cached)
    else:
        _verify_resolved_file_revision(path, revision)
        _raise_cached_parse_rejection(cached, path)
    return {
        **cached,
        "source": "malody",
        "path": str(path),
        "file_fingerprint": fingerprint,
        "records": [],
    }


class _FileInventory:
    def __init__(
        self,
        roots: list[Path],
        suffixes: set[str],
        inventory_directory: Path,
        on_progress: Callable[[int], None] | None = None,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="malody-scan-",
            dir=inventory_directory,
        )
        self._connection: sqlite3.Connection | None = None
        try:
            database_path = Path(self._temporary_directory.name) / "files.sqlite3"
            self._connection = sqlite3.connect(database_path, isolation_level=None)
            self._connection.execute("PRAGMA journal_mode=OFF")
            self._connection.execute("PRAGMA synchronous=OFF")
            self._connection.execute("PRAGMA cache_size=-2048")
            self._connection.execute(
                "CREATE TABLE files (path_key TEXT PRIMARY KEY, path TEXT NOT NULL) WITHOUT ROWID"
            )
            self._connection.execute("BEGIN")
            self.count = 0
            pending: list[tuple[str, str]] = []
            inventory_path = Path(self._temporary_directory.name).resolve()
            for root in roots:
                inspected = 0
                visited_entries = 0
                directories: list[Any] = []

                def push_directory(directory: Path) -> None:
                    try:
                        directories.append(os.scandir(directory))
                    except OSError:
                        pass

                push_directory(root)
                try:
                    while directories:
                        if cancel_requested is not None and cancel_requested():
                            raise ScanCancelledError()
                        entries = directories[-1]
                        try:
                            entry = next(entries)
                        except StopIteration:
                            entries.close()
                            directories.pop()
                            continue
                        except OSError:
                            entries.close()
                            directories.pop()
                            continue
                        visited_entries += 1
                        if visited_entries % 256 == 0 and cancel_requested is not None:
                            if cancel_requested():
                                raise ScanCancelledError()
                        try:
                            is_directory = entry.is_dir()
                        except OSError:
                            is_directory = False
                        if is_directory:
                            path = Path(entry.path)
                            if entry.is_symlink():
                                continue
                            if path == inventory_path or inventory_path in path.parents:
                                continue
                            push_directory(path)
                            continue
                        inspected += 1
                        if on_progress is not None and inspected % 256 == 0:
                            if cancel_requested is not None and cancel_requested():
                                raise ScanCancelledError()
                            on_progress(256)
                        name = entry.name
                        suffix_start = name.rfind(".")
                        suffix = (
                            name[suffix_start:].lower()
                            if suffix_start > 0 and suffix_start < len(name) - 1
                            else ""
                        )
                        if suffix not in suffixes or entry.is_symlink():
                            continue
                        path = Path(entry.path)
                        resolved_path = str(path.resolve())
                        pending.append((resolved_path.casefold(), resolved_path))
                        if len(pending) == 512:
                            self._insert_paths(pending)
                            pending.clear()
                finally:
                    while directories:
                        directories.pop().close()
                remainder = inspected % 256
                if on_progress is not None and remainder:
                    on_progress(remainder)
            if pending:
                self._insert_paths(pending)
            self._connection.commit()
        except BaseException:
            self.close()
            raise
        active_inventories = _active_scan_inventories.get()
        if active_inventories is not None:
            active_inventories.append(self)

    def _insert_paths(self, paths: list[tuple[str, str]]) -> None:
        if self._connection is None:
            raise RuntimeError("扫描文件索引已关闭")
        cursor = self._connection.executemany(
            "INSERT OR IGNORE INTO files (path_key, path) VALUES (?, ?)",
            paths,
        )
        self.count += cursor.rowcount

    def __len__(self) -> int:
        return self.count

    def __iter__(self) -> Iterator[Path]:
        if self._connection is None:
            return
        cursor = self._connection.execute("SELECT path FROM files ORDER BY path_key")
        try:
            for row in cursor:
                yield Path(row[0])
        finally:
            if self._connection is not None:
                cursor.close()

    def close(self) -> None:
        if self._connection is not None:
            connection = self._connection
            self._connection = None
            try:
                connection.close()
            finally:
                self._temporary_directory.cleanup()
        else:
            self._temporary_directory.cleanup()

    def __del__(self) -> None:
        try:
            self.close()
        except (OSError, sqlite3.Error):
            pass


def _iter_files(
    roots: list[Path],
    suffixes: set[str],
    inventory_directory: Path,
    on_progress: Callable[[int], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> _FileInventory:
    return _FileInventory(
        roots,
        suffixes,
        inventory_directory,
        on_progress,
        cancel_requested,
    )


def _close_scan_inventories(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        inventories: list[_FileInventory] = []
        token = _active_scan_inventories.set(inventories)
        try:
            return function(*args, **kwargs)
        finally:
            _active_scan_inventories.reset(token)
            for inventory in reversed(inventories):
                try:
                    inventory.close()
                except (OSError, sqlite3.Error):
                    pass

    return wrapped


class _ScanCacheWriteBatch:
    def __init__(self, store: Store, batch_size: int = 256) -> None:
        self._store = store
        self._batch_size = batch_size
        self._pending: dict[tuple[str, str], Any] = {}
        self._prefetched: dict[tuple[str, str], Any] = {}
        self._prefetched_keys: set[tuple[str, str]] = set()

    def get_cache(self, stage: str, cache_key: str) -> Any:
        identity = (stage, cache_key)
        if identity in self._pending:
            return self._pending[identity]
        if identity in self._prefetched_keys:
            return self._prefetched.get(identity, CACHE_MISS)
        return self._store.get_cache(stage, cache_key)

    def clear_prefetched_cache(self) -> None:
        self._prefetched.clear()
        self._prefetched_keys.clear()

    def prefetch_cache(self, stage: str, cache_keys: list[str]) -> None:
        keys = tuple(dict.fromkeys(key for key in cache_keys if key))
        if not keys:
            return
        get_cache_many = getattr(self._store, "get_cache_many", None)
        if callable(get_cache_many):
            cached = get_cache_many(stage, keys)
        else:
            cached = {
                key: value
                for key in keys
                if (value := self._store.get_cache(stage, key)) is not CACHE_MISS
            }
        self._prefetched_keys.update((stage, key) for key in keys)
        self._prefetched.update(
            ((stage, key), value)
            for key, value in cached.items()
        )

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


def _batch_scan_cache_writes(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapped(store: Store, *args: Any, **kwargs: Any) -> Any:
        cache_store = _ScanCacheWriteBatch(store)
        try:
            return function(cache_store, *args, **kwargs)
        finally:
            cache_store.flush()

    return wrapped


def _path_batches(paths: Iterator[Path], batch_size: int) -> Iterator[list[Path]]:
    batch: list[Path] = []
    for path in paths:
        batch.append(path)
        if len(batch) == batch_size:
            yield batch
            batch = []
    if batch:
        yield batch


def _prefetch_scan_cache_batch(
    store: Any,
    paths: list[Path],
    module: dict[str, Any],
    *,
    replay_metadata: bool,
    cancel_requested: Callable[[], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    clear_prefetched_cache = getattr(store, "clear_prefetched_cache", None)
    if callable(clear_prefetched_cache):
        clear_prefetched_cache()

    file_index_keys = [os.path.normcase(str(path)) for path in paths]
    prefetch_cache = getattr(store, "prefetch_cache", None)
    if callable(prefetch_cache):
        prefetch_cache("file_index", file_index_keys)
    legacy_file_index_keys = [
        _legacy_file_index_cache_key(path_key)
        for path_key in file_index_keys
        if store.get_cache("file_index", path_key) is CACHE_MISS
    ]
    if callable(prefetch_cache) and legacy_file_index_keys:
        prefetch_cache("file_index", legacy_file_index_keys)

    prepared: dict[str, dict[str, Any]] = {}
    cache_keys_by_stage: dict[str, list[str]] = {}
    for path in paths:
        if cancel_requested is not None and cancel_requested():
            raise ScanCancelledError()
        try:
            fingerprint_details = content_fingerprint_with_revision(
                store,
                path,
                path_is_resolved=True,
            )
            fingerprint = fingerprint_details[0]
            file_format = path.suffix.casefold().lstrip(".")
            source = {
                "mrv": "malody",
                "mr": "malody",
                "osr": "osu",
                "mc": "malody",
                "mc_": "malody",
                "osu": "osu",
            }[file_format]
            payload = {
                "path": str(path),
                "format": file_format,
                "file_sha256": fingerprint,
                "source": source,
            }
            parser_key = parser_cache_key(module, payload)
            metadata_cache = (
                replay_metadata
                and module.get("builtin")
                and file_format == "mrv"
            )
            cache_stage = "replay_metadata_parse" if metadata_cache else (
                "replay_parse" if replay_metadata else "chart_parse"
            )
            cache_key = f"metadata-v1:{parser_key}" if metadata_cache else parser_key
            prepared[str(path)] = {"fingerprint_details": fingerprint_details}
            cache_keys_by_stage.setdefault(cache_stage, []).append(cache_key)
        except (
            OSError,
            ReplayFormatError,
            MalodyFormatError,
            ValueError,
            NodeWorkerRequestError,
            NodeWorkerTransportError,
        ) as error:
            prepared[str(path)] = {"error": error}

    if callable(prefetch_cache):
        for stage, cache_keys in cache_keys_by_stage.items():
            prefetch_cache(stage, cache_keys)
    return prepared


def _iter_cache_prefetched_paths(
    paths: Iterator[Path],
    store: Any,
    module: dict[str, Any],
    *,
    replay_metadata: bool,
    cancel_requested: Callable[[], bool] | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    for path_batch in _path_batches(paths, _SCAN_CACHE_PREFETCH_BATCH_SIZE):
        prepared_paths = _prefetch_scan_cache_batch(
            store,
            path_batch,
            module,
            replay_metadata=replay_metadata,
            cancel_requested=cancel_requested,
        )
        for path in path_batch:
            yield path, prepared_paths[str(path)]


class _ScanOutputWriteBatch:
    def __init__(self, store: Any, scan_id: str, batch_size: int = 256) -> None:
        self._store = store
        self._scan_id = scan_id
        self._batch_size = batch_size
        self.pending_scan_charts: list[dict[str, Any]] = []
        self.pending_scan_files: list[dict[str, Any]] = []
        self.pending_scan_items: list[dict[str, Any]] = []

    def append_chart(self, record: dict[str, Any]) -> None:
        self.pending_scan_charts.append(record)
        if len(self.pending_scan_charts) >= self._batch_size:
            self.flush_scan_charts()

    def append_file(self, record: dict[str, Any]) -> None:
        self.pending_scan_files.append(record)
        if len(self.pending_scan_files) >= self._batch_size:
            self.flush_scan_files()

    def append_item(self, record: dict[str, Any]) -> None:
        self.pending_scan_items.append(record)
        if len(self.pending_scan_items) >= self._batch_size:
            self.flush_scan_items()

    def flush_scan_charts(self) -> None:
        if self.pending_scan_charts:
            self._store.put_scan_charts(self._scan_id, self.pending_scan_charts)
            self.pending_scan_charts.clear()

    def flush_scan_files(self) -> None:
        if self.pending_scan_files:
            self._store.put_scan_files(self._scan_id, self.pending_scan_files)
            self.pending_scan_files.clear()

    def flush_scan_items(self) -> None:
        if self.pending_scan_items:
            self._store.put_scan_items(self._scan_id, self.pending_scan_items)
            self.pending_scan_items.clear()

    def flush(self) -> None:
        first_error: Exception | None = None
        for flush_batch in (
            self.flush_scan_charts,
            self.flush_scan_files,
            self.flush_scan_items,
        ):
            try:
                flush_batch()
            except Exception as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


def _batch_scan_output_writes(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapped(store: Store, *args: Any, **kwargs: Any) -> Any:
        scan_id = kwargs.get("scan_id")
        if scan_id is None:
            return function(store, *args, **kwargs)
        write_batch = _ScanOutputWriteBatch(store, scan_id)
        token = _active_scan_output_batch.set(write_batch)
        try:
            return function(store, *args, **kwargs)
        finally:
            _active_scan_output_batch.reset(token)
            write_batch.flush()

    return wrapped


def _validate_directories(raw_values: list[str], label: str) -> list[Path]:
    roots: list[Path] = []
    for raw_value in raw_values:
        if not raw_value or not raw_value.strip():
            continue
        candidate = Path(raw_value.strip()).expanduser()
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as error:
            raise ValueError(f"{label}目录不可访问：{raw_value}") from error
        if not resolved.is_dir():
            raise ValueError(f"{label}路径不是目录：{raw_value}")
        roots.append(resolved)
    if not roots:
        raise ValueError(f"请至少选择一个{label}目录。")
    return roots


def _player_key(replay: dict[str, Any]) -> str | None:
    name = replay.get("player_name")
    if not isinstance(name, str) or not name.strip():
        return None
    normalized = name.strip().casefold()
    if replay.get("source") == "malody":
        user_id = replay.get("user_id")
        if user_id not in (None, 0):
            return f"malody:id:{user_id}:name:{normalized}"
        if replay.get("format") == "mr" and replay.get("legacy_confirmation"):
            return f"malody:manual:{normalized}"
        return f"malody:name:{normalized}"
    return f"osu:name:{normalized}"


def _legacy_confirmation_error(
    replay: dict[str, Any],
    confirmation: dict[str, Any],
) -> str | None:
    if not isinstance(replay.get("player_name"), str) or not replay["player_name"].strip():
        return "旧 .mr 必须填写玩家名称"
    if confirmation.get("file_sha256") != replay.get("file_fingerprint"):
        return "旧 .mr 人工确认未绑定当前回放文件指纹"
    confirmation_file_hash = confirmation.get("file_sha256")
    replay_file_hash = replay.get("file_fingerprint")
    if (
        not isinstance(confirmation_file_hash, str)
        or not isinstance(replay_file_hash, str)
        or confirmation_file_hash != replay_file_hash
    ):
        return "旧 .mr 人工确认未绑定当前回放文件指纹"
    user_id = replay.get("user_id")
    if user_id is not None and (
        isinstance(user_id, bool)
        or not isinstance(user_id, int)
        or user_id <= 0
    ):
        return "旧 .mr 人工填写的用户 ID 必须是正整数"
    if confirmation.get("identity_confirmed") is not True:
        return "旧 .mr 玩家身份尚未人工确认"
    if confirmation.get("mods_confirmed") is not True:
        return "旧 .mr Mod 条件尚未人工确认"
    key_to_lane = confirmation.get("key_to_lane")
    if not isinstance(key_to_lane, dict) or len(key_to_lane) != 4:
        return "旧 .mr 缺少完整 4K 按键轨道映射"
    try:
        key_codes = [int(key) for key in key_to_lane]
        lanes = [int(value) for value in key_to_lane.values()]
    except (TypeError, ValueError):
        return "旧 .mr 按键轨道映射无效"
    if any(code <= 0 for code in key_codes) or len(set(key_codes)) != 4 or set(lanes) != {0, 1, 2, 3}:
        return "旧 .mr 按键轨道映射无效"
    return None


def _player_record(replay: dict[str, Any]) -> dict[str, Any] | None:
    name = replay.get("player_name")
    key = _player_key(replay)
    if not key or not isinstance(name, str):
        return None
    return {
        "key": key,
        "name": name.strip(),
        "user_id": replay.get("user_id"),
        "source": replay.get("source"),
        "identity_source": "manual" if replay.get("format") == "mr" else "replay",
    }


def _exclusion_reason(replay: dict[str, Any]) -> str | None:
    if replay.get("format") in {"mrv", "osr"}:
        player_name = replay.get("player_name")
        if not isinstance(player_name, str) or not player_name.strip():
            return "回放缺少玩家名称"

    if replay.get("source") == "malody":
        is_legacy = replay.get("format") == "mr"
        confirmation = replay.get("legacy_confirmation")
        if is_legacy:
            if not isinstance(confirmation, dict):
                return "旧 .mr 缺少玩家身份，需人工确认身份、Mod 与按键映射"
            confirmation_error = _legacy_confirmation_error(replay, confirmation)
            if confirmation_error:
                return confirmation_error
        if replay.get("mode") != 0:
            return "非 Key 模式回放"
        mods = replay.get("mods") or []
        compatible_mods = MALODY_INPUT_COMPATIBLE_MODS
        if replay.get("format") == "mrv":
            compatible_mods = MALODY_MRV_INPUT_COMPATIBLE_MODS | {"Luck", "Less", "Thumb"}
        if any(mod not in compatible_mods for mod in mods):
            return "包含不支持的 Mod"
        if "Luck" in mods and replay.get("format") == "mr":
            return "旧 .mr 的 Luck 变换尚未可靠复原"
        if "Luck" in mods and {"Flip", "Invert"}.intersection(mods):
            return "Luck 与 Flip/Invert Mod 组合无效"
        return None

    if replay.get("source") == "osu":
        mods = int(replay.get("mods", 0))
        if replay.get("mode") != 3:
            return "非 osu!mania 回放"
        if mods & ~OSU_SUPPORTED_MOD_MASK:
            return "包含暂不支持的 osu! Mod"
        return None
    return "未知回放来源"


@_close_scan_inventories
@_batch_scan_cache_writes
@_batch_scan_output_writes
def scan_directories(
    store: Store,
    replay_directories: list[str],
    chart_directories: list[str],
    progress: Callable[[float, str], None] | None = None,
    *,
    scan_id: str | None = None,
    module_registry: ModuleRegistry | None = None,
    trusted_modules: dict[str, Any] | None = None,
    module_selection: dict[str, str] | None = None,
    module_parameters: dict[str, Any] | None = None,
    node_worker: Any = None,
    legacy_confirmations: dict[str, dict[str, Any]] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    activity: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if cancel_requested is not None and cancel_requested():
        raise ScanCancelledError()
    replay_roots = _validate_directories(replay_directories, "回放")
    chart_roots = _validate_directories(chart_directories, "谱面")
    scan_output_batch = _active_scan_output_batch.get() if scan_id is not None else None
    if scan_id is not None:
        store.clear_scan_inventory(scan_id)
    registry = module_registry or ModuleRegistry()
    trusted_records = trusted_modules if isinstance(trusted_modules, dict) else {}
    if module_selection is not None and not isinstance(module_selection, dict):
        raise ValueError("module_selection 必须是对象。")
    if module_parameters is not None and not isinstance(module_parameters, dict):
        raise ValueError("module_parameters 必须是对象。")
    selections = module_selection or {}
    supplied_parameters = module_parameters or {}
    selected_modules: dict[str, dict[str, Any]] = {}
    for stage, default_id in (
        ("replay_parser", "auto-replay-parser"),
        ("chart_parser", "auto-chart-parser"),
    ):
        selected_id = selections.get(stage, default_id)
        if not isinstance(selected_id, str):
            raise ValueError(f"{stage} 模块 ID 必须是文本。")
        selected_modules[stage] = resolve_stage_module(
            registry,
            trusted_records,
            node_worker,
            stage,
            selected_id,
            supplied_parameters.get(selected_id, {}),
        )

    ensure_worker_fingerprint = getattr(node_worker, "ensure_source_fingerprint", None)
    if callable(ensure_worker_fingerprint):
        worker_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    stage: module["identity"]
                    for stage, module in selected_modules.items()
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        ensure_worker_fingerprint(worker_fingerprint)

    enumerated_files = 0
    reported_progress = 1

    def report_enumeration(count: int, label: str) -> None:
        nonlocal enumerated_files, reported_progress
        if cancel_requested is not None and cancel_requested():
            raise ScanCancelledError()
        enumerated_files += count
        next_progress = min(5, 1 + enumerated_files // 256)
        reported_progress = max(reported_progress, next_progress)
        if progress:
            progress(
                reported_progress,
                f"枚举{label}目录，已检查约 {enumerated_files} 个文件…",
            )

    if progress:
        progress(1, "开始枚举回放与谱面目录…")
    replay_paths = _iter_files(
        replay_roots,
        SUPPORTED_REPLAY_SUFFIXES,
        store.database_path.parent,
        lambda count: report_enumeration(count, "回放"),
        cancel_requested,
    )
    chart_paths = _iter_files(
        chart_roots,
        SUPPORTED_CHART_SUFFIXES,
        store.database_path.parent,
        lambda count: report_enumeration(count, "谱面"),
        cancel_requested,
    )
    if progress:
        progress(6, f"目录清单完成：{len(replay_paths)} 个回放、{len(chart_paths)} 张谱面")
    total_units = max(1, len(replay_paths) + len(chart_paths))
    finished_units = 0
    exclusions: dict[str, int] = {}
    chart_rejected_count = 0
    charts_by_hash: dict[str, list[dict[str, Any]]] = {}
    scan_chart_match_cache: OrderedDict[tuple[str, str, str], dict[str, Any] | None] = OrderedDict()
    file_views: list[dict[str, Any]] = []

    def record_file(file_view: dict[str, Any]) -> None:
        if scan_id is None:
            file_views.append(file_view)
        else:
            scan_output_batch.append_file(file_view)

    chart_parser = selected_modules["chart_parser"]
    replay_parser = selected_modules["replay_parser"]

    def tick(stage_name: str) -> None:
        nonlocal finished_units
        if cancel_requested is not None and cancel_requested():
            raise ScanCancelledError()
        finished_units += 1
        if progress:
            progress(
                min(95.0, 6.0 + finished_units / total_units * 88.0),
                f"{stage_name}（{finished_units}/{total_units}）",
            )

    chart_paths_with_cache = _iter_cache_prefetched_paths(
        iter(chart_paths),
        store,
        chart_parser,
        replay_metadata=False,
        cancel_requested=cancel_requested,
    )
    for chart_order, (chart_path, prepared) in enumerate(chart_paths_with_cache):
        try:
            if "error" in prepared:
                raise prepared["error"]
            chart = _read_chart(
                chart_path,
                store,
                chart_parser,
                path_is_resolved=True,
                fingerprint_details=prepared["fingerprint_details"],
            )
            chart_record = {
                "path": str(chart_path),
                "name": chart_path.name,
                "source": chart["source"],
                "chart_hash": chart["chart_hash"],
                "key_count": chart["key_count"],
                "mode": chart["mode"],
                "file_fingerprint": chart["file_fingerprint"],
            }
            if scan_id is None:
                charts_by_hash.setdefault(chart["chart_hash"].casefold(), []).append(chart_record)
            else:
                scan_output_batch.append_chart({**chart_record, "scan_order": chart_order})
            if activity:
                activity({
                    "stage": "chart_parse", "file_name": chart_path.name,
                    "chart_path": str(chart_path), "status": "parsed",
                    "data": {
                        "chart_hash": chart["chart_hash"], "key_count": chart["key_count"],
                        "mode": chart["mode"], "note_count": len(chart.get("notes", [])),
                        "source": chart["source"],
                    },
                })
        except (OSError, ValueError, ReplayFormatError, MalodyFormatError, NodeWorkerRequestError, NodeWorkerTransportError) as error:
            reason = f"谱面解析失败：{error}"
            exclusions[reason] = exclusions.get(reason, 0) + 1
            chart_rejected_count += 1
            record_file({
                "chart_path": str(chart_path),
                "chart_name": chart_path.name,
                "status": "rejected",
                "reason": reason,
            })
            if activity:
                activity({
                    "stage": "chart_parse", "file_name": chart_path.name, "status": "rejected",
                    "rejection": {"reason": reason}, "data": {},
                })
        tick("解析谱面")

    if scan_output_batch is not None:
        scan_output_batch.flush_scan_charts()

    players: dict[str, dict[str, Any]] = {}
    analysis_items: list[dict[str, Any]] = []
    matched_count = 0
    eligible_count = 0
    confirmations = {
        str(Path(path).expanduser().resolve()).casefold(): value
        for path, value in (legacy_confirmations or {}).items()
        if isinstance(path, str) and isinstance(value, dict)
    }
    replay_paths_with_cache = _iter_cache_prefetched_paths(
        iter(replay_paths),
        store,
        replay_parser,
        replay_metadata=True,
        cancel_requested=cancel_requested,
    )
    for replay_path, prepared in replay_paths_with_cache:
        try:
            if "error" in prepared:
                raise prepared["error"]
            replay = _read_replay_metadata(
                replay_path,
                store,
                replay_parser,
                path_is_resolved=True,
                fingerprint_details=prepared["fingerprint_details"],
            )
        except (OSError, ReplayFormatError, MalodyFormatError, ValueError, NodeWorkerRequestError, NodeWorkerTransportError) as error:
            reason = f"回放解析失败：{error}"
            exclusions[reason] = exclusions.get(reason, 0) + 1
            record_file({
                "replay_path": str(replay_path),
                "replay_name": replay_path.name,
                "status": "rejected",
                "reason": reason,
            })
            if activity:
                activity({
                    "stage": "replay_parse", "file_name": replay_path.name, "status": "rejected",
                    "rejection": {"reason": reason}, "data": {},
                })
            tick("解析回放")
            continue
        legacy_confirmation = None
        legacy_confirmation_stale = False
        if replay.get("format") == "mr":
            legacy_confirmation = confirmations.get(str(replay_path).casefold())
            if legacy_confirmation is not None:
                if legacy_confirmation.get("file_sha256") != replay.get("file_fingerprint"):
                    legacy_confirmation_stale = True
                    legacy_confirmation = None
                else:
                    replay["legacy_confirmation"] = legacy_confirmation
                    replay["player_name"] = str(legacy_confirmation.get("player_name", "")).strip() or None
                    raw_user_id = legacy_confirmation.get("user_id")
                    try:
                        replay["user_id"] = None if raw_user_id in (None, "") else int(raw_user_id)
                    except (TypeError, ValueError):
                        replay["user_id"] = None

        chart_hash = str(replay.get("chart_hash") or "").casefold()
        replay_source = str(replay.get("source") or "")
        replay_format = str(replay.get("format") or "").casefold()
        if scan_id is None:
            chart_candidates = charts_by_hash.get(chart_hash, [])
            chart = next((
                candidate
                for candidate in chart_candidates
                if candidate.get("source") == replay.get("source")
                or (
                    replay_source == "malody"
                    and replay_format in {"mrv", "mr"}
                    and candidate.get("source") == "osu"
                    and candidate.get("mode") == 3
                    and candidate.get("key_count") == 4
                )
            ), None)
        else:
            lookup_key = (chart_hash, replay_source, replay_format)
            if lookup_key in scan_chart_match_cache:
                chart = scan_chart_match_cache[lookup_key]
                scan_chart_match_cache.move_to_end(lookup_key)
            else:
                find_first_chart = getattr(store, "find_first_scan_chart", None)
                if callable(find_first_chart):
                    chart = find_first_chart(
                        scan_id,
                        chart_hash,
                        replay_source,
                        replay_format,
                    )
                else:
                    chart_candidates = store.find_scan_charts(scan_id, chart_hash)
                    chart_candidates = sorted(
                        enumerate(chart_candidates),
                        key=lambda entry: (entry[1].get("scan_order", entry[0]), entry[0]),
                    )
                    chart = next((
                        candidate
                        for _, candidate in chart_candidates
                        if candidate.get("source") == replay.get("source")
                        or (
                            replay_source == "malody"
                            and replay_format in {"mrv", "mr"}
                            and candidate.get("source") == "osu"
                            and candidate.get("mode") == 3
                            and candidate.get("key_count") == 4
                        )
                    ), None)
                if len(scan_chart_match_cache) >= _SCAN_CHART_LOOKUP_CACHE_ENTRIES:
                    scan_chart_match_cache.popitem(last=False)
                scan_chart_match_cache[lookup_key] = chart
        reason = _exclusion_reason(replay)
        if legacy_confirmation_stale:
            reason = "旧 .mr 文件内容已变化，须基于当前回放指纹重新确认"
        if chart is not None:
            matched_count += 1
        if chart is None:
            reason = reason or "未找到谱面哈希匹配项"
        if reason:
            exclusions[reason] = exclusions.get(reason, 0) + 1
        else:
            eligible_count += 1

        player = _player_record(replay)
        if player and chart is not None and reason is None:
            player_entry = players.setdefault(player["key"], {
                **player,
                "replay_count": 0,
                "chart_hashes": set(),
            })
            player_entry["replay_count"] += 1
            player_entry["chart_hashes"].add(chart_hash)
        record_file({
            "replay_path": str(replay_path),
            "replay_name": replay_path.name,
            "chart_path": chart["path"] if chart else None,
            "chart_name": chart["name"] if chart else None,
            "player_name": replay.get("player_name"),
            "player_key": _player_key(replay),
            "user_id": replay.get("user_id"),
            "source": replay.get("source"),
            "status": "matched" if chart and reason is None else "rejected",
            "reason": reason,
            "eligible": reason is None and chart is not None,
            "chart_hash": chart_hash or None,
            "format": replay.get("format"),
            "legacy_metadata": ({
                "client_version": replay.get("client_version"),
                "file_sha256": replay.get("file_fingerprint"),
                "mode": replay.get("mode"),
                "mods": replay.get("mods"),
                "judge_level": (replay.get("score_summary") or {}).get("judge_level"),
                "judgements": {
                    category: (replay.get("score_summary") or {}).get(category)
                    for category in ("best", "cool", "good", "miss")
                },
                "confirmation": legacy_confirmation,
            } if replay.get("format") == "mr" else None),
        })
        if chart:
            analysis_item = {
                "replay_path": str(replay_path),
                "replay_hash": replay.get("file_fingerprint"),
                "chart_path": chart["path"],
                "chart_hash": chart["chart_hash"],
                "player_key": _player_key(replay),
                "player_name": replay.get("player_name"),
                "user_id": replay.get("user_id"),
                "source": replay.get("source"),
                "identity_source": "manual" if replay.get("format") == "mr" else "replay",
                "eligible": reason is None,
                "exclusion_reason": reason,
                "format": replay.get("format"),
                "client_version": replay.get("client_version"),
                "game_version": replay.get("game_version"),
                "legacy_confirmation": legacy_confirmation,
            }
            if scan_id is None:
                analysis_items.append(analysis_item)
            else:
                scan_output_batch.append_item(analysis_item)
        if activity:
            activity({
                "stage": "replay_parse", "file_name": replay_path.name,
                "player_name": replay.get("player_name"),
                "chart_path": chart["path"] if chart else None,
                "status": "matched" if chart and reason is None else "rejected",
                "rejection": {"reason": reason} if reason else None,
                "data": {
                    "chart_hash": chart_hash, "user_id": replay.get("user_id"),
                    "record_count": len(replay.get("records", [])),
                    "frame_count": len(replay.get("frames", [])),
                    "matched_count": matched_count, "eligible_count": eligible_count,
                    "source": replay.get("source"), "mods": replay.get("mods"),
                },
            })
        tick("解析回放")

    player_list = []
    for entry in players.values():
        chart_hashes = entry.pop("chart_hashes")
        entry["chart_count"] = len(chart_hashes)
        player_list.append(entry)
    player_list.sort(key=lambda player: (player["source"] or "", player["name"].casefold(), str(player.get("user_id") or "")))
    if progress:
        progress(100, "扫描完成")
    result = {
        "status": "completed",
        "players": player_list,
        "files": file_views if scan_id is None else [],
        "items": analysis_items if scan_id is None else [],
        "replay_count": len(replay_paths),
        "chart_count": len(chart_paths),
        "file_count": len(replay_paths) + chart_rejected_count,
        "matched_count": matched_count,
        "eligible_count": eligible_count,
        "rejected_count": sum(exclusions.values()),
        "rejected_replay_count": len(replay_paths) - eligible_count,
        "rejected_chart_count": chart_rejected_count,
        "exclusions": dict(sorted(exclusions.items())),
        "exclusion_units": {
            reason: "谱面文件" if reason.startswith("谱面解析失败：") else "回放文件"
            for reason in exclusions
        },
        "message": f"扫描 {len(replay_paths)} 个回放，发现 {len(player_list)} 位玩家。",
        "replay_directories": [str(root) for root in replay_roots],
        "chart_directories": [str(root) for root in chart_roots],
        "module_config": {
            "module_selection": {
                "replay_parser": replay_parser["id"],
                "chart_parser": chart_parser["id"],
            },
            "module_parameters": {
                module["id"]: module["identity"]["parameters"]
                for module in selected_modules.values()
            },
            "modules": {
                stage: module["snapshot"]
                for stage, module in selected_modules.items()
            },
        },
        "legacy_confirmations": {
            str(Path(path).expanduser().resolve()): confirmation
            for path, confirmation in (legacy_confirmations or {}).items()
            if isinstance(path, str) and isinstance(confirmation, dict)
        },
    }
    if scan_id is not None:
        result["inventory_storage_id"] = scan_id
    return result
