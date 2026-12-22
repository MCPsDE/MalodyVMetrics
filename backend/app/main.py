from __future__ import annotations

import os
import hashlib
import logging
import string
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.app.modules import ModuleRegistry, ModuleSecurityError
from backend.app.scanner import ScanCancelledError, scan_directories
from backend.app.store import Store, utc_now
from backend.app.node_worker import NodeAlgorithmWorker
from backend.app.exclusion_routes import create_exclusion_router
from backend.app.exclusion_policy import exclusion_settings
from backend.app.provenance import (
    clear_provenance_cache, create_provenance_router, enrich_lifecycle, saved_analysis, saved_segments,
)
from backend.app.scan_provenance import create_scan_provenance_router


FRONTEND_DIST = Path(os.environ.get(
    "MVM_FRONTEND_DIST",
    str(Path(__file__).resolve().parents[2] / "frontend" / "dist"),
)).expanduser().resolve()
LOGGER = logging.getLogger(__name__)
SCAN_PROGRESS_WRITE_INTERVAL_SECONDS = 0.5


class AnalysisCancelledError(Exception):
    pass


class DirectoryRequest(BaseModel):
    replay_dir: str = ""
    chart_dir: str = ""
    replay_dirs: list[str] = Field(default_factory=list)
    chart_dirs: list[str] = Field(default_factory=list)
    module_selection: dict[str, str] = Field(default_factory=dict)
    module_parameters: dict[str, dict[str, Any]] = Field(default_factory=dict)
    legacy_confirmations: list[dict[str, Any]] = Field(default_factory=list)


class AnalysisRequest(BaseModel):
    scan_id: str
    player_key: str | None = None
    player_keys: list[str] | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    module_selection: dict[str, str] = Field(default_factory=dict)
    module_parameters: dict[str, dict[str, Any]] = Field(default_factory=dict)
    compare_fusion: bool = False


class ReplayBlacklistRequest(BaseModel):
    replay_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    name: str = Field(default="", max_length=500)
    reason: str = Field(min_length=1, max_length=500)


def _available_sources() -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    program_files = (
        os.environ.get("PROGRAMFILES(X86)")
        or os.environ.get("PROGRAMFILES")
        or str(Path.home())
    )
    default_malody_root = (
        Path(program_files)
        / "Steam"
        / "steamapps"
        / "common"
        / "MalodyV"
    )
    malody_root = Path(
        os.environ.get("MALODY_V_ROOT", default_malody_root)
    ).expanduser()
    malody_replays = malody_root / "replay"
    malody_charts = malody_root / "chart"
    if malody_replays.is_dir() and malody_charts.is_dir():
        sources.append({
            "id": "malodyv",
            "label": "MalodyV",
            "replay_dir": str(malody_replays.resolve()),
            "chart_dir": str(malody_charts.resolve()),
        })

    osu_root = _detect_osu_root()
    if osu_root is not None:
        replay_candidates = [
            osu_root / "Data" / "r",
            osu_root / "Replays",
            osu_root / "replay",
            osu_root / "Exports",
        ]
        replay_dir = next((candidate for candidate in replay_candidates if candidate.is_dir()), None)
        chart_dir = _osu_chart_directory(osu_root)
        if replay_dir is not None and chart_dir is not None:
            sources.append({
                "id": "osu",
                "label": "osu!mania",
                "replay_dir": str(replay_dir.resolve()),
                "chart_dir": str(chart_dir),
            })
    return sources


@asynccontextmanager
async def lifespan(application: FastAPI):
    application.state.store.mark_interrupted_jobs(os.getpid())
    yield
    application.state.executor.shutdown(wait=True, cancel_futures=True)
    application.state.node_worker.stop()
    application.state.store.close()


app = FastAPI(
    title="MalodyVMetrics",
    version="0.1.0",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "testserver"],
)
if FRONTEND_DIST.is_dir() and (FRONTEND_DIST / "assets").is_dir():
    app.mount(
        "/assets",
        StaticFiles(directory=FRONTEND_DIST / "assets"),
        name="frontend-assets",
    )
app.state.store = Store()
app.state.registry = ModuleRegistry()
app.state.node_worker = NodeAlgorithmWorker()
app.state.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="metrics")
app.state.job_lock = threading.RLock()
app.state.analysis_lock = threading.Lock()
app.state.module_trust_lock = threading.RLock()
app.state.scan_task_lock = threading.RLock()
app.state.scan_cancel_events = {}
app.state.scan_futures = {}
app.state.analysis_task_lock = threading.RLock()
app.state.analysis_cancel_events = {}
app.state.analysis_futures = {}
app.state.live_job_progress = {}


def _trusted_module_records() -> dict[str, Any]:
    records = app.state.store.get_setting("trusted_modules", {})
    return records if isinstance(records, dict) else {}


def _default_paths() -> dict[str, str]:
    sources = _available_sources()
    if sources:
        return {
            "replay_dir": sources[0]["replay_dir"],
            "chart_dir": sources[0]["chart_dir"],
        }
    return {"replay_dir": "", "chart_dir": ""}


def _detect_osu_root() -> Path | None:
    local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    candidates: list[Path] = []
    configured_root = os.environ.get("OSU_ROOT")
    if configured_root and configured_root.strip():
        candidates.append(Path(configured_root.strip()).expanduser())
    candidates.extend(_osu_registry_roots())
    candidates.extend((local_app_data / "osu!", local_app_data / "osu"))
    program_files = os.environ.get("ProgramFiles")
    program_files_x86 = os.environ.get("ProgramFiles(x86)")
    if program_files:
        candidates.extend((Path(program_files) / "osu!", Path(program_files) / "osu"))
    if program_files_x86:
        candidates.extend((Path(program_files_x86) / "osu!", Path(program_files_x86) / "osu"))

    for candidate in candidates:
        root = _validated_osu_root(candidate)
        if root is not None:
            return root

    common_install_paths = (
        Path("osu!"),
        Path("osu"),
        Path("Games") / "osu!",
        Path("Games") / "osu",
        Path("Program Files") / "osu!",
        Path("Program Files (x86)") / "osu!",
    )
    seen: set[str] = set()
    for drive_root in _local_drive_roots():
        for relative_path in common_install_paths:
            candidate = drive_root / relative_path
            candidate_key = os.path.normcase(str(candidate))
            if candidate_key in seen:
                continue
            seen.add(candidate_key)
            root = _validated_osu_root(candidate)
            if root is not None:
                return root
    return None


def _osu_registry_roots() -> list[Path]:
    try:
        import winreg
    except ImportError:
        return []
    roots: list[Path] = []
    for hive, subkey in (
        (winreg.HKEY_CURRENT_USER, r"Software\osu!"),
        (winreg.HKEY_CURRENT_USER, r"Software\osu"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\osu!"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\osu"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\osu!"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\osu"),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "InstallFolder")
            roots.append(Path(value).expanduser())
        except OSError:
            continue
    return roots


def _local_drive_roots() -> list[Path]:
    if os.name != "nt":
        return []
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        drive_mask = kernel32.GetLogicalDrives()
        drive_type = kernel32.GetDriveTypeW
        drive_type.argtypes = [ctypes.c_wchar_p]
        drive_type.restype = ctypes.c_uint
    except (AttributeError, OSError):
        return []
    return [
        Path(f"{letter}:\\")
        for index, letter in enumerate(string.ascii_uppercase)
        if drive_mask & (1 << index) and drive_type(f"{letter}:\\") == 3
    ]


def _validated_osu_root(candidate: Path) -> Path | None:
    try:
        root = candidate.expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not root.is_dir():
        return None
    if (root / "osu!.exe").is_file() or (root / "Songs").is_dir():
        return root
    return None


def _osu_chart_directory(osu_root: Path) -> Path | None:
    config_paths = sorted(osu_root.glob("osu!.*.cfg"), key=lambda path: path.name.casefold())
    general_config = osu_root / "osu!.cfg"
    if general_config.is_file():
        config_paths.append(general_config)

    username = os.environ.get("USERNAME", "").strip()
    if username:
        preferred_config = osu_root / f"osu!.{username}.cfg"
        config_paths.sort(key=lambda path: path != preferred_config)

    for config_path in config_paths:
        try:
            lines = config_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip().casefold() != "beatmapdirectory":
                continue
            configured_directory = value.strip().strip("\"'")
            if not configured_directory:
                continue
            chart_directory = Path(configured_directory).expanduser()
            if not chart_directory.is_absolute():
                chart_directory = osu_root / chart_directory
            try:
                if chart_directory.is_dir():
                    return chart_directory.resolve()
            except OSError:
                continue

    songs_directory = osu_root / "Songs"
    try:
        return songs_directory.resolve() if songs_directory.is_dir() else None
    except OSError:
        return None


