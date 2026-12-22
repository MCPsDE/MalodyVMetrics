from __future__ import annotations

from collections import Counter
from bisect import bisect_right
from functools import lru_cache
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query, Request

from backend.app.algorithms import baka_quadratic_accuracy
from backend.app.malody_mods import prepare_malody_mod_chart
from backend.app.malody_speed import scale_malody_chart_timeline
from backend.app.store import CACHE_MISS, Store


STAGE_ORDER = (
    "replay_source", "chart_source", "replay_parse", "chart_parse",
    "chart_transform", "alignment", "classification", "labels",
    "sparse_excerpt", "segmentation", "segment", "difficulty",
    "accuracy", "selection", "dimension_score",
)


@lru_cache(maxsize=1)
def saved_analysis(store: Store, analysis_id: str) -> dict[str, Any] | None:
    metadata = store.get_analysis_metadata(analysis_id, isolated=True)
    if not isinstance(metadata, dict):
        return None
    return metadata


@lru_cache(maxsize=1)
def saved_segments(store: Store, analysis_id: str) -> dict[str, dict[str, Any]]:
    result = saved_analysis(store, analysis_id) or {}
    return {segment["id"]: segment for segment in result.get("segments", [])}


@lru_cache(maxsize=1)
def saved_rankings(
    store: Store, analysis_id: str, dimension_id: str, window_ms: int,
) -> dict[str, list[dict[str, Any]]]:
    result = saved_analysis(store, analysis_id) or {}
    rankings: dict[str, list[dict[str, Any]]] = {}
    for segment in result.get("segments", []):
        if segment.get("dimension_id") != dimension_id or segment.get("window_ms") != window_ms:
            continue
        for selection in segment.get("selection_trace", []):
            bucket = str(selection.get("bucket", ""))
            rankings.setdefault(bucket, []).append({
                **selection,
                "segment_id": segment["id"],
                "replay_name": segment.get("replay_name"),
                "chart_name": segment.get("chart_name"),
                "start_ms": segment.get("start_ms"),
                "end_ms": segment.get("end_ms"),
            })
    for candidates in rankings.values():
        candidates.sort(key=lambda entry: entry.get("difficulty_rank") or float("inf"))
    return rankings


def clear_provenance_cache() -> None:
    saved_rankings.cache_clear()
    saved_segments.cache_clear()
    saved_analysis.cache_clear()


def record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def cached(store: Store, stage: str, key: Any, *, isolated: bool = False) -> dict[str, Any]:
    if not isinstance(key, str) or not key:
        return {}
    value = store.get_cache(stage, key, isolated=isolated)
    return {} if value is CACHE_MISS else record(value)


def time_bins(notes: list[dict[str, Any]], count: int = 96) -> dict[str, Any]:
    if not notes:
        return {"start_ms": 0.0, "end_ms": 0.0, "bins": []}
    start = min(float(note["start_ms"]) for note in notes)
    end = max(float(note.get("end_ms", note["start_ms"])) for note in notes)
    width = max(1.0, (end - start) / count)
    bins = [0] * count
    for note in notes:
        index = min(count - 1, max(0, int((float(note["start_ms"]) - start) / width)))
        bins[index] += 1
    return {"start_ms": start, "end_ms": end, "bin_width_ms": width, "bins": bins}


def window_notes(notes: list[dict[str, Any]], start: float, end: float) -> list[dict[str, Any]]:
    return [
        {
            "id": str(note["id"]), "lane": note["lane"], "kind": note.get("kind", "tap"),
            "start_ms": note["start_ms"], "end_ms": note.get("end_ms", note["start_ms"]),
        }
        for note in notes
        if float(note["start_ms"]) <= end
        and float(note.get("end_ms", note["start_ms"])) >= start
    ]


