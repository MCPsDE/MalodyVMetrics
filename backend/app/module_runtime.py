from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

from backend.app.adapters.malody import (
    extract_mc_chart_bytes,
    parse_mc_chart,
    parse_mc_chart_archive,
)
from backend.app.adapters.osu import parse_osr, parse_osu_chart
from backend.app.modules import BUILTIN_MODULES, MODULE_IO_TYPES, ModuleRegistry
from backend.formats import parse_replay_dict


PARSER_STAGES = frozenset({"replay_parser", "chart_parser"})
PARSER_CACHE_FORMAT_VERSION = "parser-canonical-1"
_HASH_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_FILE_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_FILE_CONTENT_SHA256_VERIFIED = object()
_SOURCE_BY_FORMAT = {
    "mrv": "malody",
    "mr": "malody",
    "osr": "osu",
    "mc": "malody",
    "mc_": "malody",
    "osu": "osu",
}
_BUILTIN_PARSER_FILES = {
    "auto-replay-parser": ("app/adapters/osu.py", "formats.py"),
    "auto-chart-parser": ("app/adapters/malody.py", "app/adapters/osu.py"),
    "malody-mrv": ("formats.py",),
    "legacy-mr": ("formats.py",),
    "osu-osr": ("app/adapters/osu.py",),
    "malody-mc": ("app/adapters/malody.py", "app/adapters/osu.py"),
    "osu-osu": ("app/adapters/osu.py",),
}


def _json_hash(value: Any) -> str:
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError("解析模块数据必须是有限、可序列化的 JSON。") from error
    return hashlib.sha256(encoded).hexdigest()


def _validate_json_serializable(value: Any) -> None:
    try:
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise ValueError("解析模块数据必须是有限、可序列化的 JSON。") from error