def _check_local_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    parsed = urlparse(origin)
    allowed = {
        ("http", "localhost", "5173"),
        ("http", "127.0.0.1", "5173"),
        ("http", "localhost", "5174"),
        ("http", "127.0.0.1", "5174"),
        ("http", "localhost", "8000"),
        ("http", "127.0.0.1", "8000"),
        ("http", "localhost", "8001"),
        ("http", "127.0.0.1", "8001"),
        ("http", "localhost", "8010"),
        ("http", "127.0.0.1", "8010"),
        ("http", "localhost", "4173"),
        ("http", "127.0.0.1", "4173"),
    }
    if (parsed.scheme, parsed.hostname, str(parsed.port or "")) not in allowed:
        raise HTTPException(status_code=403, detail="请求来源不受信任。")


@app.middleware("http")
async def protect_local_mutations(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        _check_local_origin(request)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _save_job(store: Store, job_id: str, **changes: Any) -> dict[str, Any]:
    with app.state.job_lock:
        job = store.get_record("jobs", job_id) or {"id": job_id}
        job.update(changes)
        job["updated_at"] = utc_now()
        store.put_record("jobs", job_id, job)
        return job


def _normalize_directory_list(body: DirectoryRequest, key: str) -> list[str]:
    plural = body.replay_dirs if key == "replay" else body.chart_dirs
    singular = body.replay_dir if key == "replay" else body.chart_dir
    values = [value.strip() for value in plural if value and value.strip()]
    if not values and singular.strip():
        values.append(singular.strip())
    unique: dict[str, str] = {}
    for value in values:
        normalized = str(Path(value).expanduser().resolve()).casefold()
        unique[normalized] = value
    return list(unique.values())


def _mark_scan_cancelled(store: Store, scan_id: str) -> None:
    message = "扫描已取消。"
    scan = store.get_record("scans", scan_id) or {"scan_id": scan_id}
    job = store.get_record("jobs", scan_id) or {}
    workflow = _finish_task_workflow(job.get("workflow"), "cancelled")
    scan.update({"status": "cancelled", "message": message})
    if workflow is not None:
        scan["workflow"] = workflow
    store.put_record("scans", scan_id, scan)
    progress = job.get("progress", scan.get("progress", 0))
    _save_job(
        store,
        scan_id,
        status="cancelled",
        progress=progress,
        message=message,
        **({"workflow": workflow} if workflow is not None else {}),
    )


def _finish_task_workflow(workflow: Any, status: str) -> dict[str, Any] | None:
    if not isinstance(workflow, dict):
        return None
    result = {
        **workflow,
        "status": status,
        "stages": [
            {
                **stage,
                "status": (
                    status if stage.get("status") == "running"
                    else stage.get("status", "pending")
                ),
            }
            for stage in workflow.get("stages", [])
            if isinstance(stage, dict)
        ],
    }
    return result


_ANALYSIS_PHASE_ORDER = (
    "input_filter", "chart_parse", "replay_parse", "alignment", "classification",
    "labels", "segmentation", "accuracy", "difficulty", "selection", "fusion",
)


def _resume_checkpoint(job: dict[str, Any]) -> dict[str, Any] | None:
    workflow = job.get("workflow")
    resume_workflow = job.get("resume_workflow")
    if isinstance(workflow, dict):
        if not isinstance(workflow.get("stages"), list):
            workflow = {**workflow, "stages": []}
    else:
        workflow = (
            resume_workflow
            if isinstance(resume_workflow, dict) and isinstance(resume_workflow.get("stages"), list)
            else None
        )
    if workflow is None:
        history = job.get("resume_history")
        workflow = next((
            entry.get("workflow")
            for entry in reversed(history)
            if isinstance(entry, dict)
            and isinstance(entry.get("workflow"), dict)
            and isinstance(entry["workflow"].get("stages"), list)
        ), None) if isinstance(history, list) else None
    if not isinstance(workflow, dict):
        return None

    best_stages: dict[str, tuple[tuple[int, float, int, int], dict[str, Any]]] = {}
    for stage in workflow.get("stages", []):
        if not isinstance(stage, dict) or not isinstance(stage.get("stage"), str):
            continue
        stage_id = stage["stage"]
        if stage_id not in _ANALYSIS_PHASE_ORDER:
            continue
        processed = stage.get("processed") if isinstance(stage.get("processed"), int) else 0
        rejected = stage.get("rejected") if isinstance(stage.get("rejected"), int) else 0
        total = stage.get("total") if isinstance(stage.get("total"), int) and stage.get("total") > 0 else None
        done = processed + rejected
        complete_by_counts = total is not None and (processed >= total or done >= total)
        explicit_complete = stage.get("status") in {"completed", "reused"}
        ratio = min(1.0, done / total) if total is not None else float(done > 0)
        best_stages[stage_id] = (
            (int(explicit_complete or complete_by_counts), ratio, done, int(explicit_complete)),
            stage,
        )

    checkpoint_index = max((
        _ANALYSIS_PHASE_ORDER.index(stage_id)
        for stage_id, (score, _) in best_stages.items()
        if score[0]
    ), default=-1)
    if checkpoint_index < 0:
        current_stage = workflow.get("current_stage")
        next_index = (
            _ANALYSIS_PHASE_ORDER.index(current_stage)
            if current_stage in _ANALYSIS_PHASE_ORDER
            else 0
        )
    else:
        next_index = min(checkpoint_index + 1, len(_ANALYSIS_PHASE_ORDER) - 1)
    saved_progress = job.get("progress")
    if not isinstance(saved_progress, (int, float)) or isinstance(saved_progress, bool):
        saved_progress = 78.0
    resume_progress = min(max(float(saved_progress), 0.0), 99.0)
    resumed_stages = []
    for stage_id in _ANALYSIS_PHASE_ORDER:
        saved = best_stages.get(stage_id)
        if saved is None:
            continue
        stage = dict(saved[1])
        stage_index = _ANALYSIS_PHASE_ORDER.index(stage_id)
        if stage_index <= checkpoint_index:
            stage["status"] = "reused"
        elif stage_index > next_index:
            stage["status"] = "pending"
        elif stage_index == next_index:
            stage["status"] = "pending"
        resumed_stages.append(stage)
    next_stage = _ANALYSIS_PHASE_ORDER[next_index]
    return {
        **workflow,
        "status": "running",
        "current_stage": next_stage,
        "resume_checkpoint_stage": next_stage,
        "resume_progress": resume_progress,
        "stages": resumed_stages,
    }


def _new_scan_workflow() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "running",
        "current_stage": "enumeration",
        "counts": {},
        "stages": [
            {
                "stage": stage,
                "status": "pending",
                "unit": unit,
                "processed": 0,
                "total": None,
                "rejected": None,
                "rejection_reasons": {},
            }
            for stage, unit in (
                ("enumeration", "file"),
                ("chart_parse", "chart"),
                ("replay_parse", "replay"),
                ("match_filter", "replay"),
            )
        ],
    }


def _scan_stage(workflow: dict[str, Any], stage_id: str) -> dict[str, Any]:
    return next(
        stage for stage in workflow["stages"]
        if stage["stage"] == stage_id
    )


def _update_scan_workflow(
    workflow: dict[str, Any],
    progress: float,
    message: str,
) -> dict[str, Any]:
    updated = {
        **workflow,
        "status": "running",
        "stages": [{**stage, "rejection_reasons": dict(stage["rejection_reasons"])}
                   for stage in workflow["stages"]],
    }
    if "开始枚举" in message or "枚举" in message and "目录" in message:
        updated["current_stage"] = "enumeration"
        enumeration = _scan_stage(updated, "enumeration")
        enumeration["status"] = "running"
        if "已检查约" in message:
            raw_count = message.split("已检查约", 1)[1].split("个文件", 1)[0].strip()
            try:
                enumeration["processed"] = int(raw_count.replace(",", ""))
                enumeration["count_is_approximate"] = True
                enumeration["last_enumerated_kind"] = (
                    "replay" if "回放目录" in message else "chart" if "谱面目录" in message else None
                )
            except ValueError:
                enumeration["processed"] = None
    elif message.startswith("目录清单完成："):
        updated["current_stage"] = "enumeration"
        counts_text = message.split("：", 1)[1]
        try:
            replay_count = int(counts_text.split(" 个回放", 1)[0])
            chart_count = int(counts_text.split("、", 1)[1].split(" 张谱面", 1)[0])
        except (IndexError, ValueError):
            replay_count = chart_count = None
        enumeration = _scan_stage(updated, "enumeration")
        enumeration.update({
            "status": "completed",
            "processed": (
                replay_count + chart_count
                if replay_count is not None and chart_count is not None
                else None
            ),
            "total": (
                replay_count + chart_count
                if replay_count is not None and chart_count is not None
                else None
            ),
            "count_is_approximate": False,
            "replay_count": replay_count,
            "chart_count": chart_count,
        })
        _scan_stage(updated, "chart_parse")["total"] = chart_count
        _scan_stage(updated, "replay_parse")["total"] = replay_count
        _scan_stage(updated, "match_filter")["total"] = replay_count
        updated["counts"] = {"replay_count": replay_count, "chart_count": chart_count}
    elif message.startswith("解析谱面（") or message.startswith("解析回放（"):
        try:
            completed_units, total_units = (
                int(value)
                for value in message.rsplit("（", 1)[1].split("）", 1)[0].split("/", 1)
            )
        except (IndexError, ValueError):
            return updated
        updated["counts"]["scan_units_processed"] = completed_units
        updated["counts"]["scan_units_total"] = total_units
        inventory_counts = updated.get("counts", {})
        chart_count = inventory_counts.get("chart_count")
        if message.startswith("解析谱面"):
            updated["current_stage"] = "chart_parse"
            chart_stage = _scan_stage(updated, "chart_parse")
            chart_stage.update({
                "status": "running",
                "processed": completed_units,
                "total": chart_count if chart_count is not None else total_units,
            })
            replay_stage = _scan_stage(updated, "replay_parse")
            replay_stage["status"] = "pending"
            _scan_stage(updated, "match_filter")["status"] = "pending"
        else:
            updated["current_stage"] = "replay_parse"
            if chart_count is not None:
                _scan_stage(updated, "chart_parse").update({
                    "status": "completed",
                    "processed": chart_count,
                    "total": chart_count,
                })
            replay_processed = max(0, completed_units - (chart_count or 0))
            _scan_stage(updated, "replay_parse").update({
                "status": "running",
                "processed": replay_processed,
            })
            _scan_stage(updated, "match_filter").update({
                "status": "running",
                "processed": replay_processed,
            })
    elif message == "扫描完成":
        updated["current_stage"] = "complete"
        updated["status"] = "completed"
        for stage in updated["stages"]:
            stage["status"] = "completed"
        updated["progress"] = progress
    return updated


