"""Create and run immutable, opt-in MalodyVMetrics algorithm releases."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import uuid
from typing import Any, Iterable


TOOL_VERSION = "1.0.0"


def _default_data_root() -> Path:
    data_parent = (
        Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        if os.name == "nt"
        else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    )
    return Path(
        os.environ.get("MALODY_METRICS_DATA", data_parent / "MalodyVMetrics")
    ).expanduser()


DEFAULT_DATA_ROOT = _default_data_root()
DEFAULT_ARCHIVE_ROOT = DEFAULT_DATA_ROOT / "algorithm-versions"
DEFAULT_REWORK_ROOT = Path(
    os.environ.get(
        "MALODY_REWORK_ROOT",
        Path(__file__).resolve().parents[1]
        / "vendor"
        / "nonebot_plugin_rework",
    )
).expanduser()
DEFAULT_BAKA_ROOT = Path(
    os.environ.get(
        "MALODY_BAKA_TOOLKIT_ROOT",
        Path(__file__).resolve().parents[1]
        / "vendor"
        / "nonebot_plugin_osumania_toolkit",
    )
).expanduser()
RELEASE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PROTOCOL_PATTERN = re.compile(
    r"ALGORITHM_PROTOCOL_VERSION\s*=\s*[\"']([^\"']+)[\"']"
)
LOCAL_IMPORT_PATTERN = re.compile(
    r"(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s*)[\"']([^\"']+)[\"']"
)
REWORK_ENTRYPOINTS = (
    Path("tosu_plugin/js/fixedDensity/index.js"),
    Path("tosu_plugin/js/parser/patternOsuParser.js"),
    Path("tosu_plugin/js/patterns/findPatterns.js"),
)
BAKA_SOURCE_DIRECTORIES = ("algorithm", "parser", "data", "rulesets")
BAKA_SOURCE_FILES = ("__init__.py", "config.py")


class ReleaseToolError(RuntimeError):
    """A user-actionable release archive error."""


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _absolute_path(value: str | os.PathLike[str]) -> Path:
    return Path(value).expanduser().resolve(strict=False)


def _require_directory(label: str, path: Path) -> Path:
    if not path.is_dir():
        raise ReleaseToolError(f"{label} directory was not found: {path}")
    return path


def _validate_release_name(value: str) -> str:
    if not RELEASE_NAME_PATTERN.fullmatch(value):
        raise ReleaseToolError(
            "Release must be 1-64 characters of letters, numbers, '.', '_' or '-'."
        )
    return value


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _release_directory(archive_root: Path, release: str) -> Path:
    return archive_root / _validate_release_name(release)


def _protocol_from_backend(backend_root: Path) -> str:
    modules_path = backend_root / "app" / "modules.py"
    try:
        source = modules_path.read_text(encoding="utf-8")
    except OSError as error:
        raise ReleaseToolError(f"Could not read algorithm protocol source: {modules_path}") from error
    match = PROTOCOL_PATTERN.search(source)
    if match is None:
        raise ReleaseToolError(f"Algorithm protocol was not found in {modules_path}")
    return match.group(1)


def _node_executable(value: str | None = None) -> str:
    configured = value or os.environ.get("MALODY_METRICS_NODE")
    executable = configured or shutil.which("node")
    if not executable:
        raise ReleaseToolError("Node.js was not found; it is required by the archived difficulty worker.")
    candidate = Path(executable)
    if candidate.parent != Path(".") and not candidate.is_file():
        raise ReleaseToolError(f"Node.js executable was not found: {executable}")
    return executable


def _runtime_snapshot(node_executable: str) -> dict[str, str]:
    try:
        node_result = subprocess.run(
            [node_executable, "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ReleaseToolError(f"Could not read the Node.js runtime version: {node_executable}") from error
    return {
        "python_version": platform.python_version(),
        "python_executable": str(Path(sys.executable).resolve()),
        "node_version": node_result.stdout.strip(),
        "node_executable": str(Path(node_executable).resolve())
        if Path(node_executable).parent != Path(".")
        else node_executable,
        "platform": platform.platform(),
    }


def _copy_tree(
    source_root: Path,
    destination_root: Path,
    *,
    excluded_directories: Iterable[str] = (),
) -> tuple[int, int]:
    source_root = _require_directory("Source", source_root)
    excluded = set(excluded_directories)
    file_count = 0
    byte_count = 0
    for current_string, directories, filenames in os.walk(
        source_root,
        topdown=True,
        followlinks=False,
    ):
        current = Path(current_string)
        kept_directories: list[str] = []
        for directory_name in sorted(directories):
            directory = current / directory_name
            if directory.is_symlink():
                raise ReleaseToolError(f"Source archive cannot contain a directory symlink: {directory}")
            if directory_name not in excluded:
                kept_directories.append(directory_name)
        directories[:] = kept_directories
        relative = current.relative_to(source_root)
        destination = destination_root / relative
        destination.mkdir(parents=True, exist_ok=True)
        for filename in sorted(filenames):
            source = current / filename
            if source.is_symlink():
                raise ReleaseToolError(f"Source archive cannot contain a file symlink: {source}")
            if source.suffix.lower() in {".pyc", ".pyo"}:
                continue
            target = destination / filename
            shutil.copy2(source, target)
            file_count += 1
            byte_count += source.stat().st_size
    return file_count, byte_count


def _resolve_js_dependency(source_root: Path, importer: Path, reference: str) -> Path:
    if not reference.startswith("."):
        return Path()
    candidate = (importer.parent / reference).resolve(strict=False)
    if candidate.suffix:
        candidates = (candidate,)
    else:
        candidates = (
            candidate,
            candidate.with_suffix(".js"),
            candidate.with_suffix(".json"),
            candidate / "index.js",
        )
    selected = next((path for path in candidates if path.is_file()), None)
    if selected is None:
        raise ReleaseToolError(
            f"JavaScript dependency was not found: {reference} imported by {importer}"
        )
    if not _is_within(selected, source_root):
        raise ReleaseToolError(f"JavaScript dependency escapes the source root: {selected}")
    if selected.is_symlink():
        raise ReleaseToolError(f"JavaScript dependency cannot be a symlink: {selected}")
    return selected


def _collect_rework_dependencies(source_root: Path) -> list[Path]:
    source_root = _require_directory("Rework source", source_root)
    pending = [source_root / entry for entry in REWORK_ENTRYPOINTS]
    selected: set[Path] = set()
    while pending:
        current = pending.pop().resolve(strict=False)
        if not current.is_file():
            raise ReleaseToolError(f"Required JavaScript entrypoint was not found: {current}")
        if not _is_within(current, source_root):
            raise ReleaseToolError(f"JavaScript entrypoint escapes the source root: {current}")
        if current in selected:
            continue
        selected.add(current)
        try:
            source = current.read_text(encoding="utf-8")
        except OSError as error:
            raise ReleaseToolError(f"Could not read JavaScript dependency: {current}") from error
        for match in LOCAL_IMPORT_PATTERN.finditer(source):
            dependency = _resolve_js_dependency(source_root, current, match.group(1))
            if dependency:
                pending.append(dependency)
    return sorted(selected, key=lambda path: path.relative_to(source_root).as_posix())


def _copy_selected_files(
    source_root: Path,
    destination_root: Path,
    files: Iterable[Path],
) -> tuple[int, int, list[str]]:
    file_count = 0
    byte_count = 0
    relative_files: list[str] = []
    for source in files:
        source = source.resolve(strict=True)
        if not _is_within(source, source_root) or source.is_symlink():
            raise ReleaseToolError(f"Selected source is outside the source root: {source}")
        relative = source.relative_to(source_root)
        target = destination_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        file_count += 1
        byte_count += source.stat().st_size
        relative_files.append(relative.as_posix())
    return file_count, byte_count, relative_files


def _copy_baka_sources(source_root: Path, destination_root: Path) -> tuple[int, int, list[str]]:
    source_root = _require_directory("Baka toolkit", source_root)
    total_files = 0
    total_bytes = 0
    copied_roots: list[str] = []
    for directory_name in BAKA_SOURCE_DIRECTORIES:
        source = source_root / directory_name
        if not source.is_dir():
            raise ReleaseToolError(f"Required Baka toolkit directory was not found: {source}")
        count, size = _copy_tree(
            source,
            destination_root / directory_name,
            excluded_directories=("__pycache__", ".git"),
        )
        total_files += count
        total_bytes += size
        copied_roots.append(directory_name)
    for filename in BAKA_SOURCE_FILES:
        source = source_root / filename
        if not source.is_file():
            continue
        target = destination_root / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        total_files += 1
        total_bytes += source.stat().st_size
        copied_roots.append(filename)
    return total_files, total_bytes, copied_roots


def _read_manifest(release_directory: Path) -> dict[str, Any]:
    manifest_path = release_directory / "manifest.json"
    if not manifest_path.is_file():
        raise ReleaseToolError(f"Release is incomplete or has no manifest: {release_directory.name}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReleaseToolError(f"Could not read release manifest: {manifest_path}") from error
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ReleaseToolError(f"Unsupported release manifest: {manifest_path}")
    return manifest


def _archive_relative_path(release_directory: Path, relative_value: Any, label: str) -> Path:
    if not isinstance(relative_value, str) or not relative_value:
        raise ReleaseToolError(f"Release manifest has no valid {label} path.")
    relative = Path(relative_value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ReleaseToolError(f"Release manifest contains an unsafe {label} path.")
    resolved = (release_directory / relative).resolve(strict=False)
    if not _is_within(resolved, release_directory):
        raise ReleaseToolError(f"Release manifest contains an unsafe {label} path.")
    return resolved


def _load_release(archive_root: Path, release: str) -> tuple[Path, dict[str, Any]]:
    release_directory = _release_directory(archive_root, release)
    if not release_directory.is_dir():
        raise ReleaseToolError(f"Release was not found: {release}")
    manifest = _read_manifest(release_directory)
    if manifest.get("release") != release:
        raise ReleaseToolError(f"Release manifest name does not match directory: {release}")
    archive = manifest.get("archive")
    if not isinstance(archive, dict):
        raise ReleaseToolError(f"Release manifest has no archive layout: {release}")
    for key in ("backend_root", "node_worker_root", "rework_root", "baka_toolkit_root"):
        _archive_relative_path(release_directory, archive.get(key), key)
    return release_directory, manifest


def _release_parent(archive_root: Path, parent: str | None) -> str | None:
    if parent is None:
        return None
    _load_release(archive_root, parent)
    return parent


def _source_paths(args: argparse.Namespace) -> dict[str, Path]:
    project_root = _absolute_path(args.project_root or _project_root())
    rework_default = os.environ.get("MALODY_REWORK_ROOT") or str(DEFAULT_REWORK_ROOT)
    baka_default = os.environ.get("MALODY_BAKA_TOOLKIT_ROOT") or str(DEFAULT_BAKA_ROOT)
    data_default = os.environ.get("MALODY_METRICS_DATA") or str(DEFAULT_DATA_ROOT)
    return {
        "project_root": _require_directory("Project", project_root),
        "rework_root": _absolute_path(args.rework_root or rework_default),
        "baka_root": _absolute_path(args.baka_root or baka_default),
        "data_root": _absolute_path(args.data_dir or data_default),
    }


def _freeze(args: argparse.Namespace) -> int:
    release = _validate_release_name(args.release_option or args.release or "")
    archive_root = _absolute_path(args.archive_root)
    final_directory = _release_directory(archive_root, release)
    if final_directory.exists():
        raise ReleaseToolError(f"Refusing to overwrite existing release: {final_directory}")
    paths = _source_paths(args)
    backend_source = _require_directory("Backend", paths["project_root"] / "backend")
    node_worker_source = _require_directory("Node worker", paths["project_root"] / "node_worker")
    protocol = _protocol_from_backend(backend_source)
    parent = _release_parent(archive_root, args.parent)
    node_executable = _node_executable(args.node)
    runtime = _runtime_snapshot(node_executable)
    rework_dependencies = _collect_rework_dependencies(paths["rework_root"])

    archive_root.mkdir(parents=True, exist_ok=True)
    staging_directory = archive_root / f".{release}.staging-{uuid.uuid4().hex}"
    staging_directory.mkdir()
    final_reserved = False
    try:
        backend_count, backend_bytes = _copy_tree(
            backend_source,
            staging_directory / "backend",
            excluded_directories=("__pycache__", "tests", ".git"),
        )
        worker_count, worker_bytes = _copy_tree(
            node_worker_source,
            staging_directory / "node_worker",
            excluded_directories=("__pycache__", ".git"),
        )
        rework_count, rework_bytes, rework_files = _copy_selected_files(
            paths["rework_root"],
            staging_directory / "external" / "rework",
            rework_dependencies,
        )
        baka_count, baka_bytes, baka_roots = _copy_baka_sources(
            paths["baka_root"],
            staging_directory / "external" / "baka_toolkit",
        )
        manifest = {
            "schema_version": 1,
            "tool_version": TOOL_VERSION,
            "release": release,
            "protocol": protocol,
            "release_parent": parent,
            "created_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "runtime": runtime,
            "original_locations": {
                "project_root": str(paths["project_root"]),
                "backend_root": str(backend_source),
                "node_worker_root": str(node_worker_source),
                "rework_root": str(paths["rework_root"]),
                "baka_toolkit_root": str(paths["baka_root"]),
                "data_dir": str(paths["data_root"]),
            },
            "archive": {
                "backend_root": "backend",
                "node_worker_root": "node_worker",
                "rework_root": "external/rework",
                "baka_toolkit_root": "external/baka_toolkit",
                "manifest": "manifest.json",
            },
            "components": {
                "backend": {"file_count": backend_count, "bytes": backend_bytes},
                "node_worker": {"file_count": worker_count, "bytes": worker_bytes},
                "rework_javascript": {
                    "file_count": rework_count,
                    "bytes": rework_bytes,
                    "files": rework_files,
                    "entrypoints": [path.as_posix() for path in REWORK_ENTRYPOINTS],
                },
                "baka_toolkit": {
                    "file_count": baka_count,
                    "bytes": baka_bytes,
                    "roots": baka_roots,
                },
            },
            "data_policy": {
                "database_copied": False,
                "input_files_hashed": False,
                "input_directories_scanned": False,
            },
        }
        (staging_directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        try:
            final_directory.mkdir()
        except FileExistsError as error:
            raise ReleaseToolError(f"Refusing to overwrite existing release: {final_directory}") from error
        final_reserved = True
        children = sorted(
            staging_directory.iterdir(),
            key=lambda path: (path.name == "manifest.json", path.name),
        )
        for child in children:
            os.rename(child, final_directory / child.name)
        _make_read_only(final_directory)
    finally:
        if staging_directory.exists():
            _remove_staging_directory(staging_directory, archive_root)

    if not final_reserved:
        raise ReleaseToolError("Release archive was not reserved.")
    print(f"Created immutable algorithm release: {final_directory}")
    print(f"Protocol: {protocol}")
    print(f"Parent: {parent or '(none)'}")
    print(f"Data directory (not copied): {paths['data_root']}")
    return 0


def _remove_staging_directory(staging_directory: Path, archive_root: Path) -> None:
    resolved_stage = staging_directory.resolve(strict=False)
    resolved_root = archive_root.resolve(strict=False)
    if _is_within(resolved_stage, resolved_root) and resolved_stage != resolved_root:
        shutil.rmtree(resolved_stage, ignore_errors=True)


def _make_read_only(root: Path) -> None:
    files = sorted((path for path in root.rglob("*") if path.is_file()), key=str)
    for path in files:
        path.chmod(stat.S_IREAD)
    directories = sorted(
        (path for path in root.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for path in directories + [root]:
        path.chmod(stat.S_IREAD | stat.S_IEXEC)


def _list_releases(args: argparse.Namespace) -> int:
    archive_root = _absolute_path(args.archive_root)
    if not archive_root.is_dir():
        releases: list[dict[str, Any]] = []
    else:
        releases = []
        for candidate in sorted(archive_root.iterdir(), key=lambda path: path.name.casefold()):
            if not candidate.is_dir() or candidate.name.startswith("."):
                continue
            try:
                manifest = _read_manifest(candidate)
            except ReleaseToolError as error:
                releases.append({"release": candidate.name, "status": "incomplete", "error": str(error)})
                continue
            releases.append(
                {
                    "release": manifest.get("release", candidate.name),
                    "protocol": manifest.get("protocol"),
                    "release_parent": manifest.get("release_parent"),
                    "created_at_utc": manifest.get("created_at_utc"),
                    "status": "ready",
                }
            )
    if args.json:
        print(json.dumps(releases, ensure_ascii=False, indent=2))
        return 0
    if not releases:
        print(f"No algorithm releases in {archive_root}")
        return 0
    print("RELEASE\tSTATUS\tPROTOCOL\tPARENT\tCREATED")
    for item in releases:
        print(
            "\t".join(
                str(item.get(key) or "-")
                for key in ("release", "status", "protocol", "release_parent", "created_at_utc")
            )
        )
    return 0


def _run_release(args: argparse.Namespace) -> int:
    archive_root = _absolute_path(args.archive_root)
    release_directory, manifest = _load_release(archive_root, args.release)
    archive = manifest["archive"]
    backend_root = _archive_relative_path(release_directory, archive["backend_root"], "backend")
    node_worker_root = _archive_relative_path(
        release_directory,
        archive["node_worker_root"],
        "node worker",
    )
    rework_root = _archive_relative_path(release_directory, archive["rework_root"], "rework")
    baka_root = _archive_relative_path(
        release_directory,
        archive["baka_toolkit_root"],
        "Baka toolkit",
    )
    if not (backend_root / "app" / "main.py").is_file():
        raise ReleaseToolError(f"Archived backend is incomplete: {backend_root}")
    if not (node_worker_root / "worker.mjs").is_file():
        raise ReleaseToolError(f"Archived Node worker is incomplete: {node_worker_root}")
    for label, path in (
        ("Archived rework source", rework_root),
        ("Archived Baka toolkit", baka_root),
    ):
        if not path.is_dir():
            raise ReleaseToolError(f"{label} is incomplete: {path}")
    original_locations = manifest.get("original_locations")
    if not isinstance(original_locations, dict) or not isinstance(original_locations.get("data_dir"), str):
        raise ReleaseToolError("Release manifest has no original G data directory.")
    data_directory = original_locations["data_dir"]
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict):
        raise ReleaseToolError("Release manifest has no runtime information.")
    node_executable = str(runtime.get("node_executable") or "node")
    if not Path(node_executable).is_file() and shutil.which(node_executable) is None:
        node_executable = _node_executable()

    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(release_directory)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["MALODY_METRICS_DATA"] = data_directory
    environment["MALODY_REWORK_ROOT"] = str(rework_root)
    environment["MALODY_BAKA_TOOLKIT_ROOT"] = str(baka_root)
    environment["MALODY_METRICS_MODULES_ROOT"] = str(backend_root / "modules")
    environment["MALODY_METRICS_NODE"] = node_executable
    environment["MVM_FRONTEND_DIST"] = str(release_directory / "frontend-dist")
    command = [
        sys.executable,
        "-B",
        "-m",
        "uvicorn",
        "backend.app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(args.port),
    ]
    print(f"Running archived release {args.release} on http://127.0.0.1:{args.port}")
    print(f"Using original data directory without copying: {data_directory}")
    print("The live MalodyVMetrics service is not stopped by this command.")
    process = subprocess.Popen(
        command,
        cwd=release_directory,
        env=environment,
    )
    try:
        return process.wait()
    except KeyboardInterrupt:
        process.terminate()
        return process.wait()


def _port(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be an integer") from error
    if not 1 <= parsed <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Explicitly freeze, list, and run immutable MalodyVMetrics algorithm releases."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    freeze = subparsers.add_parser("freeze", help="copy the current algorithm into a new release")
    freeze.add_argument("release", nargs="?")
    freeze.add_argument("--release", dest="release_option")
    freeze.add_argument("--parent")
    freeze.add_argument("--archive-root", default=str(DEFAULT_ARCHIVE_ROOT))
    freeze.add_argument("--project-root")
    freeze.add_argument("--rework-root")
    freeze.add_argument("--baka-root")
    freeze.add_argument("--data-dir")
    freeze.add_argument("--node")
    freeze.set_defaults(handler=_freeze)

    listing = subparsers.add_parser("list", help="list archived releases")
    listing.add_argument("--archive-root", default=str(DEFAULT_ARCHIVE_ROOT))
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(handler=_list_releases)

    run = subparsers.add_parser("run", help="run an archived release as an opt-in rollback")
    run.add_argument("release")
    run.add_argument("--port", required=True, type=_port)
    run.add_argument("--archive-root", default=str(DEFAULT_ARCHIVE_ROOT))
    run.set_defaults(handler=_run_release)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except ReleaseToolError as error:
        parser.error(str(error))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