def _validate_parameters(schema: Any, supplied: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        schema = {}
    if supplied is None:
        supplied = {}
    if not isinstance(supplied, dict):
        raise ValueError("解析模块参数必须是对象。")
    unknown = set(supplied) - set(schema)
    if unknown:
        raise ValueError(f"解析模块包含未声明参数：{', '.join(sorted(unknown))}")

    values: dict[str, Any] = {}
    for name, raw_spec in schema.items():
        if not isinstance(name, str) or not name:
            raise ValueError("解析模块参数名称无效。")
        spec = raw_spec if isinstance(raw_spec, dict) else {"default": raw_spec}
        value = supplied.get(name, spec.get("default"))
        if value is None:
            continue
        parameter_type = str(spec.get("type", "string")).casefold()
        if parameter_type in {"number", "integer"}:
            if isinstance(value, bool):
                raise ValueError(f"模块参数 {name} 必须是数值。")
            try:
                numeric = float(value)
            except (TypeError, ValueError) as error:
                raise ValueError(f"模块参数 {name} 必须是数值。") from error
            if not math.isfinite(numeric):
                raise ValueError(f"模块参数 {name} 必须是有限数值。")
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
            if (
                not isinstance(options, list)
                or not any(type(value) is type(option) and value == option for option in options)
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
        values[name] = value
    return values


def _builtin_source_fingerprint(module_id: str) -> str:
    source_root = Path(__file__).resolve().parents[1]
    paths = [Path(__file__).resolve()]
    paths.extend(source_root / relative for relative in _BUILTIN_PARSER_FILES[module_id])
    digest = hashlib.sha256()
    for path in sorted(set(paths), key=lambda item: item.as_posix()):
        digest.update(path.relative_to(source_root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as source:
            while block := source.read(1024 * 1024):
                digest.update(block)
        digest.update(b"\0")
    return digest.hexdigest()


def _module_manifest_fingerprint(module: dict[str, Any]) -> str:
    input_type, output_type = MODULE_IO_TYPES[module["stage"]]
    return _json_hash({
        "id": module["id"],
        "stage": module["stage"],
        "version": module["version"],
        "input_type": module.get("input_type", input_type),
        "output_type": module.get("output_type", output_type),
        "language": module["language"],
        "description": module["description"],
        "parameters": module.get("parameters", {}),
    })


def _expected_source(stage: str, file_format: str) -> str:
    source = _SOURCE_BY_FORMAT.get(file_format)
    supported = (
        {"mrv", "mr", "osr"}
        if stage == "replay_parser"
        else {"mc", "mc_", "osu"}
    )
    if file_format not in supported or source is None:
        raise ValueError(f"{stage} 不支持 .{file_format or 'unknown'} 格式。")
    return source


def _prepare_payload(
    stage: str,
    payload: Any,
    parameters: dict[str, Any],
    *,
    builtin: bool = False,
    content_sha256_verified: bool = False,
) -> tuple[dict[str, Any], bytes | None]:
    if not isinstance(payload, dict):
        raise ValueError("解析模块输入必须是对象。")
    required = {"path", "format", "file_sha256", "source"}
    if not builtin:
        required.add("content_base64")
    missing = required - payload.keys()
    if missing:
        raise ValueError(f"解析模块输入缺少字段：{', '.join(sorted(missing))}")
    path_value = payload.get("path")
    if not isinstance(path_value, str) or not path_value.strip():
        raise ValueError("解析模块输入 path 必须是非空路径。")
    file_format = payload.get("format")
    if not isinstance(file_format, str):
        raise ValueError("解析模块输入 format 必须是文本。")
    file_format = file_format.casefold().lstrip(".")
    if Path(path_value).suffix.casefold().lstrip(".") != file_format:
        raise ValueError("解析模块输入 format 与 path 后缀不一致。")
    expected_source = _expected_source(stage, file_format)
    if payload.get("source") != expected_source:
        raise ValueError("解析模块输入 source 与文件后缀不一致。")
    file_sha256 = payload.get("file_sha256")
    if not isinstance(file_sha256, str) or not _FILE_HASH_PATTERN.fullmatch(file_sha256):
        raise ValueError("解析模块输入 file_sha256 格式无效。")
    content: bytes | None = None
    content_base64 = payload.get("content_base64")
    verify_payload_content = not builtin or "content_base64" in payload
    if verify_payload_content:
        if not isinstance(content_base64, str):
            raise ValueError("解析模块输入 content_base64 必须是文本。")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("解析模块输入 content_base64 无效。") from error
        if not content_sha256_verified and hashlib.sha256(content).hexdigest() != file_sha256:
            raise ValueError("解析模块输入 file_sha256 与内容不匹配。")
    prepared = {
        **payload,
        "format": file_format,
        "file_sha256": file_sha256,
        "source": expected_source,
        "parameters": parameters,
    }
    if not builtin:
        prepared["content_base64"] = content_base64
    return prepared, content


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是有限数值。")
    try:
        normalized = float(value)
    except OverflowError as error:
        raise ValueError(f"{label} 必须是有限数值。") from error
    if not math.isfinite(normalized):
        raise ValueError(f"{label} 必须是有限数值。")
    return normalized


def _osu_replay_chart_hash(content: bytes) -> str:
    offset = 5
    if len(content) <= offset:
        raise ValueError(".osr 文件头缺少谱面 MD5。")
    marker = content[offset]
    offset += 1
    if marker == 0:
        value = ""
    elif marker == 0x0B:
        length = 0
        for index in range(5):
            if offset >= len(content):
                raise ValueError(".osr 文件头中的谱面 MD5 字符串长度无效。")
            byte = content[offset]
            offset += 1
            length |= (byte & 0x7F) << (index * 7)
            if byte & 0x80 == 0:
                break
        else:
            raise ValueError(".osr 文件头中的谱面 MD5 字符串长度无效。")
        end = offset + length
        if end > len(content):
            raise ValueError(".osr 文件头中的谱面 MD5 字符串不完整。")
        try:
            value = content[offset:end].decode("ascii")
        except UnicodeDecodeError as error:
            raise ValueError(".osr 文件头中的谱面 MD5 不是 ASCII 文本。") from error
    else:
        raise ValueError(".osr 文件头中的谱面 MD5 字符串标记无效。")
    if not _HASH_PATTERN.fullmatch(value.casefold()):
        raise ValueError(".osr 文件头中的谱面 MD5 格式无效。")
    return value.casefold()


def _validate_chart_result(
    result: Any,
    payload: Mapping[str, Any],
    content: bytes | None,
    *,
    validate_json: bool = True,
) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise ValueError("chart_parser 必须返回对象。")
    required = {
        "source",
        "chart_hash",
        "mode",
        "key_count",
        "notes",
        "timing_points",
        "overall_difficulty",
        "osu_text",
        "classifier_origin_ms",
    }
    missing = required - result.keys()
    if missing:
        raise ValueError(f"chart_parser 返回缺少字段：{', '.join(sorted(missing))}")
    expected_source = payload["source"]
    expected_mode = 0 if expected_source == "malody" else 3
    if result.get("source") != expected_source:
        raise ValueError("chart_parser 返回 source 与文件后缀不一致。")
    if (
        isinstance(result.get("mode"), bool)
        or not isinstance(result.get("mode"), int)
        or result.get("mode") != expected_mode
    ):
        raise ValueError("chart_parser 只允许匹配来源的 4K Key/mania 模式。")
    if (
        isinstance(result.get("key_count"), bool)
        or not isinstance(result.get("key_count"), int)
        or result.get("key_count") != 4
    ):
        raise ValueError("chart_parser 必须返回 4K key_count。")
    chart_hash = result.get("chart_hash")
    if not isinstance(chart_hash, str) or not _HASH_PATTERN.fullmatch(chart_hash.casefold()):
        raise ValueError("chart_parser 返回的 chart_hash 必须是 MD5。")
    expected_chart_hash = chart_hash.casefold()
    if content is not None:
        chart_content = extract_mc_chart_bytes(content, payload.get("path", "<chart>")) \
            if payload.get("format") == "mc_" else content
        expected_chart_hash = hashlib.md5(chart_content).hexdigest()
        if chart_hash.casefold() != expected_chart_hash:
            raise ValueError("chart_parser 返回的 chart_hash 与谱面文件 MD5 不匹配。")

    notes = result.get("notes")
    if not isinstance(notes, list) or not notes:
        raise ValueError("chart_parser 必须返回非空 notes 列表。")
    normalized_notes: list[dict[str, Any]] = []
    note_ids: set[str] = set()
    for index, raw_note in enumerate(notes):
        if not isinstance(raw_note, dict):
            raise ValueError(f"chart_parser notes[{index}] 必须是对象。")
        note_id = raw_note.get("id")
        if not isinstance(note_id, str) or not note_id or note_id in note_ids:
            raise ValueError("chart_parser notes 的 id 必须是非空且唯一的文本。")
        note_ids.add(note_id)
        lane = raw_note.get("lane")
        if isinstance(lane, bool) or not isinstance(lane, int) or not 0 <= lane < 4:
            raise ValueError(f"chart_parser notes[{index}] lane 必须在 0 到 3 之间。")
        start_ms = _finite_number(raw_note.get("start_ms"), f"notes[{index}].start_ms")
        end_ms = _finite_number(raw_note.get("end_ms"), f"notes[{index}].end_ms")
        if end_ms < start_ms:
            raise ValueError(f"chart_parser notes[{index}] end_ms 早于 start_ms。")
        kind = raw_note.get("kind", "hold" if end_ms > start_ms else "tap")
        if not isinstance(kind, str) or kind not in {"tap", "hold"}:
            raise ValueError(f"chart_parser notes[{index}] kind 必须是 tap 或 hold。")
        if (kind == "hold") != (end_ms > start_ms):
            raise ValueError(f"chart_parser notes[{index}] kind 与时间范围不一致。")
        normalized_notes.append({
            **raw_note,
            "id": note_id,
            "lane": lane,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "kind": kind,
        })

    timing_points = result.get("timing_points")
    if not isinstance(timing_points, list) or not timing_points:
        raise ValueError("chart_parser 必须返回非空 timing_points 列表。")
    normalized_timing_points = []
    for index, point in enumerate(timing_points):
        if not isinstance(point, dict):
            raise ValueError(f"timing_points[{index}] 必须是对象。")
        offset_ms = _finite_number(point.get("offset_ms"), f"timing_points[{index}].offset_ms")
        bpm = _finite_number(point.get("bpm"), f"timing_points[{index}].bpm")
        if bpm <= 0:
            raise ValueError(f"timing_points[{index}].bpm 必须大于零。")
        normalized_timing_points.append({**point, "offset_ms": offset_ms, "bpm": bpm})

    overall_difficulty = _finite_number(result.get("overall_difficulty"), "overall_difficulty")
    classifier_origin_ms = _finite_number(
        result.get("classifier_origin_ms"),
        "classifier_origin_ms",
    )
    osu_text = result.get("osu_text")
    if not isinstance(osu_text, str) or not osu_text:
        raise ValueError("chart_parser 必须返回非空 osu_text。")
    if "raw_text" in result and not isinstance(result["raw_text"], str):
        raise ValueError("chart_parser raw_text 必须是文本。")

    normalized = {
        **result,
        "source": expected_source,
        "format": payload["format"],
        "mode": expected_mode,
        "key_count": 4,
        "chart_hash": expected_chart_hash,
        "notes": normalized_notes,
        "timing_points": normalized_timing_points,
        "overall_difficulty": overall_difficulty,
        "osu_text": osu_text,
        "classifier_origin_ms": classifier_origin_ms,
        "path": str(Path(payload["path"]).resolve()),
        "file_fingerprint": payload["file_sha256"],
    }
    if validate_json:
        _validate_json_serializable(normalized)
    return normalized


def _validate_replay_result(
    result: Any,
    payload: Mapping[str, Any],
    content: bytes | None,
    *,
    validate_json: bool = True,
) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise ValueError("replay_parser 必须返回对象。")
    required = {
        "source",
        "format",
        "chart_hash",
        "player_name",
        "user_id",
        "mode",
        "mods",
    }
    missing = required - result.keys()
    if missing:
        raise ValueError(f"replay_parser 返回缺少字段：{', '.join(sorted(missing))}")
    expected_source = payload["source"]
    file_format = payload["format"]
    if result.get("source") != expected_source:
        raise ValueError("replay_parser 返回 source 与文件后缀不一致。")
    if not isinstance(result.get("format"), str) or result["format"].casefold().lstrip(".") != file_format:
        raise ValueError("replay_parser 返回 format 与文件后缀不一致。")
    chart_hash = result.get("chart_hash")
    if not isinstance(chart_hash, str) or not _HASH_PATTERN.fullmatch(chart_hash.casefold()):
        raise ValueError("replay_parser 返回的 chart_hash 必须是 MD5。")
    if expected_source == "osu" and content is not None:
        if not content or content[0] != 3:
            raise ValueError(".osr 文件头 mode 必须为 3。")
        embedded_chart_hash = _osu_replay_chart_hash(content)
        if chart_hash.casefold() != embedded_chart_hash:
            raise ValueError("replay_parser 返回的 chart_hash 与 .osr 文件头中的谱面 MD5 不匹配。")
    player_name = result.get("player_name")
    if player_name is not None and not isinstance(player_name, str):
        raise ValueError("replay_parser player_name 必须是文本或 null。")
    user_id = result.get("user_id")
    if user_id is not None and (
        isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 0
    ):
        raise ValueError("replay_parser user_id 必须是非负整数或 null。")
    mode = result.get("mode")
    if mode is not None and (isinstance(mode, bool) or not isinstance(mode, int)):
        raise ValueError("replay_parser mode 必须是整数或 null。")
    mods = result.get("mods")
    if expected_source == "malody":
        if mods is not None and (
            not isinstance(mods, list) or any(not isinstance(mod, str) for mod in mods)
        ):
            raise ValueError("Malody replay_parser mods 必须是文本列表或 null。")
    elif isinstance(mods, bool) or not isinstance(mods, int) or mods < 0:
        raise ValueError("osu! replay_parser mods 必须是非负整数。")
    if expected_source == "osu" and mode != 3:
        raise ValueError("osu! replay_parser mode 必须为 3。")
    records = result.get("records")
    if records is not None and not isinstance(records, list):
        raise ValueError("replay_parser records 必须是列表或 null。")
    normalized = {
        **result,
        "source": expected_source,
        "format": file_format,
        "chart_hash": chart_hash.casefold(),
        "path": str(Path(payload["path"]).resolve()),
        "file_fingerprint": payload["file_sha256"],
    }
    if validate_json:
        _validate_json_serializable(normalized)
    return normalized


def _builtin_runner(module_id: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def parse_replay_for_path(payload: dict[str, Any]) -> dict[str, Any]:
        parsed = parse_replay_dict(Path(payload["path"]))
        parsed["source"] = "malody"
        return parsed

    def run(payload: dict[str, Any]) -> dict[str, Any]:
        file_format = payload["format"]
        path = Path(payload["path"])
        if module_id == "auto-replay-parser":
            if file_format == "osr":
                parsed = parse_osr(path, include_file_fingerprint=False)
            else:
                parsed = parse_replay_for_path(payload)
            parsed.setdefault("user_id", None)
            return parsed
        if module_id == "auto-chart-parser":
            if file_format in {"mc", "mc_"}:
                if file_format == "mc_":
                    return parse_mc_chart_archive(path, include_file_fingerprint=False)
                return parse_mc_chart(path, include_file_fingerprint=False)
            return parse_osu_chart(path, include_file_fingerprint=False)
        exact_formats = {
            "malody-mrv": {"mrv"},
            "legacy-mr": {"mr"},
            "osu-osr": {"osr"},
            "malody-mc": {"mc", "mc_"},
            "osu-osu": {"osu"},
        }
        if file_format not in exact_formats[module_id]:
            raise ValueError(f"内置模块 {module_id} 不支持 .{file_format}。")
        if module_id == "osu-osr":
            parsed = parse_osr(path, include_file_fingerprint=False)
            parsed.setdefault("user_id", None)
            return parsed
        if module_id == "malody-mc":
            if file_format == "mc_":
                return parse_mc_chart_archive(path, include_file_fingerprint=False)
            return parse_mc_chart(path, include_file_fingerprint=False)
        if module_id == "osu-osu":
            return parse_osu_chart(path, include_file_fingerprint=False)
        return parse_replay_for_path(payload)

    return run


def resolve_stage_module(
    registry: ModuleRegistry,
    trusted: dict[str, Any],
    node_worker: Any,
    stage: str,
    selected_id: str,
    params: Any,
) -> dict[str, Any]:
    if stage not in PARSER_STAGES:
        raise ValueError(f"不支持的 parser 阶段：{stage}")
    if not isinstance(selected_id, str) or not selected_id:
        raise ValueError(f"{stage} 必须选择模块。")
    trusted_records = trusted if isinstance(trusted, dict) else {}
    builtin_definitions = {
        item["id"]: item
        for item in BUILTIN_MODULES
        if item.get("stage") == stage
    }
    definition = builtin_definitions.get(selected_id)
    custom_candidate = None
    loaded_plugin: Any = None
    if definition is not None:
        if selected_id not in _BUILTIN_PARSER_FILES:
            raise ValueError(f"内置解析模块没有可执行适配器：{selected_id}")
        if selected_id not in {"auto-replay-parser", "auto-chart-parser"} and not definition.get("enabled"):
            raise ValueError(f"内置解析模块不可用：{selected_id}")
        parameters = _validate_parameters(definition.get("parameters", {}), params)
        source_fingerprint = _builtin_source_fingerprint(selected_id)
        manifest_fingerprint = _module_manifest_fingerprint(definition)
        language = definition.get("language", "Python")
        builtin = True
    else:
        candidates = {
            candidate["id"]: candidate
            for candidate in registry.list_candidates(trusted_records)
        }
        custom_candidate = candidates.get(selected_id)
        if custom_candidate is None:
            raise KeyError(selected_id)
        if custom_candidate.get("stage") != stage:
            raise ValueError(f"模块 {selected_id} 不属于 {stage} 阶段。")
        if not custom_candidate.get("trusted"):
            raise PermissionError(f"自定义解析模块尚未信任：{selected_id}")
        if not custom_candidate.get("loadable"):
            raise ValueError(custom_candidate.get("load_error") or f"模块无法加载：{selected_id}")
        parameters = _validate_parameters(custom_candidate.get("parameters", {}), params)
        loaded_plugin = registry.load_module(selected_id, trusted_records)
        source_fingerprint = str(custom_candidate["source_sha256"])
        manifest_fingerprint = str(custom_candidate["manifest_sha256"])
        language = str(custom_candidate.get("language", ""))
        builtin = False

    identity = {
        "id": selected_id,
        "stage": stage,
        "version": str(
            definition.get("version", "unknown")
            if definition is not None
            else custom_candidate.get("version", "unknown")
        ),
        "source_sha256": source_fingerprint,
        "manifest_sha256": manifest_fingerprint,
        "input_type": (
            definition.get("input_type", MODULE_IO_TYPES[stage][0])
            if definition is not None
            else custom_candidate["input_type"]
        ),
        "output_type": (
            definition.get("output_type", MODULE_IO_TYPES[stage][1])
            if definition is not None
            else custom_candidate["output_type"]
        ),
        "parameters": parameters,
    }
    module_fingerprint = _json_hash(identity)
    if builtin:
        parser_runner = _builtin_runner(selected_id)
    elif language.casefold() in {"javascript", "js"}:
        if node_worker is None:
            raise ValueError(f"JavaScript 解析模块 {selected_id} 需要 node_worker。")
        if not isinstance(loaded_plugin, dict) or not loaded_plugin.get("entrypoint_path"):
            raise ValueError(f"JavaScript 模块 {selected_id} 没有安全的入口路径。")
        entrypoint = str(loaded_plugin["entrypoint_path"])

        def parser_runner(payload: dict[str, Any]) -> Any:
            return node_worker.request_custom_module(
                entrypoint,
                payload,
                module_fingerprint,
            )
    else:
        parser_runner = getattr(loaded_plugin, "run", None)
        if not callable(parser_runner):
            raise ValueError(f"自定义模块 {selected_id} 必须提供 run(payload) 函数。")

    def run(
        payload: dict[str, Any],
        *,
        _verified_content_token: object | None = None,
    ) -> dict[str, Any]:
        prepared, content = _prepare_payload(
            stage,
            payload,
            parameters,
            builtin=builtin,
            content_sha256_verified=(
                _verified_content_token is _FILE_CONTENT_SHA256_VERIFIED
            ),
        )
        validation_context = MappingProxyType({
            key: prepared[key]
            for key in ("source", "format", "path", "file_sha256")
        })
        if not builtin:
            try:
                result = parser_runner(prepared)
            except Exception as error:
                raise ValueError(f"自定义解析模块 {selected_id} 执行失败：{error}") from error
        else:
            result = parser_runner(prepared)
        if stage == "chart_parser":
            return _validate_chart_result(
                result,
                validation_context,
                content,
                validate_json=not builtin,
            )
        return _validate_replay_result(
            result,
            validation_context,
            content,
            validate_json=not builtin,
        )

    snapshot = {
        "id": selected_id,
        "stage": stage,
        "builtin": builtin,
        "identity": identity,
        "fingerprint": module_fingerprint,
    }
    return {
        "id": selected_id,
        "identity": identity,
        "run": run,
        "builtin": builtin,
        "snapshot": snapshot,
    }


def execute_chart_parser(
    module: dict[str, Any],
    payload: dict[str, Any],
    *,
    _verified_content_token: object | None = None,
) -> dict[str, Any]:
    identity = module.get("identity") if isinstance(module, dict) else None
    if not isinstance(identity, dict) or identity.get("stage") != "chart_parser":
        raise ValueError("execute_chart_parser 需要已解析的 chart_parser 模块。")
    runner = module.get("run")
    if not callable(runner):
        raise ValueError("chart_parser 模块缺少 run(payload)。")
    return runner(payload, _verified_content_token=_verified_content_token)


def execute_replay_parser(
    module: dict[str, Any],
    payload: dict[str, Any],
    *,
    _verified_content_token: object | None = None,
) -> dict[str, Any]:
    identity = module.get("identity") if isinstance(module, dict) else None
    if not isinstance(identity, dict) or identity.get("stage") != "replay_parser":
        raise ValueError("execute_replay_parser 需要已解析的 replay_parser 模块。")
    runner = module.get("run")
    if not callable(runner):
        raise ValueError("replay_parser 模块缺少 run(payload)。")
    return runner(payload, _verified_content_token=_verified_content_token)


def parser_cache_key(module: dict[str, Any], payload: dict[str, Any]) -> str:
    identity = module.get("identity") if isinstance(module, dict) else None
    if not isinstance(identity, dict):
        raise ValueError("解析缓存需要有效的模块 identity。")
    file_sha256 = payload.get("file_sha256") if isinstance(payload, dict) else None
    if not isinstance(file_sha256, str) or not _FILE_HASH_PATTERN.fullmatch(file_sha256):
        raise ValueError("解析缓存需要有效的输入 file_sha256。")
    return _json_hash({
        "cache_format": PARSER_CACHE_FORMAT_VERSION,
        "stage": identity.get("stage"),
        "identity": identity,
        "format": payload.get("format"),
        "source": payload.get("source"),
        "input_content_sha256": file_sha256,
    })
