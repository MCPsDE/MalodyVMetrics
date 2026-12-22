from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO
from weakref import WeakValueDictionary, ref

from backend.app.store import CACHE_MISS, Store


_FILE_INDEX_FORMAT = 2
_HASH_BLOCK_SIZE = 1024 * 1024
_TRUSTED_FILE_INDEX_ENV = "MALODY_METRICS_TRUST_CACHED_FILE_INDEX"
_TRUST_FILE_CONTENT_ENV = "MALODY_METRICS_TRUST_FILE_CONTENT"
_FINGERPRINT_PATH_LOCKS: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
_FINGERPRINT_PATH_LOCKS_LOCK = threading.Lock()
_TRUSTED_FINGERPRINT_CACHE_LOCK = threading.Lock()
_TRUSTED_FINGERPRINT_CACHE_LIMIT = 8192
_TRUSTED_FINGERPRINT_CACHE: OrderedDict[
    tuple[Any, str, tuple[int, int, int, int]],
    tuple[str, tuple[int, int, int, int], str],
] = OrderedDict()


class FileChangedDuringReadError(ValueError):
    pass


@lru_cache(maxsize=1)
def _windows_ntfs_api() -> tuple[Any, ...]:
    import ctypes
    import msvcrt

    class FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("CreationTime", ctypes.c_longlong),
            ("LastAccessTime", ctypes.c_longlong),
            ("LastWriteTime", ctypes.c_longlong),
            ("ChangeTime", ctypes.c_longlong),
            ("FileAttributes", ctypes.c_uint32),
        ]

    class FileIdInfo(ctypes.Structure):
        _fields_ = [
            ("VolumeSerialNumber", ctypes.c_ulonglong),
            ("FileId", ctypes.c_ubyte * 16),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_volume_path_name = kernel32.GetVolumePathNameW
    get_volume_path_name.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
    ]
    get_volume_path_name.restype = ctypes.c_int

    get_drive_type = kernel32.GetDriveTypeW
    get_drive_type.argtypes = [ctypes.c_wchar_p]
    get_drive_type.restype = ctypes.c_uint32

    get_volume_information = kernel32.GetVolumeInformationW
    get_volume_information.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_wchar_p,
        ctypes.c_uint32,
    ]
    get_volume_information.restype = ctypes.c_int

    get_file_information = kernel32.GetFileInformationByHandleEx
    get_file_information.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    get_file_information.restype = ctypes.c_int
    return (
        ctypes,
        msvcrt,
        FileBasicInfo,
        FileIdInfo,
        get_volume_path_name,
        get_drive_type,
        get_volume_information,
        get_file_information,
    )


@lru_cache(maxsize=32)
def _windows_volume_is_ntfs(volume_root: str, volume_serial: int) -> bool:
    (
        ctypes,
        _,
        _,
        _,
        _,
        get_drive_type,
        get_volume_information,
        _,
    ) = _windows_ntfs_api()
    if get_drive_type(volume_root) != 3:
        return False

    filesystem_name = ctypes.create_unicode_buffer(32)
    reported_serial = ctypes.c_uint32()
    if not get_volume_information(
        volume_root,
        None,
        0,
        ctypes.byref(reported_serial),
        None,
        None,
        filesystem_name,
        len(filesystem_name),
    ):
        return False
    return (
        filesystem_name.value.casefold() == "ntfs"
        and reported_serial.value == (volume_serial & 0xFFFFFFFF)
    )


def _combine_identity(*parts: int) -> int:
    identity = 0
    for part in parts:
        if part < 0:
            raise ValueError("File identity components must be non-negative.")
        bit_length = part.bit_length()
        identity = (identity << (bit_length + 1)) | (1 << bit_length) | part
    return identity