def _complete_scan_workflow(workflow: dict[str, Any], scan: dict[str, Any]) -> dict[str, Any]:
    result = {
        **workflow,
        "status": "completed",
        "current_stage": "complete",
        "counts": {
            "replay_count": scan.get("replay_count"),
            "chart_count": scan.get("chart_count"),
            "matched_count": scan.get("matched_count"),
            "eligible_count": scan.get("eligible_count"),
            "rejected_replay_count": scan.get("rejected_replay_count"),
            "rejected_chart_count": scan.get("rejected_chart_count"),
        },
        "stages": [{**stage, "rejection_reasons": dict(stage["rejection_reasons"])}
                   for stage in workflow["stages"]],
    }
    exclusions = scan.get("exclusions", {})
    chart_reasons = {
        reason: count
        for reason, count in exclusions.items()
        if str(reason).startswith("谱面解析失败：")
    } if isinstance(exclusions, dict) else {}
    replay_parse_reasons = {
        reason: count
        for reason, count in exclusions.items()
        if str(reason).startswith("回放解析失败：")
    } if isinstance(exclusions, dict) else {}
    replay_filter_reasons = {
        reason: count
        for reason, count in exclusions.items()
        if not str(reason).startswith(("谱面解析失败：", "回放解析失败："))
    } if isinstance(exclusions, dict) else {}
    chart_stage = _scan_stage(result, "chart_parse")
    chart_stage.update({
        "status": "completed",
        "processed": scan.get("chart_count"),
        "total": scan.get("chart_count"),
        "rejected": scan.get("rejected_chart_count"),
        "rejection_reasons": chart_reasons,
    })
    replay_parse_rejected = sum(replay_parse_reasons.values())
    replay_stage = _scan_stage(result, "replay_parse")
    replay_stage.update({
        "status": "completed",
        "processed": max(0, int(scan.get("replay_count", 0)) - replay_parse_rejected),
        "total": scan.get("replay_count"),
        "rejected": replay_parse_rejected,
        "rejection_reasons": replay_parse_reasons,
    })
    parsed_replay_count = max(0, int(scan.get("replay_count", 0)) - replay_parse_rejected)
    matching_rejected = sum(replay_filter_reasons.values())
    match_stage = _scan_stage(result, "match_filter")
    match_stage.update({
        "status": "completed",
        "processed": parsed_replay_count,
        "total": parsed_replay_count,
        "rejected": matching_rejected,
        "rejection_reasons": replay_filter_reasons,
        "matched_count": scan.get("matched_count"),
        "eligible_count": scan.get("eligible_count"),
    })
    enumeration = _scan_stage(result, "enumeration")
    enumeration.update({
        "status": "completed",
        "processed": int(scan.get("replay_count", 0)) + int(scan.get("chart_count", 0)),
        "total": int(scan.get("replay_count", 0)) + int(scan.get("chart_count", 0)),
        "count_is_approximate": False,
        "replay_count": scan.get("replay_count"),
        "chart_count": scan.get("chart_count"),
    })
    return result


def _run_scan(
    scan_id: str,
    replay_directories: list[str],
    chart_directories: list[str],
    module_selection: dict[str, str],
    module_parameters: dict[str, dict[str, Any]],
    legacy_confirmations: list[dict[str, Any]],
    cancel_event: threading.Event | None = None,
) -> None:
    cancel_event = cancel_event or threading.Event()
    store: Store = app.state.store
    workflow = _new_scan_workflow()
    _save_job(
        store,
        scan_id,
        status="scanning",
        progress=1,
        message="读取目录清单…",
        workflow=workflow,
    )
    last_progress_write = monotonic()
    current_scan_item: dict[str, Any] | None = None

    def report_activity(item: dict[str, Any]) -> None:
        nonlocal current_scan_item
        current_scan_item = item

    def report(progress: float, stage: str) -> None:
        nonlocal last_progress_write, workflow
        if cancel_event.is_set():
            raise ScanCancelledError()
        if progress >= 100.0:
            return
        now = monotonic()
        if now - last_progress_write < SCAN_PROGRESS_WRITE_INTERVAL_SECONDS:
            return
        workflow = _update_scan_workflow(workflow, progress, stage)
        if current_scan_item is not None:
            workflow["current_item"] = current_scan_item
            _scan_stage(workflow, current_scan_item["stage"])["last_item"] = current_scan_item
        _save_job(
            store,
            scan_id,
            status="scanning",
            progress=progress,
            message=stage,
            workflow=workflow,
        )
        last_progress_write = now

    try:
        confirmation_map = {
            str(Path(item.get("replay_path", "")).expanduser().resolve()): item
            for item in legacy_confirmations
            if isinstance(item, dict) and isinstance(item.get("replay_path"), str)
        }
        scan = scan_directories(
            store,
            replay_directories,
            chart_directories,
            report,
            scan_id=scan_id,
            module_registry=app.state.registry,
            trusted_modules=_trusted_module_records(),
            module_selection=module_selection,
            module_parameters=module_parameters,
            node_worker=app.state.node_worker,
            legacy_confirmations=confirmation_map,
            cancel_requested=cancel_event.is_set,
            activity=report_activity,
        )
        scan["scan_id"] = scan_id
        scan["created_at"] = utc_now()
        workflow = _complete_scan_workflow(workflow, scan)
        scan["workflow"] = workflow
        with app.state.job_lock:
            with app.state.scan_task_lock:
                if cancel_event.is_set():
                    raise ScanCancelledError()
                store.put_record("scans", scan_id, scan)
                _save_job(
                    store,
                    scan_id,
                    status="completed",
                    progress=100,
                    message=scan["message"],
                    result={"scan_id": scan_id},
                    workflow=workflow,
                    replay_count=scan.get("replay_count", 0),
                    matched_count=scan.get("matched_count", 0),
                    eligible_count=scan.get("eligible_count", 0),
                    rejected_count=scan.get("rejected_count", 0),
                )
    except ScanCancelledError:
        _mark_scan_cancelled(store, scan_id)
    except Exception as error:
        scan = {
            "scan_id": scan_id,
            "inventory_storage_id": scan_id,
            "status": "failed",
            "players": [],
            "files": [],
            "items": [],
            "replay_count": 0,
            "matched_count": 0,
            "eligible_count": 0,
            "rejected_count": 0,
            "exclusions": {},
            "message": str(error),
            "error": str(error),
        }
        workflow = _finish_task_workflow(workflow, "failed")
        if workflow is not None:
            scan["workflow"] = workflow
        store.put_record("scans", scan_id, scan)
        _save_job(
            store,
            scan_id,
            status="failed",
            progress=100,
            message=str(error),
            error=str(error),
            **({"workflow": workflow} if workflow is not None else {}),
        )
    finally:
        with app.state.scan_task_lock:
            app.state.scan_cancel_events.pop(scan_id, None)
            app.state.scan_futures.pop(scan_id, None)


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "status": "ok", "service": "MalodyVMetrics"}


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    settings = app.state.store.get_setting("app", {})
    return {**_default_paths(), **settings}


@app.get("/api/sources")
def get_sources() -> dict[str, Any]:
    return {"sources": _available_sources()}


@app.put("/api/settings")
async def put_settings(request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="设置必须是 JSON 对象。")
    current = app.state.store.get_setting("app", {})
    current.update(body)
    app.state.store.put_setting("app", current)
    return {"ok": True}


