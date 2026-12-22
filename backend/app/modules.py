from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any


ALGORITHM_PROTOCOL_VERSION = "MVM-ABILITY-1.0.0"


BUILTIN_MODULES: list[dict[str, Any]] = [
    {
        "id": "auto-replay-parser",
        "name": "自动回放解析器",
        "stage": "replay_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "按 .mrv/.mr/.osr 后缀分派现有解析器；旧 .mr 回放仍不具备分析资格。",
        "enabled": True,
        "trusted": True,
        "parameters": {},
    },
    {
        "id": "auto-chart-parser",
        "name": "自动谱面解析器",
        "stage": "chart_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "按 .mc/.mc_/.osu 后缀分派现有 4K 谱面解析器并规范化输出。",
        "enabled": True,
        "trusted": True,
        "parameters": {},
    },
    {
        "id": "malody-mrv",
        "name": "MalodyV Replay Parser",
        "stage": "replay_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "解析新版 .mrv 回放并验证逐 note 对齐。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "legacy-mr",
        "name": "Legacy .mr Parser",
        "stage": "replay_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "解析旧版 .mr；玩家归属与判定条件须确认。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "osu-osr",
        "name": "osu! Replay Parser",
        "stage": "replay_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "导入 osu!mania 4K .osr 回放。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "malody-mc",
        "name": "Malody .mc Chart Parser",
        "stage": "chart_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "读取 4K Key 模式谱面并生成规范化时间轴。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "osu-osu",
        "name": "osu!mania .osu Chart Parser",
        "stage": "chart_parser",
        "version": "1.0.0",
        "language": "Python",
        "description": "读取 Mode=3、CircleSize=4 谱面。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "replay-alignment",
        "name": "Malody / osu! 回放对齐器",
        "stage": "alignment",
        "version": "2.1.0",
        "language": "Python",
        "description": "按来源调用已验证的逐 note 对齐实现。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "note-gap-segmenter",
        "name": "空白区间切段器",
        "stage": "segmenter",
        "version": "1.0.0",
        "language": "Python",
        "description": "按无 note 空档切分分类区间并保留首尾空白与片段内 note 顺序。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "difficulty-rank-truncate",
        "name": "难度排序预算截断",
        "stage": "selector",
        "version": "1.0.0",
        "language": "Python",
        "description": "ACC 筛选后按难度从高到低选择完整片段，最后片段允许超出时长预算。",
        "enabled": True,
        "trusted": True,
        "parameters": {},
    },
    {
        "id": "rework-pattern",
        "name": "4K 原始区间分类器",
        "stage": "classifier",
        "version": "external-source",
        "language": "JavaScript",
        "description": "调用授权算法源，返回未聚类、未裁剪的分类时间区间。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "fixed-density",
        "name": "Nick2357111 Fixed Density",
        "stage": "difficulty",
        "version": "external-source",
        "language": "JavaScript",
        "description": "通过只读 Node worker 计算连续 RC 与 LN 难度。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "baka-lower",
        "name": "小写 baka 二次曲线",
        "stage": "rc_accuracy",
        "version": "1.0.0",
        "language": "Python",
        "description": "使用 1 − (|Δ| / M)²，严禁切换为大写 Student-t 版本。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "baka-e-lower",
        "name": "小写 baka-e 二次曲线",
        "stage": "ln_accuracy",
        "version": "1.0.0",
        "language": "Python",
        "description": "使用小写 baka-e，纳入 hold 尾判，尾判窗口为 1.5M。",
        "enabled": True,
        "trusted": True,
    },
    {
        "id": "weighted-mean",
        "name": "片段加权均值",
        "stage": "fusion",
        "version": "1.1.0",
        "language": "Python",
        "description": "先按难度 + |难度| × (ACC / 95% − 1) 融合片段，再按时长或可评分 note 数加权；ACC=95% 时等于难度。",
        "enabled": True,
        "trusted": True,
        "parameters": {
            "weight_by": {"type": "choice", "values": ["duration", "notes"], "default": "duration"},
        },
    },
    {
        "id": "recompute-joined",
        "name": "拼接后重算",
        "stage": "fusion",
        "version": "1.1.0",
        "language": "Python",
        "description": "保留片段内时间结构与空白，拼接后重算难度和 ACC，并以 ACC=95% 为难度锚点。",
        "enabled": True,
        "trusted": True,
    },
]

