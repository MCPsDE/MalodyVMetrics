from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request

from backend.app.fingerprints import content_fingerprint
from backend.app.module_runtime import parser_cache_key, resolve_stage_module
from backend.app.provenance import cached, record, time_bins, window_notes


def create_scan_provenance_router(check_origin: Callable[[Request], None]) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/scans/{scan_id}/parse-flow")
    def parse_flow(scan_id: str, request: Request, replay_path: str) -> dict[str, Any]:
        check_origin(request)
        store = request.app.state.store
        scan = store.get_scan_metadata(scan_id)
        if scan is None:
            raise HTTPException(status_code=404, detail="找不到该扫描。")
        item = store.get_scan_file_by_replay_path(scan_id, replay_path)
        if item is None:
            raise HTTPException(status_code=404, detail="该文件不在此扫描中。")
        config = record(scan.get("module_config"))
        selections = record(config.get("module_selection"))
        parameters = record(config.get("module_parameters"))
        nodes = []
        chart = {}
        replay = {}
        for stage, path_field, default_id in (
            ("replay_parse", "replay_path", "auto-replay-parser"),
            ("chart_parse", "chart_path", "auto-chart-parser"),
        ):
            source_path = item.get(path_field)
            parsed = {}
            data = {}
            missing_reason = None
            if source_path:
                path = Path(source_path)
                parser_stage = "replay_parser" if stage == "replay_parse" else "chart_parser"
                module_id = str(selections.get(parser_stage, default_id))
                try:
                    module = resolve_stage_module(
                        request.app.state.registry,
                        store.get_setting("trusted_modules", {}),
                        request.app.state.node_worker,
                        parser_stage, module_id, record(parameters.get(module_id)),
                    )
                    sha = content_fingerprint(store, path)
                    file_format = path.suffix.lower().lstrip(".")
                    payload = {
                        "file_sha256": sha, "format": file_format,
                        "source": "osu" if file_format in {"osu", "osr"} else "malody",
                    }
                    key = parser_cache_key(module, payload)
                    parsed = cached(store, stage, key)
                    data = {
                        "path": source_path, "file_sha256": sha,
                        "cache_key": key, "module": module["identity"],
                        "chart_hash": parsed.get("chart_hash"),
                        "key_count": parsed.get("key_count"), "mode": parsed.get("mode"),
                        "note_count": len(parsed.get("notes", [])),
                        "record_count": len(parsed.get("records", [])),
                        "frame_count": len(parsed.get("frames", [])),
                        "player_name": parsed.get("player_name"),
                        "user_id": parsed.get("user_id"),
                        "mods": parsed.get("mods"),
                    }
                    if not parsed:
                        missing_reason = "该文件未保留当前解析模块的缓存。"
                except (ValueError, OSError) as error:
                    missing_reason = str(error)
            else:
                missing_reason = item.get("reason") or "未配对到谱面。"
            nodes.append({
                "stage": stage, "available": bool(parsed),
                "data": data, "missing_reason": missing_reason,
            })
            if stage == "chart_parse":
                chart = parsed
            else:
                replay = parsed
        notes = chart.get("notes", [])
        start = min((float(note["start_ms"]) for note in notes), default=0.0)
        nodes.append({
            "stage": "matching", "available": True,
            "data": {
                "replay_chart_hash": replay.get("chart_hash") or item.get("chart_hash"),
                "chart_hash": chart.get("chart_hash"),
                "matched": item.get("status") == "matched",
                "reason": item.get("reason"),
            },
        })
        return {
            "file": item, "nodes": nodes,
            "notes": window_notes(notes, start, start + 8000.0),
            "density": time_bins(notes),
            "view_start_ms": start, "view_end_ms": start + 8000.0,
        }

    return router