def _windows_ntfs_revision(
    path: Path,
    source: BinaryIO,
    metadata: os.stat_result,
) -> tuple[tuple[int, int, int, int], str] | None:
    if os.name != "nt":
        return None

    try:
        (
            ctypes,
            msvcrt,
            FileBasicInfo,
            FileIdInfo,
            get_volume_path_name,
            _,
            _,
            get_file_information,
        ) = _windows_ntfs_api()

        volume_root = ctypes.create_unicode_buffer(32768)
        if not get_volume_path_name(str(path), volume_root, len(volume_root)):
            return None

        handle = ctypes.c_void_p(msvcrt.get_osfhandle(source.fileno()))
        file_id_info = FileIdInfo()
        if not get_file_information(
            handle,
            18,
            ctypes.byref(file_id_info),
            ctypes.sizeof(file_id_info),
        ):
            return None
        if not _windows_volume_is_ntfs(
            volume_root.value,
            file_id_info.VolumeSerialNumber,
        ):
            return None

        basic_info = FileBasicInfo()
        if not get_file_information(
            handle,
            0,
            ctypes.byref(basic_info),
            ctypes.sizeof(basic_info),
        ):
            return None
        file_id = int.from_bytes(bytes(file_id_info.FileId), "little")
        if file_id == 0:
            return None

        return (
            (
                metadata.st_size,
                basic_info.LastWriteTime * 100,
                basic_info.ChangeTime * 100,
                _combine_identity(file_id_info.VolumeSerialNumber, file_id),
            ),
            "windows-ntfs-change-time",
        )
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return None


def _revision_for_open_file(
    path: Path,
    source: BinaryIO,
) -> tuple[tuple[int, int, int, int], str, bool]:
    metadata = os.fstat(source.fileno())
    if os.name == "nt":
        ntfs_revision = _windows_ntfs_revision(path, source, metadata)
        if ntfs_revision is not None:
            revision, metadata_kind = ntfs_revision
            return revision, metadata_kind, True

        identity = _combine_identity(
            getattr(metadata, "st_dev", 0),
            getattr(metadata, "st_ino", 0),
        )
        return (
            (
                metadata.st_size,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
                identity,
            ),
            "windows-stat-fallback",
            False,
        )

    identity = _combine_identity(
        getattr(metadata, "st_dev", 0),
        getattr(metadata, "st_ino", 0),
    )
    return (
        (
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
            identity,
        ),
        "posix-ctime",
        True,
    )


def _file_revision_details(
    path: Path,
) -> tuple[tuple[int, int, int, int], str, bool]:
    resolved = path.resolve(strict=True)
    with resolved.open("rb") as source:
        return _revision_for_open_file(resolved, source)


def file_revision(path: Path) -> tuple[int, int, int, int]:
    revision, _, _ = _file_revision_details(path)
    return revision


def verify_file_revision(
    path: Path,
    expected: tuple[int, int, int, int],
    *,
    force: bool = False,
) -> None:
    if _trust_cached_file_index() and not force:
        return
    if file_revision(path) != expected:
        raise FileChangedDuringReadError(f"文件分析期间发生变化，请重新扫描：{path.name}")


def _hash_file(source: BinaryIO) -> str:
    digest = hashlib.sha256()
    source.seek(0)
    while block := source.read(_HASH_BLOCK_SIZE):
        digest.update(block)
    return digest.hexdigest()


def _valid_cached_fingerprint(
    cached: Any,
    path_key: str,
    revision: tuple[int, int, int, int],
    metadata_kind: str,
) -> str | None:
    if not isinstance(cached, dict):
        return None
    if cached.get("format_version") != _FILE_INDEX_FORMAT:
        return None
    if cached.get("path_key") != path_key or cached.get("metadata_kind") != metadata_kind:
        return None
    if cached.get("fingerprint_mode") == "revision":
        return None
    if cached.get("revision") != list(revision):
        return None
    fingerprint = cached.get("sha256")
    if (
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(character not in "0123456789abcdef" for character in fingerprint)
    ):
        return None
    return fingerprint


def _trust_cached_file_index() -> bool:
    return os.environ.get(_TRUSTED_FILE_INDEX_ENV, "1").strip().casefold() not in {
        "0", "false", "no", "off",
    }


def _trust_file_content() -> bool:
    return os.environ.get(_TRUST_FILE_CONTENT_ENV, "0").strip().casefold() not in {
        "0", "false", "no", "off",
    }


