from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from backend.app.exclusion_policy import exclusion_settings


class ChartBlacklistRequest(BaseModel):
    chart_hash: str
    name: str = Field(default="", max_length=500)
    reason: str = Field(default="手动排除谱面", min_length=1, max_length=500)


class ExclusionSettingsRequest(BaseModel):
    exclude_vibro: bool = True


class FileBlacklistRequest(BaseModel):
    path: str
    kind: str
    reason: str = Field(default="手动排除文件", min_length=1, max_length=500)


def create_exclusion_router(check_origin: Callable[[Request], None]) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/chart-blacklist")
    def list_charts(request: Request) -> dict[str, Any]:
        check_origin(request)
        items = request.app.state.store.list_chart_blacklist()
        return {"items": items, "total": len(items)}

    @router.put("/chart-blacklist")
    def add_chart(payload: ChartBlacklistRequest, request: Request) -> dict[str, Any]:
        check_origin(request)
        try:
            entry = request.app.state.store.set_chart_blacklist(
                payload.chart_hash, payload.reason, payload.name,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return {"item": entry}

    @router.delete("/chart-blacklist/{chart_hash}")
    def remove_chart(chart_hash: str, request: Request) -> dict[str, Any]:
        check_origin(request)
        deleted = request.app.state.store.remove_chart_blacklist(chart_hash)
        return {"deleted": deleted, "chart_hash": chart_hash.lower()}

    @router.get("/exclusion-settings")
    def get_settings(request: Request) -> dict[str, Any]:
        check_origin(request)
        return exclusion_settings(request.app.state.store)

    @router.put("/exclusion-settings")
    def save_settings(payload: ExclusionSettingsRequest, request: Request) -> dict[str, Any]:
        check_origin(request)
        settings = payload.model_dump()
        request.app.state.store.put_setting("exclusion_policy", settings)
        return settings

    @router.post("/blacklist-file")
    def blacklist_file(payload: FileBlacklistRequest, request: Request) -> dict[str, Any]:
        check_origin(request)
        path = Path(payload.path).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise HTTPException(status_code=422, detail="请提供已有文件的完整本机路径。")
        try:
            if payload.kind == "replay":
                if path.suffix.lower() not in {".mrv", ".mr", ".osr"}:
                    raise ValueError("请选择 .mrv、.mr 或 .osr 回放。")
                from backend.app.fingerprints import content_fingerprint
                sha = content_fingerprint(request.app.state.store, path)
                entry = request.app.state.store.set_replay_blacklist(sha, payload.reason, path.name)
                return {"item": entry, "kind": "replay", "name": path.name}
            if payload.kind != "chart" or path.suffix.lower() not in {".mc", ".mc_", ".osu"}:
                raise ValueError("请选择 .mc、.mc_ 或 .osu 谱面。")
            raw = path.read_bytes()
            if path.suffix.lower() == ".mc_":
                from backend.app.adapters.malody import extract_mc_chart_bytes
                raw = extract_mc_chart_bytes(raw, str(path))
            chart_hash = hashlib.md5(raw).hexdigest()
            entry = request.app.state.store.set_chart_blacklist(chart_hash, payload.reason, path.name)
            return {"item": entry, "kind": "chart", "name": path.name}
        except (OSError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    return router