MODULE_IO_TYPES: dict[str, tuple[str, str]] = {
    "replay_parser": ("ReplayFilePayload", "CanonicalReplay"),
    "chart_parser": ("ChartFilePayload", "CanonicalChart"),
    "alignment": ("ChartReplayPair", "PerNoteAlignment"),
    "classifier": ("CanonicalChart", "RawPatternIntervals"),
    "segmenter": ("PatternNoteInterval", "OrderedFragments"),
    "difficulty": ("FragmentNotes", "RcLnDifficulty"),
    "rc_accuracy": ("RcAlignmentObservations", "AccuracyFraction"),
    "ln_accuracy": ("LnAlignmentObservations", "AccuracyFraction"),
    "selector": ("CandidateFragments", "SelectedFragmentIds"),
    "fusion": ("SelectedFragments", "CompositeScore"),
}

_MODULE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SUPPORTED_CUSTOM_STAGES = frozenset({
    "replay_parser",
    "chart_parser",
    "alignment",
    "segmenter",
    "selector",
    "classifier",
    "difficulty",
    "rc_accuracy",
    "ln_accuracy",
    "fusion",
})


@lru_cache(maxsize=128)
def _cached_file_fingerprint(
    path_text: str,
    size: int,
    modified_ns: int,
    changed_ns: int,
) -> str:
    digest = hashlib.sha256()
    with Path(path_text).open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


@lru_cache(maxsize=512)
def _cached_module_fingerprint(serialized_module: str) -> str:
    return hashlib.sha256(serialized_module.encode("utf-8")).hexdigest()


def _file_fingerprint(path: Path) -> str:
    resolved_path = path.resolve()
    file_stat = resolved_path.stat()
    return _cached_file_fingerprint(
        str(resolved_path),
        file_stat.st_size,
        file_stat.st_mtime_ns,
        file_stat.st_ctime_ns,
    )