def _revision_fingerprint(
    path_key: str,
    revision: tuple[int, int, int, int],
    metadata_kind: str,
) -> str:
    value = "\0".join((
        "revision-fingerprint-v1",
        path_key,
        metadata_kind,
        *(str(part) for part in revision),
    ))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _trusted_cached_fingerprint(
    cached: Any,
    path_key: str,
) -> tuple[str, tuple[int, int, int, int], str] | None:
    if not isinstance(cached, dict):
        return None
    if cached.get("format_version") != _FILE_INDEX_FORMAT or cached.get("path_key") != path_key:
        return None
    raw_revision = cached.get("revision")
    if (
        not isinstance(raw_revision, list)
        or len(raw_revision) != 4
        or any(isinstance(part, bool) or not isinstance(part, int) or part < 0 for part in raw_revision)
    ):
        return None
    fingerprint = cached.get("sha256")
    if (
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(character not in "0123456789abcdef" for character in fingerprint)
    ):
        return None
    metadata_kind = cached.get("metadata_kind")
    if not isinstance(metadata_kind, str) or not metadata_kind:
        return None
    return fingerprint, tuple(raw_revision), metadata_kind


def _legacy_file_index_cache_key(path_key: str) -> str:
    return hashlib.sha256(path_key.encode("utf-8")).hexdigest()


def _trusted_fingerprint_cache_get(
    store: Store,
    path_key: str,
    trusted_revision: tuple[int, int, int, int],
) -> tuple[str, tuple[int, int, int, int], str] | None:
    cache_key = (ref(store), path_key, trusted_revision)
    with _TRUSTED_FINGERPRINT_CACHE_LOCK:
        fingerprint = _TRUSTED_FINGERPRINT_CACHE.get(cache_key)
        if fingerprint is not None:
            _TRUSTED_FINGERPRINT_CACHE.move_to_end(cache_key)
        return fingerprint


def _trusted_fingerprint_cache_put(
    store: Store,
    path_key: str,
    trusted_revision: tuple[int, int, int, int],
    fingerprint: str,
    revision: tuple[int, int, int, int],
    metadata_kind: str,
) -> None:
    cache_key = (ref(store), path_key, trusted_revision)
    with _TRUSTED_FINGERPRINT_CACHE_LOCK:
        _TRUSTED_FINGERPRINT_CACHE[cache_key] = (fingerprint, revision, metadata_kind)
        _TRUSTED_FINGERPRINT_CACHE.move_to_end(cache_key)
        while len(_TRUSTED_FINGERPRINT_CACHE) > _TRUSTED_FINGERPRINT_CACHE_LIMIT:
            _TRUSTED_FINGERPRINT_CACHE.popitem(last=False)


def _get_file_index_cache(store: Store, path_key: str) -> tuple[Any, str]:
    cached = store.get_cache("file_index", path_key)
    if cached is not CACHE_MISS:
        return cached, path_key
    legacy_key = _legacy_file_index_cache_key(path_key)
    if legacy_key == path_key:
        return CACHE_MISS, path_key
    cached = store.get_cache("file_index", legacy_key)
    return cached, legacy_key if cached is not CACHE_MISS else path_key


def _fast_file_revision(
    path: Path,
    metadata_kind: str | None = None,
) -> tuple[int, int, int, int] | None:
    if os.name == "nt" and metadata_kind == "windows-ntfs-change-time":
        try:
            (
                ctypes,
                msvcrt,
                FileBasicInfo,
                FileIdInfo,
                _,
                _,
                _,
                get_file_information,
            ) = _windows_ntfs_api()
            with path.open("rb") as source:
                handle = ctypes.c_void_p(msvcrt.get_osfhandle(source.fileno()))
                file_id_info = FileIdInfo()
                basic_info = FileBasicInfo()
                if not get_file_information(
                    handle,
                    18,
                    ctypes.byref(file_id_info),
                    ctypes.sizeof(file_id_info),
                ):
                    return None
                if not get_file_information(
                    handle,
                    0,
                    ctypes.byref(basic_info),
                    ctypes.sizeof(basic_info),
                ):
                    return None
                file_id = int.from_bytes(bytes(file_id_info.FileId), "little")
                if file_id == 0:
                    return None
                metadata = os.fstat(source.fileno())
                return (
                    int(metadata.st_size),
                    int(basic_info.LastWriteTime) * 100,
                    int(basic_info.ChangeTime) * 100,
                    _combine_identity(int(file_id_info.VolumeSerialNumber), file_id),
                )
        except (AttributeError, ImportError, OSError, TypeError, ValueError):
            return None
    metadata = path.stat()
    return (
        int(metadata.st_size),
        int(metadata.st_mtime_ns),
        int(metadata.st_ctime_ns),
        _combine_identity(
            int(getattr(metadata, "st_dev", 0)),
            int(getattr(metadata, "st_ino", 0)),
        ),
    )