def enrich_lifecycle(
    store: Store,
    result: dict[str, Any],
    segment: dict[str, Any],
    nodes: list[dict[str, Any]],
    view_start_ms: float | None = None,
    view_end_ms: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    trace = record(result.get("trace"))
    trace_storage_id = trace.get("storage_id")
    if isinstance(trace_storage_id, str) and trace_storage_id:
        fragment = record(store.get_analysis_trace_record(
            trace_storage_id,
            "fragment",
            str(segment.get("trace_ref") or ""),
            isolated=True,
        ))
        replay = record(store.get_analysis_trace_record(
            trace_storage_id,
            "replay",
            str(fragment.get("replay_ref") or segment.get("trace_replay_ref") or ""),
            isolated=True,
        ))
        chart = record(store.get_analysis_trace_record(
            trace_storage_id,
            "chart",
            str(fragment.get("chart_ref") or replay.get("chart_ref") or ""),
            isolated=True,
        ))
    else:
        fragment = record(record(trace.get("fragments")).get(segment.get("trace_ref")))
        replay = record(record(trace.get("replays")).get(segment.get("replay_sha256")))
        chart = record(record(trace.get("charts")).get(fragment.get("chart_ref") or replay.get("chart_ref")))
    replay_stages = record(replay.get("stages"))
    chart_stages = record(chart.get("stages"))
    fragment_stages = record(fragment.get("stages"))
    chart_parse = record(chart_stages.get("chart_parse") or replay_stages.get("chart_parse"))
    chart_path = str(replay.get("chart_path") or "")
    chart_hash = (
        segment.get("chart_hash")
        or chart.get("chart_hash")
        or chart_parse.get("chart_hash")
        or replay.get("chart_hash")
        or ""
    )
    chart_name = segment.get("chart_name") or chart.get("chart_name")
    if not chart_name and chart_path:
        chart_name = chart_path.replace("\\", "/").rsplit("/", 1)[-1]
    dimension = record(record(chart.get("dimensions")).get(segment.get("dimension_id")))
    by_stage = {node["stage"]: node for node in nodes}

    def add(stage: str, data: Any) -> None:
        value = dict(record(data))
        if not value:
            by_stage.setdefault(stage, {
                "stage": stage, "available": False, "data": None,
                "missing_reason": "此历史分析未保存该阶段；重新分析可记录完整流程。",
            })
            return
        by_stage[stage] = {
            "stage": stage, "available": value.get("available", True), "data": value,
            "missing_reason": value.get("missing_reason"),
        }

    add("chart_source", {
        "available": bool(chart_hash or segment.get("chart_name") or chart_path),
        "chart_hash": chart_hash or None,
        "chart_name": chart_name,
        "chart_path": chart_path or None,
    })
    for stage in ("replay_parse", "chart_parse", "alignment"):
        add(stage, replay_stages.get(stage) or chart_stages.get(stage))
    for stage in ("chart_transform", "classification"):
        add(stage, chart_stages.get(stage))
    for stage in ("labels", "sparse_excerpt", "segmentation"):
        add(stage, dimension.get(stage) or chart_stages.get(stage))
    for stage in ("difficulty", "accuracy"):
        add(stage, fragment_stages.get(stage))
    dimension_result = next(
        (entry for entry in result.get("dimensions", []) if entry.get("id") == segment.get("dimension_id")),
        {},
    )
    selections = []
    saved_selection_trace = segment.get("selection_trace")
    if not isinstance(saved_selection_trace, list):
        saved_selection = record(fragment_stages.get("selection"))
        saved_selection_trace = saved_selection.get("order_and_rejections", [])
    for raw_selection in saved_selection_trace:
        selection = dict(raw_selection)
        quality = record(record(record(dimension_result.get("quality")).get(selection.get("bucket"))).get(str(segment.get("window_ms"))))
        selection["target_seconds"] = quality.get("target_seconds")
        selection["eligible_segments"] = quality.get("eligible_segments")
        selection["candidate_segments"] = quality.get("candidate_segments")
        selections.append(selection)
    add("selection", {
        "available": isinstance(segment.get("selection_trace"), list),
        "window_ms": segment.get("window_ms"),
        "selected_for_budgets": segment.get("selected_for_budgets"),
        "order_and_rejections": selections,
    })
    fusion_node = by_stage.get("dimension_score")
    if fusion_node:
        fusion_data = record(fusion_node.get("data"))
        fusion_data["module"] = record(record(result.get("configuration_snapshot")).get("modules")).get("fusion")
        fusion_data["weight_by"] = record(record(result.get("configuration_snapshot")).get("parameters")).get("weight_by")
        fusion_data["selection"] = segment.get("selection_trace", [])
        enriched_contributions = []
        compare = record(result.get("configuration_snapshot")).get("compare_fusion") is True
        for contribution in fusion_data.get("contributions", []):
            quality = record(record(record(dimension_result.get("quality")).get(contribution["bucket"])).get(str(segment.get("window_ms"))))
            contribution["quality"] = {
                key: value for key, value in quality.items()
                if not isinstance(value, (dict, list))
            }
            contribution["aggregation"] = quality.get("fusion_trace")
            enriched_contributions.append(contribution)
            if compare and contribution.get("fusion") in {"weighted", "recomputed"}:
                other = "recomputed" if contribution["fusion"] == "weighted" else "weighted"
                other_score = record(record(quality.get("fusion_trace")).get("values")).get(other)
                if other_score is not None:
                    enriched_contributions.append({
                        **contribution, "fusion": other, "score": other_score,
                    })
        fusion_data["contributions"] = enriched_contributions
        fusion_node["data"] = fusion_data

    parsed = cached(store, "chart_parse", chart_parse.get("cache_key"), isolated=True)
    parsed_replay = cached(store, "replay_parse", record(replay_stages.get("replay_parse")).get("cache_key"), isolated=True)
    aligned = cached(store, "alignment", record(replay_stages.get("alignment")).get("cache_key"), isolated=True)
    original_notes = parsed.get("notes", [])
    transformed_notes = original_notes
    transform = record(chart_stages.get("chart_transform"))
    playback_rate = float(transform.get("playback_rate") or 1.0)
    reconstruction_error = None
    transformed = cached(store, "chart_transform", transform.get("cache_key"), isolated=True)
    has_saved_transform = bool(transformed.get("notes"))
    if has_saved_transform:
        transformed_notes = transformed["notes"]
    elif original_notes:
        transformed = parsed
        try:
            if parsed_replay.get("source") == "malody":
                transformed = prepare_malody_mod_chart(parsed, parsed_replay)
                transformed = scale_malody_chart_timeline(transformed, playback_rate)
            transformed_notes = transformed["notes"]
        except (ValueError, KeyError, TypeError) as error:
            transformed_notes = []
            reconstruction_error = str(error)
    lane_mapping = record(record(transform.get("mod_transform")).get("lane_mapping")).get("source_to_play_lane")
    if lane_mapping is None:
        replay_mods = parsed_replay.get("mods")
        replay_mods = replay_mods if isinstance(replay_mods, list) else []
        lane_mapping = [3, 2, 1, 0] if "Flip" in replay_mods else [0, 1, 2, 3]
        if lane_mapping != [0, 1, 2, 3]:
            transformed_notes = [
                {**note, "lane": lane_mapping[int(note["lane"])]}
                for note in transformed_notes
            ]
    if "chart_transform" in by_stage and record(by_stage["chart_transform"].get("data")):
        by_stage["chart_transform"]["data"]["preview_lane_mapping"] = lane_mapping
    start = float(view_start_ms if view_start_ms is not None else segment.get("start_ms") or 0.0)
    end = float(view_end_ms if view_end_ms is not None else start + 8000.0)
    if end <= start:
        end = start + 8000.0
    intervals = record(dimension.get("labels")).get("intervals_ms", [])
    interval_starts = [float(interval[0]) for interval in intervals]
    def retained(note: dict[str, Any]) -> bool:
        time = float(note["start_ms"])
        index = bisect_right(interval_starts, time) - 1
        return index >= 0 and time <= float(intervals[index][1])
    retained_ids = {
        str(note["id"]) for note in transformed_notes
        if retained(note)
    }
    observations = [
        dict(observation) for observation in aligned.get("observations", []) + aligned.get("hold_tails", [])
        if start <= float(observation.get("time_ms", 0)) <= end
    ]
    fragment_note_ids = {
        str(note["id"]) for note in transformed_notes
        if str(note["id"]) in retained_ids
        and float(segment.get("start_ms") or 0.0) <= float(note["start_ms"]) <= float(segment.get("end_ms") or 0.0)
    }
    missed_head_ids = {
        str(head.get("note_id")) for head in aligned.get("observations", [])
        if head.get("kind") == "hold_head" and head.get("matched") is False
        and head.get("delta_ms") is None and head.get("event_time_ms") is None
    }
    window = float(segment.get("window_ms") or 100)
    module_id = str(record(record(fragment_stages.get("accuracy")).get("module")).get("id", ""))
    builtin_baka_ids = {"baka-lower", "baka-e-lower"}
    builtin_baka = module_id in builtin_baka_ids
    if not module_id:
        module_id = str(record(record(result.get("configuration_snapshot")).get("module_selection")).get(
            "ln_accuracy" if segment.get("scope") == "LN" else "rc_accuracy", "",
        ))
        builtin_baka = module_id in builtin_baka_ids
    for observation in observations:
        note_id = str(observation.get("note_id"))
        observation["in_excerpt"] = note_id in retained_ids
        observation["in_fragment"] = note_id in fragment_note_ids
        tail = observation.get("kind") == "hold_tail"
        if (
            tail and observation.get("scorable") is False
            and observation.get("matched") is False
            and observation.get("missing_reason") == "hold_head_missed"
            and note_id in missed_head_ids
        ):
            observation["scorable"] = True
            observation["normalized_missed_head_tail"] = True
        score_reason = (
            "outside_fragment" if note_id not in fragment_note_ids else
            "tail_excluded_from_rc" if tail and segment.get("scope") != "LN" else
            "unscorable" if observation.get("scorable") is False else "included"
        )
        observation["score_reason"] = score_reason
        observation["participates_in_score"] = score_reason == "included"
        scoring_window = window * 1.5 if tail else window
        observation["scoring_window_ms"] = scoring_window
        if builtin_baka and observation["participates_in_score"]:
            observation["baka_value"] = (
                baka_quadratic_accuracy(observation.get("delta_ms"), scoring_window)
                if observation.get("matched", True) else 0.0
            )
    input_events = [
        {"time_ms": event["time"], "lane": cell.get("lane", cell.get("index", cell.get("value"))), "kind": cell["kind"]}
        for event in parsed_replay.get("records", [])
        if start <= float(event.get("time", 0)) <= end
        for cell in event.get("cells", [])
        if cell.get("kind") in {"indexed_down", "indexed_up"}
    ]
    classification_key = record(chart_stages.get("classification")).get("cache_key")
    classified = store.get_cache("classifier", classification_key, isolated=True) if isinstance(classification_key, str) else CACHE_MISS
    origin = float(transformed.get("classifier_origin_ms", 0.0))
    raw_intervals = [
        {
            "family": pattern.get("family"), "subtype": pattern.get("subtype"),
            "start_ms": origin + float(pattern["start_ms"]),
            "end_ms": origin + float(pattern["end_ms"]),
        }
        for pattern in classified
    ] if isinstance(classified, list) else []
    preview = {
        "available": bool(original_notes),
        "source": "stage_cache",
        "transform_source": "saved_stage_cache" if has_saved_transform else "reconstructed_from_cached_sources",
        "missing_reason": reconstruction_error or (None if original_notes else "此结果未保存可定位的谱面解析缓存。"),
        "view_start_ms": start, "view_end_ms": end,
        "playback_rate": playback_rate,
        "original_notes": window_notes(original_notes, start * playback_rate, end * playback_rate),
        "transformed_notes": [
            {**note, "retained": note["id"] in retained_ids}
            for note in window_notes(transformed_notes, start, end)
        ],
        "original_density": time_bins(original_notes),
        "transformed_density": time_bins(transformed_notes),
        "intervals_ms": intervals,
        "classification_intervals": raw_intervals,
        "input_events": input_events,
        "template_id": fragment.get("template_id"),
        "observations": observations,
        "segment_start_ms": segment.get("start_ms"),
        "segment_end_ms": segment.get("end_ms"),
        "builtin_baka": builtin_baka,
    }
    return [by_stage[stage] for stage in STAGE_ORDER if stage in by_stage], preview


def create_provenance_router(check_origin: Callable[[Request], None]) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/jobs/{job_id}/flow")
    def live_job_flow(
        job_id: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=40, ge=1, le=200),
        q: str = "",
    ) -> dict[str, Any]:
        check_origin(request)
        store: Store = request.app.state.store
        job = record(store.get_record("jobs", job_id))
        if not job or job.get("task_type") != "analysis":
            raise HTTPException(status_code=404, detail="找不到该玩家分析任务。")
        replay_rows, total = store.list_analysis_trace_records(
            job_id,
            "replay",
            offset,
            limit,
            q,
            newest_first=True,
        )
        segment_summaries = store.summarize_analysis_segments_by_replay(
            job_id,
            (replay_ref for replay_ref, _ in replay_rows),
        )
        items = [{
            "replay_ref": replay_ref,
            "replay_sha256": replay.get("replay_sha256"),
            "file_name": replay.get("file_name"),
            "player_name": replay.get("player_name"),
            "status": replay.get("status"),
            "chart_hash": replay.get("chart_hash"),
            "rejection": replay.get("rejection"),
            "stages": list(record(replay.get("stages"))),
            "segment_count": int(segment_summaries.get(replay_ref, {}).get("segment_count", 0)),
            "selected_count": int(segment_summaries.get(replay_ref, {}).get("selected_count", 0)),
        } for replay_ref, replay in replay_rows]
        return {
            "job_id": job_id,
            "status": job.get("status"),
            "workflow": job.get("workflow"),
            "status_counts": store.count_analysis_trace_statuses(job_id, "replay", q),
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
        }

    @router.get("/jobs/{job_id}/replays/{replay_ref}/flow")
    def live_replay_flow(job_id: str, replay_ref: str, request: Request) -> dict[str, Any]:
        check_origin(request)
        store: Store = request.app.state.store
        job = record(store.get_record("jobs", job_id))
        if not job or job.get("task_type") != "analysis":
            raise HTTPException(status_code=404, detail="找不到该玩家分析任务。")
        replay = record(store.get_analysis_trace_record(job_id, "replay", replay_ref))
        if not replay:
            raise HTTPException(status_code=404, detail="该回放的处理快照尚未写入。")
        chart = record(store.get_analysis_trace_record(
            job_id,
            "chart",
            str(replay.get("chart_ref") or ""),
        ))
        return {
            "replay": replay,
            "nodes": [{"stage": stage, "available": record(value).get("available", True), "data": value}
                      for stage, value in {**record(chart.get("stages")), **record(replay.get("stages"))}.items()],
            "dimensions": chart.get("dimensions", {}),
        }

    @router.get("/jobs/{job_id}/replays/{replay_ref}/fragments")
    def live_replay_fragments(
        job_id: str,
        replay_ref: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=1, le=40),
    ) -> dict[str, Any]:
        check_origin(request)
        store: Store = request.app.state.store
        job = record(store.get_record("jobs", job_id))
        if not job or job.get("task_type") != "analysis":
            raise HTTPException(status_code=404, detail="找不到该玩家分析任务。")
        replay = record(store.get_analysis_trace_record(job_id, "replay", replay_ref))
        if not replay:
            raise HTTPException(status_code=404, detail="该回放的处理快照尚未写入。")

        raw_fragment_refs = replay.get("fragment_refs")
        fragment_refs = [
            fragment_ref
            for fragment_ref in raw_fragment_refs
            if isinstance(fragment_ref, str) and fragment_ref
        ] if isinstance(raw_fragment_refs, list) else []
        page_refs = fragment_refs[offset:offset + limit]
        fragments = store.get_analysis_trace_records_by_keys(
            job_id,
            "fragment",
            page_refs,
        )
        stage_names = ("difficulty", "accuracy", "selection", "fusion")
        items = []
        for fragment_ref in page_refs:
            fragment = record(fragments.get(fragment_ref))
            stages = record(fragment.get("stages"))
            items.append({
                "fragment_ref": fragment_ref,
                "dimension_id": fragment.get("dimension_id"),
                "template_id": fragment.get("template_id"),
                "status": fragment.get("status", "unavailable"),
                "input": record(fragment.get("input")),
                "stages": {
                    stage: stages[stage]
                    for stage in stage_names
                    if stage in stages
                },
                **({"missing_reason": "片段处理快照尚未写入。"} if not fragment else {}),
            })
        return {
            "job_id": job_id,
            "replay_ref": replay_ref,
            "job_status": job.get("status"),
            "items": items,
            "total": len(fragment_refs),
            "offset": offset,
            "limit": limit,
        }

    @router.get("/analyses/{analysis_id}/dimensions/{dimension_id}/selection")
    def budget_selection(
        analysis_id: str, dimension_id: str, request: Request,
        bucket: str = "regular", window_ms: int = 100,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=40, ge=1, le=200),
    ) -> dict[str, Any]:
        check_origin(request)
        store = request.app.state.store
        result = saved_analysis(store, analysis_id)
        if result is None:
            raise HTTPException(status_code=404, detail="找不到该分析结果。")
        dimension = next(
            (entry for entry in result.get("dimensions", []) if entry.get("id") == dimension_id),
            None,
        )
        if dimension is None:
            raise HTTPException(status_code=404, detail="找不到该能力维度。")
        quality = record(record(record(dimension.get("quality")).get(bucket)).get(str(window_ms)))
        trace_storage_id = record(result.get("trace")).get("storage_id")
        segment_storage_id = (
            trace_storage_id if isinstance(trace_storage_id, str) and trace_storage_id
            else analysis_id
        )
        if isinstance(segment_storage_id, str) and segment_storage_id:
            store.migrate_analysis_segments_payload(analysis_id, segment_storage_id)
            candidates, total = store.list_analysis_segment_selections(
                segment_storage_id,
                dimension_id,
                window_ms,
                bucket,
                offset=offset,
                limit=limit,
            )
        else:
            candidates = saved_rankings(store, analysis_id, dimension_id, window_ms).get(bucket, [])
            total = len(candidates)
        return {
            "analysis_id": analysis_id, "dimension_id": dimension_id,
            "bucket": bucket, "window_ms": window_ms,
            "target_seconds": quality.get("target_seconds"),
            "effective_seconds": quality.get("effective_seconds"),
            "candidate_segments": quality.get("candidate_segments"),
            "eligible_segments": quality.get("eligible_segments"),
            "selected_segments": quality.get("selected_segments"),
            "rejected_low_accuracy": quality.get("rejected_low_accuracy"),
            "rejected_unavailable_accuracy": quality.get("rejected_unavailable_accuracy"),
            "items": candidates if isinstance(segment_storage_id, str) and segment_storage_id else candidates[offset:offset + limit],
            "total": total, "offset": offset, "limit": limit,
        }

    @router.get("/analyses/{analysis_id}/segment-chart-data")
    def analysis_segment_chart_data(
        analysis_id: str,
        request: Request,
        scope: str = "",
        level: str = "",
        dimension_id: str = "",
        window_ms: int = Query(default=0, ge=0, le=200),
        min_accuracy: float = Query(default=90, ge=0, le=100),
    ) -> dict[str, Any]:
        check_origin(request)
        store = request.app.state.store
        analysis = store.get_analysis_metadata(analysis_id)
        if analysis is None:
            raise HTTPException(status_code=404, detail="找不到该分析结果。")
        trace_storage_id = record(analysis.get("trace")).get("storage_id")
        storage_id = (
            trace_storage_id
            if isinstance(trace_storage_id, str) and trace_storage_id
            else analysis_id
        )
        aggregates = store.aggregate_analysis_chart_data(
            storage_id,
            analysis_id=analysis_id,
            scope=scope,
            dimension_level=level,
            dimension_id=dimension_id,
            window_ms=window_ms,
            min_accuracy=min_accuracy,
        )
        return {"analysis_id": analysis_id, **aggregates}

    @router.get("/analyses/{analysis_id}/segments")
    def analysis_segments(
        analysis_id: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=500),
        q: str = "",
        scope: str = "",
        level: str = "",
        dimension_id: str = "",
        duration_class: str = "",
        window_ms: int = Query(default=0, ge=0, le=200),
        min_accuracy: float = Query(default=0, ge=0, le=100),
        sort_by: str = Query(
            default="score",
            pattern="^(score|difficulty|accuracy|duration_seconds|category|scope|window_ms)$",
        ),
        sort_direction: str = Query(default="desc", pattern="^(asc|desc)$"),
    ) -> dict[str, Any]:
        check_origin(request)
        store = request.app.state.store
        storage_ids = store.get_analysis_segment_storage_ids(analysis_id)
        if storage_ids is None:
            raise HTTPException(status_code=404, detail="找不到该分析结果。")
        segment_storage_id = next(
            (storage_id for storage_id in storage_ids if store.has_analysis_segments(storage_id)),
            None,
        )
        if segment_storage_id:
            segments, total = store.list_analysis_segments(
                segment_storage_id,
                offset=offset,
                limit=limit,
                query=q,
                scope=scope,
                dimension_level=level,
                dimension_id=dimension_id,
                duration_class=duration_class,
                window_ms=window_ms,
                min_accuracy=min_accuracy,
                sort_by=sort_by,
                sort_direction=sort_direction,
                include_total=False,
            )
            has_more = len(segments) > limit
            segments = segments[:limit]
        else:
            segments, has_more = store.list_legacy_analysis_segments(
                analysis_id,
                offset=offset,
                limit=limit,
                query=q,
                scope=scope,
                dimension_level=level,
                dimension_id=dimension_id,
                duration_class=duration_class,
                window_ms=window_ms,
                min_accuracy=min_accuracy,
                sort_by=sort_by,
                sort_direction=sort_direction,
            )
            total = None
        if total is None and not has_more and (offset == 0 or segments):
            total = offset + len(segments)
        return {
            "analysis_id": analysis_id,
            "items": segments,
            "total": total,
            "has_more": has_more,
            "offset": offset,
            "limit": limit,
            "sort_by": sort_by,
            "sort_direction": sort_direction,
        }

    @router.get("/analyses/{analysis_id}/flow")
    def analysis_flow(
        analysis_id: str, request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=40, ge=1, le=200),
        q: str = "",
    ) -> dict[str, Any]:
        check_origin(request)
        result = request.app.state.store.get_analysis_flow_metadata(analysis_id)
        if result is None:
            raise HTTPException(status_code=404, detail="找不到该分析结果。")
        trace = record(result.get("trace"))
        trace_storage_id = trace.get("storage_id")
        if isinstance(trace_storage_id, str) and trace_storage_id:
            replay_rows, total, status_counts = request.app.state.store.list_analysis_trace_records_by_status(
                trace_storage_id,
                "replay",
                offset,
                limit,
                q,
                summary=True,
            )
            segment_summaries = request.app.state.store.summarize_analysis_segments_by_replay(
                trace_storage_id,
                (replay_ref for replay_ref, _ in replay_rows),
                include_metadata=False,
            )
            items = [{
                "replay_sha256": replay_ref,
                "file_name": replay.get("file_name"),
                "player_name": replay.get("player_name"),
                "status": replay.get("status"),
                "chart_hash": replay.get("chart_hash"),
                "rejection": replay.get("rejection"),
                "stages": list(record(replay.get("stages"))),
                "segment_count": int(segment_summaries.get(replay_ref, {}).get("segment_count", 0)),
                "selected_count": int(segment_summaries.get(replay_ref, {}).get("selected_count", 0)),
                "segment_id": segment_summaries.get(replay_ref, {}).get("segment_id"),
            } for replay_ref, replay in replay_rows]
            return {
                "analysis_id": analysis_id,
                "workflow": result.get("workflow"),
                "summary": result.get("summary"),
                "exclusions": result.get("exclusions"),
                "status_counts": status_counts,
                "items": items,
                "total": total,
                "has_more": offset + len(replay_rows) < total,
                "offset": offset,
                "limit": limit,
            }
        segment_summaries, total, has_more = request.app.state.store.list_analysis_segment_replay_summaries(
            analysis_id,
            offset=offset,
            limit=limit,
            query=q,
        )
        rows = [{
            "replay_sha256": summary["replay_trace_ref"],
            "file_name": summary.get("replay_name"),
            "player_name": None,
            "status": "saved",
            "chart_hash": summary.get("chart_hash"),
            "rejection": None,
            "stages": [],
            "segment_count": int(summary.get("segment_count", 0)),
            "selected_count": int(summary.get("selected_count", 0)),
            "segment_id": summary.get("first_segment_id"),
        } for summary in segment_summaries]
        return {
            "analysis_id": analysis_id, "workflow": result.get("workflow"),
            "summary": result.get("summary"), "exclusions": result.get("exclusions"),
            "status_counts": {"saved": total} if isinstance(total, int) and total else {},
            "items": rows, "total": total, "has_more": has_more,
            "offset": offset, "limit": limit,
        }

    @router.get("/analyses/{analysis_id}/replays/{replay_sha256}/flow")
    def replay_flow(analysis_id: str, replay_sha256: str, request: Request) -> dict[str, Any]:
        check_origin(request)
        result = request.app.state.store.get_analysis_flow_metadata(analysis_id)
        if result is None:
            raise HTTPException(status_code=404, detail="找不到该分析结果。")
        trace = record(result.get("trace"))
        trace_storage_id = trace.get("storage_id")
        if isinstance(trace_storage_id, str) and trace_storage_id:
            replay = record(request.app.state.store.get_analysis_trace_record(
                trace_storage_id,
                "replay",
                replay_sha256,
                isolated=True,
            ))
            chart = record(request.app.state.store.get_analysis_trace_record(
                trace_storage_id,
                "chart",
                str(replay.get("chart_ref") or ""),
                isolated=True,
            ))
        else:
            result = saved_analysis(request.app.state.store, analysis_id) or result
            trace = record(result.get("trace"))
            replay = record(record(trace.get("replays")).get(replay_sha256))
            chart = record(record(trace.get("charts")).get(replay.get("chart_ref")))
        if not replay:
            raise HTTPException(status_code=404, detail="该结果未保存此回放流程。")
        stages = {**record(chart.get("stages")), **record(replay.get("stages"))}
        return {
            "replay": replay,
            "nodes": [{"stage": stage, "available": record(value).get("available", True), "data": value}
                      for stage, value in stages.items()],
            "dimensions": chart.get("dimensions", {}),
        }

    return router