def module_fingerprint(module: dict[str, Any], module_path: Path | None = None) -> str:
    record = dict(module)
    if module_path is not None and module_path.is_file():
        record["implementation_file_sha256"] = _file_fingerprint(module_path)
    serialized_module = json.dumps(
        record,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return _cached_module_fingerprint(serialized_module)


def _manifest_parameters_error(parameters: Any) -> str | None:
    if not isinstance(parameters, dict):
        return "manifest parameters 必须是对象。"
    for name, raw_definition in parameters.items():
        if not isinstance(name, str) or not name:
            return "manifest 参数名称必须是非空文本。"
        definition = raw_definition if isinstance(raw_definition, dict) else {"default": raw_definition}
        parameter_type = str(definition.get("type", "string")).casefold()
        if parameter_type not in {"number", "integer", "boolean", "choice", "string"}:
            return f"参数 {name} 使用未知类型 {parameter_type}。"
        minimum = maximum = None
        if parameter_type in {"number", "integer"}:
            try:
                minimum = float(definition["min"]) if definition.get("min") is not None else None
                maximum = float(definition["max"]) if definition.get("max") is not None else None
            except (TypeError, ValueError):
                return f"参数 {name} 的数值范围无效。"
            if (
                (minimum is not None and not math.isfinite(minimum))
                or (maximum is not None and not math.isfinite(maximum))
                or (minimum is not None and maximum is not None and minimum > maximum)
            ):
                return f"参数 {name} 的数值范围无效。"
        elif parameter_type == "choice":
            options = definition.get("values")
            if not isinstance(options, list) or not options:
                return f"参数 {name} 必须声明非空 values。"
            if any(
                option is None or isinstance(option, (dict, list))
                for option in options
            ):
                return f"参数 {name} 的 choice values 只能是文本、数值或布尔值。"
            option_keys = [(type(option).__name__, repr(option)) for option in options]
            if len(option_keys) != len(set(option_keys)):
                return f"参数 {name} 的 choice values 不得重复。"
        elif parameter_type == "string":
            maximum_length = definition.get("max_length", 4096)
            if (
                isinstance(maximum_length, bool)
                or not isinstance(maximum_length, int)
                or maximum_length < 0
            ):
                return f"参数 {name} 的最大长度无效。"
        default = definition.get("default")
        if default is None:
            continue
        if parameter_type in {"number", "integer"}:
            if isinstance(default, bool):
                return f"参数 {name} 的默认值必须为数值。"
            try:
                numeric = float(default)
            except (TypeError, ValueError):
                return f"参数 {name} 的数值默认值无效。"
            if (
                not math.isfinite(numeric)
                or (parameter_type == "integer" and not numeric.is_integer())
                or (minimum is not None and numeric < minimum)
                or (maximum is not None and numeric > maximum)
            ):
                return f"参数 {name} 的数值默认值无效。"
        elif parameter_type == "boolean" and not isinstance(default, bool):
            return f"参数 {name} 的布尔默认值必须是布尔类型。"
        elif parameter_type == "choice":
            options = definition.get("values")
            if not any(type(default) is type(option) and default == option for option in options):
                return f"参数 {name} 的默认值必须属于 values。"
        elif parameter_type == "string":
            maximum_length = definition.get("max_length", 4096)
            if (
                not isinstance(default, str)
                or len(default) > maximum_length
            ):
                return f"参数 {name} 的文本默认值超出最大长度。"
    return None


class ModuleSecurityError(ValueError):
    pass


class ModuleRegistry:
    def __init__(self, modules_dir: Path | None = None) -> None:
        default_modules_dir = Path(__file__).resolve().parents[1] / "modules"
        self.modules_dir = Path(os.path.abspath(modules_dir or default_modules_dir))
        self._loaded_modules: dict[str, tuple[str, str, Any]] = {}
        self._load_lock = threading.RLock()

    @staticmethod
    def _is_within(path: Path, directory: Path) -> bool:
        try:
            path.relative_to(directory)
            return True
        except ValueError:
            return False

    def _source_fingerprint(self, module_dir: Path) -> str:
        digest = hashlib.sha256()
        for current, directories, filenames in os.walk(module_dir, followlinks=False):
            current_path = Path(current)
            directories[:] = sorted(
                name for name in directories
                if name != "__pycache__"
            )
            for name in directories + filenames:
                candidate = current_path / name
                if candidate.is_symlink():
                    raise ModuleSecurityError("模块目录不能包含符号链接。")
            for filename in sorted(filenames):
                if filename.endswith((".pyc", ".pyo")):
                    continue
                file_path = current_path / filename
                resolved_file = file_path.resolve(strict=True)
                if not self._is_within(resolved_file, module_dir):
                    raise ModuleSecurityError("模块文件必须位于模块目录内。")
                relative_path = file_path.relative_to(module_dir).as_posix().encode("utf-8")
                digest.update(relative_path)
                digest.update(b"\0")
                digest.update(_file_fingerprint(resolved_file).encode("ascii"))
                digest.update(b"\0")
        return digest.hexdigest()

    def _discover_custom_modules(self) -> list[dict[str, Any]]:
        is_junction = getattr(self.modules_dir, "is_junction", lambda: False)
        if self.modules_dir.is_symlink() or is_junction():
            return []
        try:
            root = self.modules_dir.resolve(strict=True)
        except OSError:
            return []
        if not root.is_dir():
            return []

        known_ids = {module["id"] for module in BUILTIN_MODULES}
        modules: list[dict[str, Any]] = []
        for candidate_dir in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
            try:
                module_dir = candidate_dir.resolve(strict=True)
                if not candidate_dir.is_dir() or not self._is_within(module_dir, root):
                    continue
                if len(module_dir.relative_to(root).parts) != 1:
                    continue
                manifest_path = (candidate_dir / "manifest.json").resolve(strict=True)
                if not self._is_within(manifest_path, module_dir) or not manifest_path.is_file():
                    continue
                manifest_bytes = manifest_path.read_bytes()
                manifest = json.loads(manifest_bytes.decode("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
                continue
            if not isinstance(manifest, dict):
                continue
            module_id = manifest.get("id")
            stage = manifest.get("stage")
            if (
                not isinstance(module_id, str)
                or not _MODULE_ID_PATTERN.fullmatch(module_id)
                or module_id in known_ids
                or not isinstance(stage, str)
                or not stage.strip()
            ):
                continue

            stage = stage.strip()
            contract = MODULE_IO_TYPES.get(stage)
            version = manifest.get("version")
            input_type = manifest.get("input_type")
            output_type = manifest.get("output_type")
            parameters = manifest.get("parameters", {})
            entrypoint_name = manifest.get("entrypoint")
            entrypoint_path: Path | None = None
            load_error: str | None = None
            language = str(manifest.get("language", "")).casefold()
            if stage not in SUPPORTED_CUSTOM_STAGES:
                load_error = "此阶段尚未开放自定义模块。"
            elif not isinstance(version, str) or not version.strip():
                load_error = "manifest 缺少非空 version。"
            elif contract is None:
                load_error = "manifest 阶段没有已定义的输入/输出类型合同。"
            elif (
                not isinstance(input_type, str)
                or not isinstance(output_type, str)
                or input_type != contract[0]
                or output_type != contract[1]
            ):
                load_error = (
                    f"manifest 的 input_type/output_type 必须符合 {stage} 合同："
                    f"{contract[0]} → {contract[1]}。"
                )
            elif parameter_error := _manifest_parameters_error(parameters):
                load_error = parameter_error
            elif language not in {"python", "javascript", "js"}:
                load_error = "自定义模块语言只支持 Python 或 JavaScript。"
            elif not isinstance(entrypoint_name, str) or not entrypoint_name.strip():
                load_error = "manifest 缺少模块入口 entrypoint。"
            else:
                relative_entrypoint = Path(entrypoint_name)
                expected_suffix = ".py" if language == "python" else ".mjs"
                if relative_entrypoint.is_absolute() or ".." in relative_entrypoint.parts:
                    load_error = "entrypoint 必须是模块目录内的相对路径。"
                else:
                    try:
                        resolved_entrypoint = (module_dir / relative_entrypoint).resolve(strict=True)
                        if (
                            not self._is_within(resolved_entrypoint, module_dir)
                            or not resolved_entrypoint.is_file()
                            or resolved_entrypoint.suffix.casefold() != expected_suffix
                        ):
                            load_error = f"entrypoint 必须是模块目录内的 {expected_suffix} 文件。"
                        else:
                            entrypoint_path = resolved_entrypoint
                    except (OSError, RuntimeError):
                        load_error = "找不到有效的 Python entrypoint。"

            source_sha256: str | None = None
            try:
                source_sha256 = self._source_fingerprint(module_dir)
            except (OSError, ModuleSecurityError, RuntimeError):
                load_error = "模块源码路径不安全或无法读取。"
            entrypoint_sha256 = (
                _file_fingerprint(entrypoint_path)
                if entrypoint_path is not None and load_error is None
                else None
            )

            modules.append({
                "id": module_id,
                "name": str(manifest.get("name") or module_id),
                "stage": stage.strip(),
                "version": version if isinstance(version, str) else "unknown",
                "input_type": input_type if isinstance(input_type, str) else "",
                "output_type": output_type if isinstance(output_type, str) else "",
                "language": str(manifest.get("language") or "unknown"),
                "description": str(manifest.get("description") or ""),
                "parameters": parameters if isinstance(parameters, dict) else {},
                "module_dir": module_dir,
                "manifest_path": manifest_path,
                "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
                "source_sha256": source_sha256,
                "entrypoint_sha256": entrypoint_sha256,
                "entrypoint": entrypoint_name if isinstance(entrypoint_name, str) else "",
                "entrypoint_path": entrypoint_path,
                "load_error": load_error,
            })
            known_ids.add(module_id)
        return modules

    @staticmethod
    def _matches_trust(module: dict[str, Any], trust_record: Any) -> bool:
        return (
            isinstance(trust_record, dict)
            and module.get("source_sha256") is not None
            and module.get("load_error") is None
            and trust_record.get("manifest_sha256") == module.get("manifest_sha256")
            and trust_record.get("source_sha256") == module.get("source_sha256")
            and trust_record.get("entrypoint_sha256") == module.get("entrypoint_sha256")
            and trust_record.get("entrypoint") == module.get("entrypoint")
        )

    @staticmethod
    def _public_module(module: dict[str, Any], trusted: bool) -> dict[str, Any]:
        return {
            "id": module["id"],
            "name": module["name"],
            "stage": module["stage"],
            "version": module["version"],
            "input_type": module["input_type"],
            "output_type": module["output_type"],
            "language": module["language"],
            "description": module["description"],
            "parameters": module["parameters"],
            "enabled": trusted,
            "trusted": trusted,
            "requires_trust": not trusted,
        }

    def list_modules(self, trusted_records: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        trust = trusted_records if isinstance(trusted_records, dict) else {}
        modules = []
        for module in BUILTIN_MODULES:
            input_type, output_type = MODULE_IO_TYPES[module["stage"]]
            modules.append({
                **module,
                "input_type": input_type,
                "output_type": output_type,
            })
        for module in self._discover_custom_modules():
            if self._matches_trust(module, trust.get(module["id"])):
                modules.append(self._public_module(module, trusted=True))
        return modules

    def list_candidates(self, trusted_records: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        trust = trusted_records if isinstance(trusted_records, dict) else {}
        candidates = []
        for module in self._discover_custom_modules():
            trusted = self._matches_trust(module, trust.get(module["id"]))
            candidate = self._public_module(module, trusted=trusted)
            candidate["loadable"] = module["load_error"] is None
            candidate["load_error"] = module["load_error"]
            candidate["manifest_sha256"] = module["manifest_sha256"]
            candidate["source_sha256"] = module["source_sha256"]
            candidate["entrypoint"] = module["entrypoint"]
            candidates.append(candidate)
        return candidates

    def create_trust_record(self, module_id: str) -> dict[str, str]:
        module = next(
            (item for item in self._discover_custom_modules() if item["id"] == module_id),
            None,
        )
        if module is None:
            raise KeyError(module_id)
        if module["load_error"] is not None or module["source_sha256"] is None:
            raise ModuleSecurityError(module["load_error"] or "模块无法安全加载。")
        return {
            "manifest_sha256": module["manifest_sha256"],
            "source_sha256": module["source_sha256"],
            "entrypoint_sha256": module["entrypoint_sha256"],
            "entrypoint": module["entrypoint"],
        }

    def untrust_module(self, module_id: str) -> None:
        with self._load_lock:
            loaded = self._loaded_modules.pop(module_id, None)
            if loaded is not None:
                sys.modules.pop(loaded[1], None)

    def load_module(self, module_id: str, trusted_records: dict[str, Any]) -> Any:
        with self._load_lock:
            return self._load_module(module_id, trusted_records)

    def _load_module(self, module_id: str, trusted_records: dict[str, Any]) -> Any:
        module = next(
            (item for item in self._discover_custom_modules() if item["id"] == module_id),
            None,
        )
        if module is None:
            raise KeyError(module_id)
        if not self._matches_trust(module, trusted_records.get(module_id)):
            raise PermissionError("模块尚未信任，或自信任后源码已发生变化。")
        entrypoint = module["entrypoint_path"]
        if entrypoint is None:
            raise ModuleSecurityError("模块没有有效的 Python entrypoint。")
        module_dir = module["module_dir"]
        resolved_entrypoint = entrypoint.resolve(strict=True)
        if not self._is_within(resolved_entrypoint, module_dir):
            raise ModuleSecurityError("entrypoint 必须位于模块目录内。")
        source_bytes = resolved_entrypoint.read_bytes()
        if hashlib.sha256(source_bytes).hexdigest() != module["entrypoint_sha256"]:
            raise PermissionError("模块源码已变化，请重新信任后再加载。")
        if entrypoint.resolve(strict=True) != resolved_entrypoint:
            raise ModuleSecurityError("entrypoint 路径在加载期间发生变化。")

        fingerprint = f'{module["manifest_sha256"]}:{module["source_sha256"]}'
        if str(module["language"]).casefold() in {"javascript", "js"}:
            return {
                "language": "JavaScript",
                "entrypoint_path": str(resolved_entrypoint),
                "module_dir": str(module_dir),
                "source_sha256": module["source_sha256"],
                "manifest_sha256": module["manifest_sha256"],
            }
        loaded = self._loaded_modules.get(module_id)
        if loaded is not None and loaded[0] == fingerprint:
            return loaded[2]
        if loaded is not None:
            sys.modules.pop(loaded[1], None)

        safe_id = re.sub(r"[^A-Za-z0-9_]", "_", module_id)
        python_name = f"_malody_metrics_custom_{safe_id}_{module['source_sha256'][:16]}"
        spec = importlib.util.spec_from_file_location(python_name, entrypoint)
        if spec is None or spec.loader is None:
            raise ModuleSecurityError("无法创建自定义模块加载器。")
        loaded_module = importlib.util.module_from_spec(spec)
        sys.modules[python_name] = loaded_module
        try:
            code = compile(source_bytes, str(resolved_entrypoint), "exec")
            exec(code, loaded_module.__dict__)
        except Exception:
            sys.modules.pop(python_name, None)
            raise
        self._loaded_modules[module_id] = (fingerprint, python_name, loaded_module)
        return loaded_module