def _trusted_path_revision(path: Path) -> tuple[int, int, int, int] | None:
    try:
        metadata = path.stat()
    except OSError:
        return None
    return (
        int(metadata.st_size),
        int(metadata.st_mtime_ns),
        int(metadata.st_ctime_ns),
        _combine_identity(
            int(getattr(metadata, "st_dev", 0)),
            int(getattr(metadata, "st_ino", 0)),
        ),
    )


def _path_fingerprint_lock(path_key: str) -> threading.Lock:
    with _FINGERPRINT_PATH_LOCKS_LOCK:
        lock = _FINGERPRINT_PATH_LOCKS.get(path_key)
        if lock is None:
            lock = threading.Lock()
            _FINGERPRINT_PATH_LOCKS[path_key] = lock
        return lock


def content_fingerprint_with_revision(
    store: Store,
    path: Path,
    *,
    force_refresh: bool = False,
    path_is_resolved: bool = False,
) -> tuple[str, tuple[int, int, int, int], bool]:
    resolved = path if path_is_resolved else path.resolve(strict=True)
    path_key = os.path.normcase(str(resolved))
    store_key = str(store.database_path)
    path_lock = _path_fingerprint_lock(f"{store_key}\0{path_key}")
    with path_lock:
        trust_cached_index = _trust_cached_file_index()
        if trust_cached_index and not force_refresh:
            current_revision = _trusted_path_revision(resolved)
            if current_revision is not None:
                memory_cached = _trusted_fingerprint_cache_get(
                    store,
                    path_key,
                    current_revision,
                )
                if memory_cached is not None:
                    fingerprint, revision, _ = memory_cached
                    return fingerprint, revision, True
            cached, stored_cache_key = _get_file_index_cache(store, path_key)
            cached_fingerprint = _trusted_cached_fingerprint(
                cached,
                path_key,
            )
            if cached_fingerprint is not None:
                fingerprint, revision, _ = cached_fingerprint
                current_revision = _trusted_path_revision(resolved)
                stored_trusted_revision = cached.get("trusted_revision")
                trusted_revision_is_valid = (
                    isinstance(stored_trusted_revision, list)
                    and len(stored_trusted_revision) == 4
                    and all(
                        isinstance(part, int) and not isinstance(part, bool) and part >= 0
                        for part in stored_trusted_revision
                    )
                )
                if (
                    current_revision is not None
                    and trusted_revision_is_valid
                    and stored_trusted_revision == list(current_revision)
                ):
                    if current_revision is not None:
                        _trusted_fingerprint_cache_put(
                            store,
                            path_key,
                            current_revision,
                            fingerprint,
                            revision,
                            str(cached.get("metadata_kind") or ""),
                        )
                    cached["trusted_revision"] = list(current_revision)
                    if stored_cache_key != path_key:
                        store.put_cache("file_index", path_key, cached)
                    return fingerprint, revision, True

        with resolved.open("rb") as source:
            revision, metadata_kind, cacheable = _revision_for_open_file(resolved, source)
            cache_key = path_key if cacheable else None
            if cacheable and not force_refresh:
                if not trust_cached_index:
                    cached, stored_cache_key = _get_file_index_cache(store, path_key)
                fingerprint = _valid_cached_fingerprint(
                    cached,
                    path_key,
                    revision,
                    metadata_kind,
                )
                if fingerprint is not None:
                    if stored_cache_key != cache_key:
                        store.put_cache("file_index", cache_key, cached)
                    return fingerprint, revision, False

            trusted_revision = _trusted_path_revision(resolved) if cacheable else None
            if cacheable and trust_cached_index and _trust_file_content():
                fingerprint = _revision_fingerprint(path_key, revision, metadata_kind)
                after_fast_revision = _fast_file_revision(resolved, metadata_kind)
                after_trusted_revision = _trusted_path_revision(resolved)
                if (
                    after_fast_revision != revision
                    or after_trusted_revision != trusted_revision
                ):
                    raise FileChangedDuringReadError(
                        f"文件分析期间发生变化，请重新扫描：{resolved.name}"
                    )
                store.put_cache("file_index", cache_key, {
                    "format_version": _FILE_INDEX_FORMAT,
                    "path": str(resolved),
                    "path_key": path_key,
                    "size": revision[0],
                    "mtime_ns": revision[1],
                    "change_time_ns": revision[2],
                    "file_identity": revision[3],
                    "metadata_kind": metadata_kind,
                    "revision": list(revision),
                    "sha256": fingerprint,
                    "fingerprint_mode": "revision",
                    "trusted_revision": list(trusted_revision) if trusted_revision is not None else None,
                })
                if trusted_revision is not None:
                    _trusted_fingerprint_cache_put(
                        store,
                        path_key,
                        trusted_revision,
                        fingerprint,
                        revision,
                        metadata_kind,
                    )
                return fingerprint, revision, False
            fingerprint = _hash_file(source)
            if cacheable:
                after_fast_revision = _fast_file_revision(resolved, metadata_kind)
                after_trusted_revision = _trusted_path_revision(resolved)
                if (
                    after_fast_revision != revision
                    or after_trusted_revision != trusted_revision
                ):
                    raise FileChangedDuringReadError(
                        f"文件分析期间发生变化，请重新扫描：{resolved.name}"
                    )
            else:
                after_revision, after_kind, _ = _revision_for_open_file(resolved, source)
                if after_revision != revision or after_kind != metadata_kind:
                    raise FileChangedDuringReadError(
                        f"文件分析期间发生变化，请重新扫描：{resolved.name}"
                    )
                verify_file_revision(resolved, revision)
        if cacheable:
            store.put_cache("file_index", cache_key, {
                "format_version": _FILE_INDEX_FORMAT,
                "path": str(resolved),
                "path_key": path_key,
                "size": revision[0],
                "mtime_ns": revision[1],
                "change_time_ns": revision[2],
                "file_identity": revision[3],
                "metadata_kind": metadata_kind,
                "revision": list(revision),
                "sha256": fingerprint,
                "trusted_revision": list(trusted_revision) if trusted_revision is not None else None,
            })
        return fingerprint, revision, False


def refresh_trusted_fingerprint_after_parse_miss(
    store: Store,
    path: Path,
    fingerprint: str,
    revision: tuple[int, int, int, int],
    trusted_cache_hit: bool,
) -> tuple[str, tuple[int, int, int, int]]:
    if not trusted_cache_hit:
        return fingerprint, revision
    current_revision, metadata_kind, cacheable = _file_revision_details(path)
    if cacheable and current_revision == revision:
        return fingerprint, current_revision
    if cacheable:
        path_key = os.path.normcase(str(path.resolve(strict=True)))
        cached, _ = _get_file_index_cache(store, path_key)
        cached_fingerprint = _valid_cached_fingerprint(
            cached,
            path_key,
            current_revision,
            metadata_kind,
        )
        if cached_fingerprint is not None:
            return cached_fingerprint, current_revision
    refreshed_fingerprint, refreshed_revision, _ = content_fingerprint_with_revision(
        store,
        path,
        force_refresh=True,
    )
    return refreshed_fingerprint, refreshed_revision


def content_fingerprint(store: Store, path: Path) -> str:
    fingerprint, _, _ = content_fingerprint_with_revision(store, path)
    return fingerprint