@app.get("/api/modules")
def get_modules() -> dict[str, Any]:
    return {"modules": app.state.registry.list_modules(_trusted_module_records())}


@app.get("/api/modules/candidates")
def get_module_candidates() -> dict[str, Any]:
    return {"modules": app.state.registry.list_candidates(_trusted_module_records())}


@app.post("/api/modules/{module_id}/trust")
def trust_module(module_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    with app.state.module_trust_lock:
        trusted = _trusted_module_records()
        try:
            trust_record = app.state.registry.create_trust_record(module_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="找不到该自定义模块。") from error
        except ModuleSecurityError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        trusted[module_id] = trust_record
        app.state.store.put_setting("trusted_modules", trusted)
        module = next(
            item for item in app.state.registry.list_modules(trusted)
            if item["id"] == module_id
        )
    return {"ok": True, "module": module}


@app.delete("/api/modules/{module_id}/trust")
def untrust_module(module_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    with app.state.module_trust_lock:
        trusted = _trusted_module_records()
        if not any(item["id"] == module_id for item in app.state.registry.list_candidates(trusted)):
            raise HTTPException(status_code=404, detail="找不到该自定义模块。")
        was_trusted = module_id in trusted
        trusted.pop(module_id, None)
        app.state.store.put_setting("trusted_modules", trusted)
        app.state.registry.untrust_module(module_id)
    return {"ok": True, "trusted": False, "changed": was_trusted}


@app.post("/api/scans")
def create_scan(payload: DirectoryRequest, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    replay_directories = _normalize_directory_list(payload, "replay")
    chart_directories = _normalize_directory_list(payload, "chart")
    if not replay_directories:
        raise HTTPException(status_code=422, detail="请至少选择一个回放目录。")
    if not chart_directories:
        raise HTTPException(status_code=422, detail="请至少选择一个谱面目录。")

    scan_id = uuid.uuid4().hex
    initial = {
        "scan_id": scan_id,
        "inventory_storage_id": scan_id,
        "task_type": "scan",
        "owner_pid": os.getpid(),
        "created_at": utc_now(),
        "status": "queued",
        "progress": 1,
        "players": [],
        "files": [],
        "replay_count": 0,
        "matched_count": 0,
        "eligible_count": 0,
        "rejected_count": 0,
        "message": "扫描任务已排队…",
        "workflow": _new_scan_workflow(),
    }
    app.state.store.put_record("scans", scan_id, initial)
    app.state.store.put_record("jobs", scan_id, {
        "id": scan_id,
        "task_type": "scan",
        "owner_pid": os.getpid(),
        "scan_id": scan_id,
        "created_at": initial["created_at"],
        "status": "queued",
        "progress": 1,
        "message": "扫描任务已排队…",
        "updated_at": utc_now(),
        "workflow": initial["workflow"],
    })
    app.state.store.put_setting("app", {
        **app.state.store.get_setting("app", {}),
        "replay_dir": payload.replay_dir or (replay_directories[0] if replay_directories else ""),
        "chart_dir": payload.chart_dir or (chart_directories[0] if chart_directories else ""),
        "module_selection": payload.module_selection,
        "module_parameters": payload.module_parameters,
    })
    cancel_event = threading.Event()
    with app.state.scan_task_lock:
        app.state.scan_cancel_events[scan_id] = cancel_event
        try:
            future = app.state.executor.submit(
                _run_scan,
                scan_id,
                replay_directories,
                chart_directories,
                payload.module_selection,
                payload.module_parameters,
                payload.legacy_confirmations,
                cancel_event,
            )
        except Exception as error:
            app.state.scan_cancel_events.pop(scan_id, None)
            _save_job(
                app.state.store,
                scan_id,
                status="failed",
                progress=initial["progress"],
                message="扫描任务无法启动。",
                error=str(error),
            )
            raise HTTPException(status_code=503, detail="无法启动扫描任务。") from error
        app.state.scan_futures[scan_id] = future
    return initial


@app.get("/api/scans")
def list_scans(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=9_223_372_036_854_775_807),
) -> dict[str, Any]:
    _check_local_origin(request)
    items, total = app.state.store.list_scan_summaries(limit, offset)
    with app.state.scan_task_lock:
        for item in items:
            scan_id = item["scan_id"]
            job = app.state.store.get_record("jobs", scan_id) or {}
            if isinstance(job.get("workflow"), dict):
                item["workflow"] = job["workflow"]
            event = app.state.scan_cancel_events.get(scan_id)
            future = app.state.scan_futures.get(scan_id)
            item["cancelable"] = bool(
                event is not None
                and not event.is_set()
                and (future is None or not future.done())
                and item["status"] not in {"completed", "complete", "failed", "failure", "error", "cancelled", "canceled"}
            )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.post("/api/scans/{scan_id}/cancel")
def cancel_scan(scan_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    store: Store = app.state.store
    scan = store.get_record("scans", scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="找不到该扫描任务。")
    terminal_states = {"completed", "complete", "failed", "failure", "error", "cancelled", "canceled"}
    with app.state.job_lock:
        job = store.get_record("jobs", scan_id) or {}
        status = str(job.get("status", scan.get("status", ""))).lower()
        scan_status = str(scan.get("status", "")).lower()
        if status in terminal_states or scan_status in terminal_states:
            return {"scan_id": scan_id, "status": status or scan_status, "cancelled": False}

        with app.state.scan_task_lock:
            cancel_event = app.state.scan_cancel_events.get(scan_id)
            future = app.state.scan_futures.get(scan_id)
            if cancel_event is None:
                raise HTTPException(
                    status_code=409,
                    detail="此扫描由其他服务实例启动，当前实例无法单独取消。",
                )
            cancel_event.set()
            if future is not None and future.cancel():
                _mark_scan_cancelled(store, scan_id)
                app.state.scan_cancel_events.pop(scan_id, None)
                app.state.scan_futures.pop(scan_id, None)
                return {"scan_id": scan_id, "status": "cancelled", "cancelled": True}

        _save_job(
            store,
            scan_id,
            status="cancelling",
            progress=job.get("progress", scan.get("progress", 0)),
            message="正在停止扫描…",
        )
        return {"scan_id": scan_id, "status": "cancelling", "cancelled": False}


@app.get("/api/scans/{scan_id}")
def get_scan(scan_id: str) -> dict[str, Any]:
    scan = app.state.store.get_scan_metadata(scan_id)
    job = app.state.store.get_record("jobs", scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="找不到该扫描任务。")
    if job and job.get("status") not in {"completed", "complete", "failed"}:
        response = {
            **scan,
            "status": job.get("status", scan.get("status")),
            "progress": job.get("progress", 0),
            "message": job.get("message", scan.get("message", "")),
        }
        if isinstance(job.get("workflow"), dict):
            response["workflow"] = job["workflow"]
        return response
    if job and job.get("status") == "failed":
        return {**scan, "status": "failed", "progress": 100, "message": job.get("message", scan.get("message"))}
    return scan


@app.get("/api/scans/{scan_id}/files")
def get_scan_files(
    scan_id: str,
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    q: str = "",
    legacy_only: bool = False,
    newest_first: bool = False,
) -> dict[str, Any]:
    _check_local_origin(request)
    store: Store = app.state.store
    scan = store.get_scan_metadata(scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="找不到该扫描任务。")
    if store.has_scan_file_rows(scan_id):
        files, total = store.list_scan_files(
            scan_id,
            offset=offset,
            limit=limit,
            query=q,
            legacy_only=legacy_only,
            newest_first=newest_first,
        )
    else:
        files, total = store.list_legacy_scan_files(
            scan_id,
            offset=offset,
            limit=limit,
            query=q,
            legacy_only=legacy_only,
            newest_first=newest_first,
        )
    return {"scan_id": scan_id, "items": files, "total": total, "offset": offset, "limit": limit}


def _job_is_terminal(status: Any) -> bool:
    return str(status or "").lower() in {
        "completed", "complete", "failed", "failure", "error", "cancelled", "canceled",
    }


def _scan_is_completed(status: Any) -> bool:
    return str(status or "").strip().casefold() in {
        "completed", "complete", "success", "succeeded", "done", "ready", "finished", "scanned", "matched",
    }


def _job_capabilities(job_id: str, task_type: str, status: Any) -> tuple[bool, bool]:
    if _job_is_terminal(status):
        deletable = not (
            task_type == "scan"
            and app.state.store.has_active_analysis_for_scan(job_id)
        )
        return False, deletable
    lock = app.state.scan_task_lock if task_type == "scan" else app.state.analysis_task_lock
    event_map = app.state.scan_cancel_events if task_type == "scan" else app.state.analysis_cancel_events
    future_map = app.state.scan_futures if task_type == "scan" else app.state.analysis_futures
    with lock:
        event = event_map.get(job_id)
        future = future_map.get(job_id)
        cancelable = bool(
            event is not None
            and not event.is_set()
            and (future is None or not future.done())
        )
    return cancelable, False


def _job_cancel_reason(job_id: str, task_type: str, status: Any) -> str | None:
    if _job_is_terminal(status):
        return None
    lock = app.state.scan_task_lock if task_type == "scan" else app.state.analysis_task_lock
    event_map = app.state.scan_cancel_events if task_type == "scan" else app.state.analysis_cancel_events
    with lock:
        if job_id not in event_map:
            return "此任务由其他服务实例启动，当前服务无法取消。"
    return None


@app.get("/api/jobs")
def list_jobs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=9_223_372_036_854_775_807),
) -> dict[str, Any]:
    _check_local_origin(request)
    items, total = app.state.store.list_job_summaries(limit, offset)
    for item in items:
        task_type = item["task_type"]
        item["cancelable"], item["deletable"] = _job_capabilities(
            item["id"],
            task_type,
            item.get("status"),
        )
        item["cancel_reason"] = _job_cancel_reason(
            item["id"],
            task_type,
            item.get("status"),
        )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    job = app.state.store.get_record("jobs", job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到该分析任务。")
    result = dict(job)
    result.setdefault(
        "task_type",
        "scan" if app.state.store.get_record("scans", job_id) is not None else "analysis",
    )
    result["cancelable"], result["deletable"] = _job_capabilities(
        job_id,
        result["task_type"],
        result.get("status"),
    )
    result["cancel_reason"] = _job_cancel_reason(
        job_id,
        result["task_type"],
        result.get("status"),
    )
    return result


@app.get("/api/jobs/{job_id}/progress")
def get_job_progress(job_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    live_progress = app.state.live_job_progress.get(job_id)
    if isinstance(live_progress, dict):
        return dict(live_progress)
    job = app.state.store.get_job_progress(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到该任务。")
    return job


def _player_for_saved_analysis(
    scan: dict[str, Any], job: dict[str, Any], store: Store | None = None,
) -> dict[str, Any]:
    configuration = job.get("configuration")
    if not isinstance(configuration, dict):
        raise HTTPException(status_code=409, detail="失败任务缺少分析配置，无法续算。")
    scan_id = str(configuration.get("scan_id") or job.get("scan_id") or "")
    if not scan_id or scan_id != str(job.get("scan_id") or ""):
        raise HTTPException(status_code=409, detail="失败任务的扫描来源与配置不一致。")
    selection = configuration.get("player_selection")
    selection = selection if isinstance(selection, dict) else {}
    configured_keys = configuration.get("player_keys")
    if not isinstance(configured_keys, list):
        configured_keys = selection.get("original_player_keys")
    if not isinstance(configured_keys, list):
        single_key = configuration.get("player_key") or job.get("player_key")
        configured_keys = [single_key] if isinstance(single_key, str) and single_key else []
    player_keys = [key for key in configured_keys if isinstance(key, str) and key]
    if not player_keys or len(player_keys) != len(set(player_keys)):
        raise HTTPException(status_code=409, detail="失败任务的玩家身份快照无效。")

    players = {
        player.get("key"): player
        for player in scan.get("players", [])
        if isinstance(player, dict) and isinstance(player.get("key"), str)
    }
    missing_keys = [key for key in player_keys if key not in players]
    if missing_keys:
        raise HTTPException(status_code=409, detail="失败任务的玩家身份已不在原扫描结果中。")
    selected_players = [players[key] for key in player_keys]
    manual_selection = (
        configuration.get("player_keys") is not None
        or selection.get("mode") == "manual"
    )
    inventory_id = scan.get("inventory_storage_id")
    if isinstance(inventory_id, str) and inventory_id and store is not None:
        replay_count, chart_count = store.count_scan_items(
            inventory_id,
            player_keys,
            eligible_only=True,
        )
        if replay_count <= 0:
            raise HTTPException(status_code=409, detail="原扫描中没有该玩家可分析的回放。")
        if not manual_selection:
            return selected_players[0]
        sources = {player.get("source") for player in selected_players}
        if not sources or None in sources:
            raise HTTPException(status_code=409, detail="失败任务中的手动身份缺少来源信息。")
        merge_digest = hashlib.sha256("\0".join(sorted(player_keys)).encode("utf-8")).hexdigest()
        return {
            "key": f"manual-merge:{merge_digest}",
            "name": " / ".join(dict.fromkeys(
                str(player.get("name", "")).strip()
                for player in selected_players
                if str(player.get("name", "")).strip()
            )) + "（手动合并）",
            "source": next(iter(sources)) if len(sources) == 1 else None,
            "sources": sorted(str(source) for source in sources),
            "identity_selection": "manual",
            "original_player_keys": player_keys,
            "replay_count": replay_count,
            "chart_count": chart_count,
        }
    if not manual_selection:
        eligible_items = [
            item for item in scan.get("items", [])
            if item.get("player_key") == player_keys[0] and item.get("eligible")
        ]
        if not eligible_items:
            raise HTTPException(status_code=409, detail="原扫描中没有该玩家可分析的回放。")
        return selected_players[0]

    sources = {player.get("source") for player in selected_players}
    if not sources or None in sources:
        raise HTTPException(status_code=409, detail="失败任务中的手动身份缺少来源信息。")
    eligible_items = [
        item for item in scan.get("items", [])
        if item.get("player_key") in player_keys and item.get("eligible")
    ]
    if not eligible_items:
        raise HTTPException(status_code=409, detail="原扫描中没有所选身份可分析的回放。")
    merge_digest = hashlib.sha256("\0".join(sorted(player_keys)).encode("utf-8")).hexdigest()
    return {
        "key": f"manual-merge:{merge_digest}",
        "name": " / ".join(dict.fromkeys(
            str(player.get("name", "")).strip()
            for player in selected_players
            if str(player.get("name", "")).strip()
        )) + "（手动合并）",
        "source": next(iter(sources)) if len(sources) == 1 else None,
        "sources": sorted(str(source) for source in sources),
        "identity_selection": "manual",
        "original_player_keys": player_keys,
        "replay_count": len(eligible_items),
        "chart_count": len({
            item.get("chart_hash") for item in eligible_items if item.get("chart_hash")
        }),
    }


@app.post("/api/jobs/{job_id}/resume")
def resume_analysis_job(job_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    store: Store = app.state.store
    with app.state.analysis_task_lock:
        job = store.get_record("jobs", job_id)
        if job is None or job.get("task_type") != "analysis":
            raise HTTPException(status_code=404, detail="找不到该分析任务。")
        status = str(job.get("status", "")).lower()
        if status in {"running", "cancelling"}:
            future = app.state.analysis_futures.get(job_id)
            has_live_task = job_id in app.state.analysis_cancel_events and (
                future is None or not future.done()
            )
            if has_live_task:
                raise HTTPException(status_code=409, detail="该分析任务仍在当前服务中运行。")
            status = "failed"
        if status not in {"failed", "failure", "error", "cancelled", "canceled"}:
            raise HTTPException(status_code=409, detail="只有失败或已取消的分析任务可以恢复。")
        configuration = job.get("configuration")
        if not isinstance(configuration, dict) or not isinstance(configuration.get("module_selection"), dict):
            raise HTTPException(status_code=409, detail="失败任务缺少模块配置快照，无法恢复。")
        scan_id = str(configuration.get("scan_id") or job.get("scan_id") or "")
        scan = store.get_record("scans", scan_id)
        if scan is None or not _scan_is_completed(scan.get("status")):
            raise HTTPException(status_code=409, detail="原分析使用的已完成扫描不可用。")
        player = _player_for_saved_analysis(scan, job, store)
        current_workflow = job.get("workflow") if isinstance(job.get("workflow"), dict) else None
        previous_workflow = _resume_checkpoint(job)
        if previous_workflow is None:
            previous_workflow = job.get("resume_workflow")
        if not isinstance(previous_workflow, dict):
            previous_workflow = current_workflow
        resume_progress = (
            float(previous_workflow.get("resume_progress", 78))
            if isinstance(previous_workflow, dict)
            else 78.0
        )
        history = job.get("resume_history")
        history = list(history) if isinstance(history, list) else []
        history.append({
            "status": status,
            "progress": job.get("progress", 0),
            "message": job.get("message", ""),
            "workflow": current_workflow or previous_workflow,
        })
        cancel_event = threading.Event()
        resumed_job = {
            **job,
            "owner_pid": os.getpid(),
            "player_key": player.get("key"),
            "player_name": player.get("name", job.get("player_name", "")),
            "replay_count": player.get("replay_count", job.get("replay_count", 0)),
            "chart_count": player.get("chart_count", job.get("chart_count", 0)),
            "status": "queued",
            "progress": resume_progress,
            "message": "正在恢复原分析任务并复用已有阶段缓存…",
            "analysis_id": None,
            "resume_history": history[-4:],
            "resume_workflow": previous_workflow,
            "workflow": previous_workflow,
            "updated_at": utc_now(),
        }
        resumed_job.pop("error", None)
        store.put_record("jobs", job_id, resumed_job)
        app.state.analysis_cancel_events[job_id] = cancel_event
        try:
            future = app.state.executor.submit(
                _run_analysis,
                job_id,
                scan,
                player,
                configuration,
                cancel_event,
                previous_workflow,
            )
            app.state.analysis_futures[job_id] = future
        except Exception as error:
            app.state.analysis_cancel_events.pop(job_id, None)
            resumed_job.update({
                "status": status,
                "progress": job.get("progress", 0),
                "message": job.get("message", "分析恢复失败。"),
                "error": str(error),
            })
            store.put_record("jobs", job_id, resumed_job)
            raise HTTPException(status_code=503, detail="无法启动原分析任务的恢复执行。") from error
    return {
        "job_id": job_id,
        "status": "queued",
        "resumed": True,
        "message": resumed_job["message"],
    }


def _mark_analysis_cancelled(store: Store, job_id: str) -> None:
    job = store.get_record("jobs", job_id) or {}
    workflow = _finish_task_workflow(job.get("workflow"), "cancelled")
    _save_job(
        store,
        job_id,
        status="cancelled",
        progress=job.get("progress", 0),
        message="分析已取消。",
        **({"workflow": workflow} if workflow is not None else {}),
    )


def _cancel_analysis_job(job_id: str) -> dict[str, Any]:
    store: Store = app.state.store
    with app.state.analysis_task_lock:
        job = store.get_record("jobs", job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到该分析任务。")
        status = str(job.get("status", "")).lower()
        if _job_is_terminal(status):
            return {"job_id": job_id, "status": status, "cancelled": False}

        cancel_event = app.state.analysis_cancel_events.get(job_id)
        future = app.state.analysis_futures.get(job_id)
        if cancel_event is None:
            raise HTTPException(
                status_code=409,
                detail="此分析任务由其他服务实例启动，当前实例无法单独取消。",
            )
        cancel_event.set()
        if future is not None and future.cancel():
            _mark_analysis_cancelled(store, job_id)
            app.state.analysis_cancel_events.pop(job_id, None)
            app.state.analysis_futures.pop(job_id, None)
            return {"job_id": job_id, "status": "cancelled", "cancelled": True}

        _save_job(
            store,
            job_id,
            status="cancelling",
            progress=job.get("progress", 0),
            message="正在停止分析…",
        )
        return {"job_id": job_id, "status": "cancelling", "cancelled": False}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    job = app.state.store.get_record("jobs", job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到该任务。")
    task_type = job.get("task_type")
    if task_type is None:
        task_type = "scan" if app.state.store.get_record("scans", job_id) is not None else "analysis"
    if task_type == "scan":
        return cancel_scan(job_id, request)
    return _cancel_analysis_job(job_id)


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    store: Store = app.state.store
    job = store.get_record("jobs", job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到该任务。")
    if not _job_is_terminal(job.get("status")):
        raise HTTPException(status_code=409, detail="请先取消或等待任务结束，再删除记录。")

    task_type = job.get("task_type")
    if task_type is None:
        task_type = "scan" if store.get_record("scans", job_id) is not None else "analysis"
    if task_type == "scan":
        if store.has_active_analysis_for_scan(job_id):
            raise HTTPException(status_code=409, detail="该扫描仍有排队或运行中的分析任务，请先处理这些任务。")
        store.delete_record("scans", job_id)
    elif job.get("analysis_id"):
        store.delete_record("analyses", str(job["analysis_id"]))
    store.delete_record("jobs", job_id)
    return {"deleted": True, "job_id": job_id}


@app.delete("/api/scans/{scan_id}")
def delete_scan(scan_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    store: Store = app.state.store
    scan = store.get_record("scans", scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="找不到该扫描记录。")
    job = store.get_record("jobs", scan_id) or {}
    status = job.get("status", scan.get("status"))
    if not _job_is_terminal(status):
        raise HTTPException(status_code=409, detail="请先取消或等待扫描结束，再删除记录。")
    if store.has_active_analysis_for_scan(scan_id):
        raise HTTPException(status_code=409, detail="该扫描仍有排队或运行中的分析任务，请先处理这些任务。")
    store.delete_record("scans", scan_id)
    store.delete_record("jobs", scan_id)
    return {"deleted": True, "scan_id": scan_id}


@app.post("/api/analyses")
def create_analysis(payload: AnalysisRequest, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    store = app.state.store
    scan = store.get_scan_metadata(payload.scan_id, include_legacy_inventory=True)
    if scan is None or not _scan_is_completed(scan.get("status")):
        raise HTTPException(status_code=409, detail="请先完成目录扫描。")
    scanned_players = {
        item.get("key"): item
        for item in scan.get("players", [])
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }
    manual_selection = payload.player_keys is not None
    if manual_selection:
        selected_player_keys = payload.player_keys
        if not selected_player_keys:
            raise HTTPException(status_code=422, detail="手动合并至少需要选择一个玩家身份。")
        if any(not isinstance(key, str) or not key for key in selected_player_keys):
            raise HTTPException(status_code=422, detail="手动选择的玩家身份键无效。")
        if len(set(selected_player_keys)) != len(selected_player_keys):
            raise HTTPException(status_code=422, detail="手动选择中包含重复的玩家身份。")
        if payload.player_key is not None and payload.player_key not in selected_player_keys:
            raise HTTPException(status_code=422, detail="player_key 必须包含在手动选择的 player_keys 中。")
    elif payload.player_key:
        selected_player_keys = [payload.player_key]
    else:
        raise HTTPException(status_code=422, detail="请至少选择一个玩家身份。")

    missing_player_keys = [key for key in selected_player_keys if key not in scanned_players]
    if missing_player_keys:
        raise HTTPException(status_code=404, detail="扫描结果中找不到一个或多个所选玩家身份。")
    selected_players = [scanned_players[key] for key in selected_player_keys]
    inventory_id = scan.get("inventory_storage_id")
    if manual_selection:
        sources = {player_record.get("source") for player_record in selected_players}
        if not sources or None in sources:
            raise HTTPException(status_code=422, detail="手动选择的玩家身份缺少回放来源。")
        if inventory_id:
            replay_count, chart_count = store.count_scan_items(
                str(inventory_id), selected_player_keys, eligible_only=True,
            )
        else:
            replay_count, chart_count = store.count_legacy_scan_items(
                payload.scan_id, selected_player_keys, eligible_only=True,
            )
        if replay_count <= 0:
            raise HTTPException(status_code=422, detail="所选玩家没有同时通过谱面匹配与回放筛选的数据。")
        merge_digest = hashlib.sha256("\0".join(sorted(selected_player_keys)).encode("utf-8")).hexdigest()
        player = {
            "key": f"manual-merge:{merge_digest}",
            "name": " / ".join(dict.fromkeys(
                str(player_record.get("name", "")).strip()
                for player_record in selected_players
                if str(player_record.get("name", "")).strip()
            )) + "（手动合并）",
            "source": next(iter(sources)) if len(sources) == 1 else None,
            "sources": sorted(str(source) for source in sources),
            "identity_selection": "manual",
            "original_player_keys": list(selected_player_keys),
            "replay_count": replay_count,
            "chart_count": chart_count,
        }
    else:
        player = selected_players[0]
    parser_selection = (scan.get("module_config") or {}).get("module_selection") or {}
    parser_parameters = (scan.get("module_config") or {}).get("module_parameters") or {}
    analysis_configuration = payload.model_dump()
    analysis_configuration["exclusion_policy"] = exclusion_settings(store)
    if not manual_selection:
        analysis_configuration.pop("player_keys", None)
    normalized_selection = dict(analysis_configuration.get("module_selection") or {})
    normalized_parameters = dict(analysis_configuration.get("module_parameters") or {})
    for stage, default_parser_id in (
        ("replay_parser", "auto-replay-parser"),
        ("chart_parser", "auto-chart-parser"),
    ):
        scanned_parser = parser_selection.get(stage, default_parser_id)
        if not isinstance(scanned_parser, str) or not scanned_parser:
            if stage in parser_selection:
                raise HTTPException(status_code=409, detail="扫描记录中的解析模块无效，请重新扫描。")
            scanned_parser = default_parser_id
        requested = normalized_selection.get(stage, scanned_parser)
        if requested != scanned_parser:
            raise HTTPException(status_code=409, detail="解析模块在扫描后发生变化，请重新扫描。")
        normalized_selection[stage] = scanned_parser
        scanned_parameters = parser_parameters.get(scanned_parser, {})
        if not isinstance(scanned_parameters, dict):
            scanned_parameters = {}
        if scanned_parser not in normalized_parameters:
            normalized_parameters[scanned_parser] = scanned_parameters
            continue
        requested_parameters = normalized_parameters[scanned_parser]
        if not isinstance(requested_parameters, dict):
            raise HTTPException(status_code=409, detail="解析模块参数在扫描后发生变化，请重新扫描。")
        if requested_parameters != scanned_parameters:
            raise HTTPException(status_code=409, detail="解析模块参数在扫描后发生变化，请重新扫描。")
        normalized_parameters[scanned_parser] = scanned_parameters
    analysis_configuration["module_selection"] = normalized_selection
    analysis_configuration["module_parameters"] = normalized_parameters
    if manual_selection:
        analysis_configuration["player_selection"] = {
            "mode": "manual",
            "original_player_keys": list(selected_player_keys),
        }
    else:
        if inventory_id:
            replay_count, _ = store.count_scan_items(
                str(inventory_id), [str(payload.player_key)], eligible_only=True,
            )
        else:
            replay_count, _ = store.count_legacy_scan_items(
                payload.scan_id, [str(payload.player_key)], eligible_only=True,
            )
        if replay_count <= 0:
            raise HTTPException(status_code=422, detail="该玩家没有同时通过谱面匹配与回放筛选的数据。")

    job_id = uuid.uuid4().hex
    created_at = utc_now()
    job = {
        "id": job_id,
        "task_type": "analysis",
        "owner_pid": os.getpid(),
        "scan_id": payload.scan_id,
        "player_key": player.get("key"),
        "player_name": player.get("name", ""),
        "replay_count": player.get("replay_count", 0),
        "chart_count": player.get("chart_count", 0),
        "configuration": analysis_configuration,
        "status": "queued",
        "progress": 0,
        "message": "分析任务已排队…",
        "analysis_id": None,
        "created_at": created_at,
        "updated_at": created_at,
    }
    store.put_record("jobs", job_id, job)
    cancel_event = threading.Event()
    with app.state.analysis_task_lock:
        app.state.analysis_cancel_events[job_id] = cancel_event
        try:
            future = app.state.executor.submit(
                _run_analysis,
                job_id,
                scan,
                player,
                analysis_configuration,
                cancel_event,
            )
        except Exception as error:
            app.state.analysis_cancel_events.pop(job_id, None)
            failed_job = {
                **job,
                "status": "failed",
                "message": "分析任务无法启动。",
                "error": str(error),
                "updated_at": utc_now(),
            }
            store.put_record("jobs", job_id, failed_job)
            raise HTTPException(status_code=503, detail="无法启动分析任务。") from error
        app.state.analysis_futures[job_id] = future
    return {"job_id": job_id, "status": "queued", "message": job["message"]}


def _run_analysis(
    job_id: str,
    scan: dict[str, Any],
    player: dict[str, Any],
    configuration: dict[str, Any],
    cancel_event: threading.Event | None = None,
    resume_workflow: dict[str, Any] | None = None,
) -> None:
    store: Store = app.state.store
    cancel_event = cancel_event or threading.Event()
    acquired_analysis_lock = False
    latest_workflow: dict[str, Any] | None = resume_workflow or {
        "schema_version": 1,
        "status": "running",
        "current_stage": "prepare",
        "stages": [],
    }
    try:
        from backend.app.pipeline import run_player_analysis

        def report_trace(workflow: dict[str, Any]) -> None:
            nonlocal latest_workflow
            latest_workflow = workflow
            live_progress = app.state.live_job_progress.get(job_id)
            if isinstance(live_progress, dict):
                app.state.live_job_progress[job_id] = {
                    **live_progress,
                    "workflow": workflow,
                }

        def report(progress: float, stage: str) -> None:
            with app.state.analysis_task_lock:
                if cancel_event.is_set():
                    raise AnalysisCancelledError()
                app.state.live_job_progress[job_id] = {
                    "id": job_id,
                    "status": "running",
                    "progress": progress,
                    "message": stage,
                    "error": None,
                    "analysis_id": None,
                    "workflow": latest_workflow,
                }
                _save_job(
                    store,
                    job_id,
                    status="running",
                    progress=progress,
                    message=stage,
                    workflow=latest_workflow,
                )

        while not cancel_event.is_set():
            try:
                acquired_analysis_lock = app.state.analysis_lock.acquire(timeout=0.2)
            except TypeError:
                app.state.analysis_lock.__enter__()
                acquired_analysis_lock = True
            if acquired_analysis_lock:
                break
        if cancel_event.is_set():
            raise AnalysisCancelledError()

        with app.state.analysis_task_lock:
            if cancel_event.is_set():
                raise AnalysisCancelledError()
            _save_job(
                store,
                job_id,
                status="running",
                progress=(
                    float(resume_workflow.get("resume_progress", 78))
                    if resume_workflow is not None
                    else 3
                ),
                message=(
                    "正在恢复原任务：复用已完成阶段缓存…"
                    if resume_workflow is not None
                    else "准备玩家回放数据…"
                ),
            )
        result = run_player_analysis(
            store=store,
            node_worker=app.state.node_worker,
            module_registry=app.state.registry,
            trusted_modules=_trusted_module_records(),
            scan=_analysis_scan_with_items(store, scan, player),
            player=player,
            configuration=configuration,
            progress=report,
            trace_progress=report_trace,
            resume_workflow=resume_workflow,
            trace_storage_id=job_id,
        )
        if cancel_event.is_set():
            raise AnalysisCancelledError()

        analysis_id = uuid.uuid4().hex
        result.update({
            "analysis_id": analysis_id,
            "job_id": job_id,
            "player_name": player.get("name"),
            "created_at": utc_now(),
            "configuration": configuration,
        })
        with app.state.analysis_task_lock:
            if cancel_event.is_set():
                raise AnalysisCancelledError()
            store.put_record("analyses", analysis_id, result)
            _save_job(
                store,
                job_id,
                status="completed",
                progress=100,
                message="分析完成",
                analysis_id=analysis_id,
                workflow=result.get("workflow", latest_workflow),
            )
            app.state.live_job_progress.pop(job_id, None)
    except AnalysisCancelledError:
        _mark_analysis_cancelled(store, job_id)
    except Exception as error:
        if cancel_event.is_set():
            _mark_analysis_cancelled(store, job_id)
        else:
            LOGGER.exception("Analysis task %s failed", job_id)
            workflow = _finish_task_workflow(latest_workflow, "failed")
            failed_job = store.get_record("jobs", job_id) or {}
            _save_job(
                store,
                job_id,
                status="failed",
                progress=failed_job.get("progress", 0),
                message=str(error),
                error=str(error),
                **({
                    "workflow": workflow,
                    "resume_workflow": workflow,
                } if workflow is not None else {}),
            )
            app.state.live_job_progress.pop(job_id, None)
    finally:
        app.state.live_job_progress.pop(job_id, None)
        if acquired_analysis_lock:
            app.state.analysis_lock.release()
        with app.state.analysis_task_lock:
            app.state.analysis_cancel_events.pop(job_id, None)
            app.state.analysis_futures.pop(job_id, None)


def _analysis_scan_with_items(
    store: Store,
    scan: dict[str, Any],
    player: dict[str, Any],
) -> dict[str, Any]:
    selected_player_keys = (
        player.get("original_player_keys")
        if player.get("identity_selection") == "manual"
        else [str(player.get("key") or "")]
    )
    items = (
        store.iter_scan_items(
            str(scan["inventory_storage_id"]),
            selected_player_keys,
            eligible_only=True,
        )
        if scan.get("inventory_storage_id")
        else store.iter_legacy_scan_items(
            str(scan["scan_id"]),
            selected_player_keys,
            eligible_only=True,
        )
    )
    return {**scan, "items": items}


@app.get("/api/analyses/{analysis_id}")
def get_analysis(analysis_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    result = app.state.store.get_analysis_public(analysis_id)
    if result is None:
        raise HTTPException(status_code=404, detail="找不到该分析结果。")
    return result


@app.get("/api/analyses/{analysis_id}/segments/{segment_id}/lifecycle")
def get_segment_lifecycle(
    analysis_id: str, segment_id: str, request: Request,
    view_start_ms: float | None = None,
    view_end_ms: float | None = None,
) -> dict[str, Any]:
    _check_local_origin(request)
    result = saved_analysis(app.state.store, analysis_id)
    if result is None:
        raise HTTPException(status_code=404, detail="找不到该分析结果。")
    segment = saved_segments(app.state.store, analysis_id).get(segment_id)
    trace_snapshot = result.get("trace")
    if segment is None and isinstance(trace_snapshot, dict):
        trace_storage_id = trace_snapshot.get("storage_id")
        if isinstance(trace_storage_id, str) and trace_storage_id:
            segment = app.state.store.get_analysis_segment(trace_storage_id, segment_id, isolated=True)
    if segment is None:
        app.state.store.migrate_analysis_segments_payload(analysis_id, analysis_id)
        segment = app.state.store.get_analysis_segment(analysis_id, segment_id, isolated=True)
    if segment is None:
        raise HTTPException(status_code=404, detail="找不到该片段明细。")

    replay_sha256 = segment.get("replay_sha256")
    dimensions = result.get("dimensions", [])
    dimension = next(
        (item for item in dimensions if item.get("id") == segment.get("dimension_id")),
        None,
    )
    selected_for_budgets = segment.get("selected_for_budgets")
    selected_buckets = [
        bucket
        for bucket in ("burst", "regular", "endurance")
        if isinstance(selected_for_budgets, list) and bucket in selected_for_budgets
    ]
    raw_window = segment.get("window_ms")
    window_key = str(raw_window) if isinstance(raw_window, int) and not isinstance(raw_window, bool) else None
    configuration_snapshot = result.get("configuration_snapshot", {})
    selected_fusion = (
        configuration_snapshot.get("selected_fusion")
        if isinstance(configuration_snapshot, dict)
        else None
    )
    fusion_keys = {
        "weighted-mean": "weighted",
        "recompute-joined": "recomputed",
    }
    fusion_key = (
        fusion_keys.get(selected_fusion, selected_fusion)
        if isinstance(selected_fusion, str) and selected_fusion
        else None
    )
    dimension_values = dimension.get("values") if dimension is not None else None
    contributions = []
    for bucket in selected_buckets:
        bucket_values = dimension_values.get(bucket) if isinstance(dimension_values, dict) else None
        window_values = bucket_values.get(window_key) if isinstance(bucket_values, dict) and window_key else None
        aggregate_cell = window_values.get(fusion_key) if isinstance(window_values, dict) and fusion_key else None
        contributions.append({
            "bucket": bucket,
            "window_ms": raw_window,
            "fusion": fusion_key,
            "score": aggregate_cell,
            "available": aggregate_cell is not None,
            "missing_reason": None if aggregate_cell is not None else (
                "该预算桶、判窗或融合分值未保存，无法证明对应的聚合值。"
            ),
        })
    dimension_score_available = any(item["available"] for item in contributions)
    if not selected_buckets:
        dimension_score_missing_reason = "该片段未进入任何时长预算，因此不参与维度聚合。"
    elif window_key is None:
        dimension_score_missing_reason = "片段未保存有效判窗，无法定位对应聚合分值。"
    elif fusion_key is None:
        dimension_score_missing_reason = "分析结果未保存融合方式，无法证明片段对应的聚合值。"
    elif dimension is None:
        dimension_score_missing_reason = "分析结果未保存片段对应的维度，无法定位聚合分值。"
    elif not dimension_score_available:
        dimension_score_missing_reason = "该片段对应的预算桶、判窗或融合值未保存，无法证明其参与此聚合分值。"
    else:
        dimension_score_missing_reason = None
    nodes = [
        {
            "stage": "replay_source",
            "available": bool(replay_sha256),
            "data": {
                "replay_sha256": replay_sha256,
                "replay_name": segment.get("replay_name"),
                "replay_path": segment.get("replay_id"),
                "source": segment.get("source"),
            },
            "missing_reason": None if replay_sha256 else "分析结果未保存此片段的回放 SHA-256。",
        },
        {
            "stage": "chart_source",
            "available": bool(segment.get("chart_hash")),
            "data": {"chart_hash": segment.get("chart_hash"), "chart_name": segment.get("chart_name")},
            "missing_reason": None if segment.get("chart_hash") else "分析结果未保存此片段的谱面哈希。",
        },
        *[
            {
                "stage": stage,
                "available": False,
                "data": None,
                "missing_reason": "该分析未保存逐回放的此阶段快照。",
            }
            for stage in ("replay_parse", "chart_parse", "alignment")
        ],
        {
            "stage": "segment",
            "available": True,
            "data": {
                key: segment.get(key)
                for key in (
                    "id", "dimension_id", "parent_id", "dimension_level", "category", "scope",
                    "duration_class", "start_ms", "end_ms", "duration_seconds",
                    "timeline_duration_seconds", "difficulty", "accuracy", "score", "window_ms",
                    "selected_for_budgets",
                )
            },
            "missing_reason": None,
        },
        {
            "stage": "dimension_score",
            "available": dimension_score_available,
            "data": ({
                "dimension_id": dimension.get("id"),
                "label": dimension.get("label"),
                "contributions": contributions,
            } if dimension_score_available else None),
            "missing_reason": dimension_score_missing_reason,
        },
    ]
    nodes, preview = enrich_lifecycle(
        app.state.store, result, segment, nodes, view_start_ms, view_end_ms,
    )
    chart_hash = segment.get("chart_hash")
    chart_blacklist = next(
        (entry for entry in app.state.store.list_chart_blacklist() if entry["chart_hash"] == chart_hash),
        None,
    )
    blacklist_entry = (
        app.state.store.get_replay_blacklist([replay_sha256]).get(replay_sha256.lower())
        if isinstance(replay_sha256, str) and len(replay_sha256) == 64
        else None
    )
    return {
        "analysis_id": analysis_id,
        "segment_id": segment_id,
        "replay_sha256": replay_sha256,
        "chart_hash": chart_hash,
        "chart_blacklist": chart_blacklist,
        "preview": preview,
        "blacklist": {
            "blocked": blacklist_entry is not None,
            "reason": blacklist_entry.get("reason") if blacklist_entry else None,
            "affects_existing_analysis": False,
        },
        "nodes": nodes,
        "unavailable_stages": [node["stage"] for node in nodes if not node["available"]],
    }


@app.get("/api/replay-blacklist")
def list_replay_blacklist(request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    items = app.state.store.list_replay_blacklist()
    return {"items": items, "total": len(items)}


@app.put("/api/replay-blacklist")
def put_replay_blacklist(payload: ReplayBlacklistRequest, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    try:
        item = app.state.store.set_replay_blacklist(payload.replay_sha256, payload.reason, payload.name)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"item": item}


@app.delete("/api/replay-blacklist/{replay_sha256}")
def delete_replay_blacklist(replay_sha256: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    try:
        deleted = app.state.store.remove_replay_blacklist(replay_sha256)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if not deleted:
        raise HTTPException(status_code=404, detail="该回放不在黑名单中。")
    return {"deleted": True, "replay_sha256": replay_sha256.lower()}


@app.delete("/api/analyses/{analysis_id}")
def delete_analysis(analysis_id: str, request: Request) -> dict[str, Any]:
    _check_local_origin(request)
    if not app.state.store.delete_analysis_and_job(analysis_id):
        raise HTTPException(status_code=404, detail="找不到该分析记录。")
    clear_provenance_cache()
    return {"deleted": True, "analysis_id": analysis_id}


def _analysis_configuration_label(configuration: dict[str, Any]) -> str:
    fusion = configuration.get("selected_fusion")
    fusion_labels = {
        "weighted-mean": "片段级加权",
        "recompute-joined": "拼接后重算",
    }
    if not isinstance(fusion, str) or not fusion:
        label = "旧版配置"
    else:
        label = fusion_labels.get(fusion, f"自定义融合：{fusion}")

    weight_labels = {
        "duration": "按时长加权",
        "notes": "按可评分 note 加权",
    }
    weight_by = configuration.get("weight_by")
    if weight_by in weight_labels:
        label = f"{label} · {weight_labels[weight_by]}"

    miss_windows = configuration.get("miss_windows")
    if isinstance(miss_windows, list):
        valid_windows = [
            window
            for window in miss_windows
            if isinstance(window, int) and not isinstance(window, bool)
        ]
        if valid_windows:
            label = f"{label} · 判窗 {'/'.join(map(str, valid_windows))}ms"

    if configuration.get("compare_fusion"):
        label = f"{label}（并列比较）"
    return label


@app.get("/api/analyses")
def list_analyses(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=9_223_372_036_854_775_807),
) -> dict[str, Any]:
    _check_local_origin(request)
    records, total = app.state.store.list_analysis_summaries(limit, offset)
    items = []
    for record in records:
        configuration = record.get("configuration", {})
        configuration_snapshot = {
            **configuration,
            "source_types": record.get("source_types", []),
            "source_rules": record.get("source_rules", {}),
            "dimension_summary": record.get("dimension_summary", []),
            "label": _analysis_configuration_label(configuration),
        }
        items.append({
            "analysis_id": record["analysis_id"],
            "player_name": record["player_name"],
            "created_at": record["created_at"],
            "summary": record["summary"],
            "configuration_snapshot": configuration_snapshot,
        })
    return {"items": items, "total": total, "limit": limit, "offset": offset}


app.include_router(create_exclusion_router(_check_local_origin))
app.include_router(create_provenance_router(_check_local_origin))
app.include_router(create_scan_provenance_router(_check_local_origin))


@app.get("/", include_in_schema=False)
@app.get("/{path:path}", include_in_schema=False)
def serve_frontend(path: str = ""):
    if path in {"api", "assets"} or path.startswith(("api/", "assets/")):
        raise HTTPException(status_code=404, detail="Not Found")
    if not FRONTEND_DIST.is_dir():
        raise HTTPException(status_code=404, detail="前端构建文件不存在。")

    dist_root = FRONTEND_DIST.resolve()
    requested_file = (dist_root / path).resolve()
    if requested_file.is_relative_to(dist_root) and requested_file.is_file():
        return FileResponse(requested_file)

    index_file = dist_root / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    raise HTTPException(status_code=404, detail="前端入口文件不存在。")
