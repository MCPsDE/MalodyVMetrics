from __future__ import annotations

import hashlib
import importlib.abc
import importlib
import importlib.machinery
import importlib.util
import inspect
import logging
import os
import sys
import types
import threading
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any

from backend.app.adapters.osu import file_md5


_PACKAGE_NAME = "_malody_metrics_baka_toolkit"
_SOURCE_IMPORT_LOCK = threading.RLock()
_SOURCE_SNAPSHOTS: dict[str, dict[str, str]] = {}
_SOURCE_FINDER: _BakaSourceFinder | None = None
_SOURCE_MODULE_PATHS = {
    "algorithm/matching/matching.py": f"{_PACKAGE_NAME}.algorithm.matching.matching",
    "algorithm/matching/helpers.py": f"{_PACKAGE_NAME}.algorithm.matching.helpers",
    "algorithm/scoring/score.py": f"{_PACKAGE_NAME}.algorithm.scoring.score",
    "algorithm/scoring/convert.py": f"{_PACKAGE_NAME}.algorithm.scoring.convert",
    "algorithm/scoring/ruleset.py": f"{_PACKAGE_NAME}.algorithm.scoring.ruleset",
    "parser/osu_file_parser.py": f"{_PACKAGE_NAME}.parser.osu_file_parser",
    "parser/osr_file_parser.py": f"{_PACKAGE_NAME}.parser.osr_file_parser",
    "parser/ruleset_file_parser.py": f"{_PACKAGE_NAME}.parser.ruleset_file_parser",
}
_SOURCE_FILE_PATHS = tuple(_SOURCE_MODULE_PATHS) + ("rulesets/templates/osu.ruleset",)
_OSU_FILE_PARSER_PATH = "parser/osu_file_parser.py"
_OSU_RULESET_TEMPLATE_PATH = "rulesets/templates/osu.ruleset"


class BakaToolkitError(RuntimeError):
    pass


def _install_nonebot_compatibility() -> None:
    nonebot_package = sys.modules.get("nonebot")
    if nonebot_package is None:
        nonebot_package = ModuleType("nonebot")
        nonebot_package.__path__ = []
        sys.modules["nonebot"] = nonebot_package
    if "nonebot.log" not in sys.modules:
        logger_module = ModuleType("nonebot.log")
        logger_module.logger = logging.getLogger("malodyvmetrics.vendor.baka_toolkit")
        setattr(nonebot_package, "log", logger_module)
        sys.modules["nonebot.log"] = logger_module
    if "nonebot.adapters.onebot.v11" not in sys.modules:
        adapters_module = ModuleType("nonebot.adapters")
        adapters_module.__path__ = []
        onebot_module = ModuleType("nonebot.adapters.onebot")
        onebot_module.__path__ = []
        v11_module = ModuleType("nonebot.adapters.onebot.v11")
        for type_name in (
            "Bot",
            "GroupMessageEvent",
            "Message",
            "MessageEvent",
            "MessageSegment",
            "PrivateMessageEvent",
        ):
            setattr(v11_module, type_name, type(type_name, (), {}))
        adapters_module.onebot = onebot_module
        onebot_module.v11 = v11_module
        setattr(nonebot_package, "adapters", adapters_module)
        sys.modules["nonebot.adapters"] = adapters_module
        sys.modules["nonebot.adapters.onebot"] = onebot_module
        sys.modules["nonebot.adapters.onebot.v11"] = v11_module


def _score_observations_without_event_payload(
    observations: list[dict[str, Any]],
    miss_window_ms: float,
    include_ln_tails: bool,
    modules: dict[str, Any],
) -> dict[str, Any]:
    note_indexes: dict[str, int] = {}
    tail_indexes: dict[str, int] = {}
    for observation in observations:
        note_id = str(observation.get("note_id"))
        if note_id not in note_indexes:
            note_indexes[note_id] = len(note_indexes)
        if observation.get("kind") == "hold_tail" and note_id not in tail_indexes:
            tail_indexes[note_id] = len(tail_indexes)

    accuracy_for_delta = modules["baka_quadratic_accuracy"]
    tail_window_ms = float(miss_window_ms) * 1.5
    scored_objects: dict[int, list[Any]] = {}
    for observation in observations:
        note_id = str(observation.get("note_id"))
        kind = observation.get("kind")
        if kind == "hold_tail":
            if not include_ln_tails:
                continue
            object_index = len(note_indexes) + tail_indexes[note_id]
            note_kind = modules["NOTE_HOLD_TAIL"]
        elif kind == "hold_head":
            object_index = note_indexes[note_id]
            note_kind = modules["NOTE_HOLD_HEAD"]
        else:
            object_index = note_indexes[note_id]
            note_kind = modules["NOTE_NORMAL"]

        state = scored_objects.get(object_index)
        if state is None:
            state = [
                note_kind,
                float(observation.get("time_ms", 0.0)),
                0.0,
            ]
            scored_objects[object_index] = state

        if kind == "hold_tail":
            if observation.get("matched"):
                state[2] = accuracy_for_delta(observation.get("delta_ms"), tail_window_ms)
            else:
                state[2] = 0.0
        elif observation.get("matched"):
            state[2] = accuracy_for_delta(observation.get("delta_ms"), float(miss_window_ms))
        else:
            state[2] = 0.0

    ordered = sorted(
        (
            (float(state[1]), object_index, float(state[2] or 0.0))
            for object_index, state in scored_objects.items()
            if state[0] in {modules["NOTE_NORMAL"], modules["NOTE_HOLD_HEAD"]}
            or include_ln_tails and state[0] == modules["NOTE_HOLD_TAIL"]
        ),
        key=lambda item: (item[0], item[1]),
    )
    if not ordered:
        raise BakaToolkitError(
            "Authorized lowercase Baka scorer rejected the aligned observations: "
            "谱面没有可评分的 note。"
        )

    total = 0.0
    for _, _, score in ordered:
        total += score
    return {
        "accuracy_fraction": total / len(ordered),
        "scorable_notes": len(ordered),
        "algorithm_version": "baka_quadratic_v1",
    }


def _score_observation_windows_without_event_payload(
    observations: list[dict[str, Any]],
    miss_windows_ms: tuple[float, ...],
    include_ln_tails: bool,
    modules: dict[str, Any],
) -> dict[float, float]:
    note_indexes: dict[str, int] = {}
    tail_indexes: dict[str, int] = {}
    for observation in observations:
        note_id = str(observation.get("note_id"))
        if note_id not in note_indexes:
            note_indexes[note_id] = len(note_indexes)
        if observation.get("kind") == "hold_tail" and note_id not in tail_indexes:
            tail_indexes[note_id] = len(tail_indexes)

    object_metadata: dict[int, tuple[Any, float]] = {}
    score_inputs: list[tuple[int, Any, bool, Any]] = []
    for observation in observations:
        note_id = str(observation.get("note_id"))
        kind = observation.get("kind")
        if kind == "hold_tail":
            if not include_ln_tails:
                continue
            object_index = len(note_indexes) + tail_indexes[note_id]
            note_kind = modules["NOTE_HOLD_TAIL"]
        elif kind == "hold_head":
            object_index = note_indexes[note_id]
            note_kind = modules["NOTE_HOLD_HEAD"]
        else:
            object_index = note_indexes[note_id]
            note_kind = modules["NOTE_NORMAL"]
        object_metadata.setdefault(
            object_index,
            (note_kind, float(observation.get("time_ms", 0.0))),
        )
        score_inputs.append((
            object_index,
            kind,
            bool(observation.get("matched")),
            observation.get("delta_ms"),
        ))

    ordered_indexes = sorted(
        (
            object_index
            for object_index, (note_kind, _) in object_metadata.items()
            if note_kind in {modules["NOTE_NORMAL"], modules["NOTE_HOLD_HEAD"]}
            or include_ln_tails and note_kind == modules["NOTE_HOLD_TAIL"]
        ),
        key=lambda object_index: (object_metadata[object_index][1], object_index),
    )
    if not ordered_indexes:
        raise BakaToolkitError(
            "Authorized lowercase Baka scorer rejected the aligned observations: "
            "谱面没有可评分的 note。"
        )

    accuracy_for_delta = modules["baka_quadratic_accuracy"]
    results: dict[float, float] = {}
    for miss_window_ms in miss_windows_ms:
        scores = {object_index: 0.0 for object_index in ordered_indexes}
        tail_window_ms = float(miss_window_ms) * 1.5
        for object_index, kind, matched, delta_ms in score_inputs:
            if matched:
                window = tail_window_ms if kind == "hold_tail" else float(miss_window_ms)
                scores[object_index] = accuracy_for_delta(delta_ms, window)
            else:
                scores[object_index] = 0.0
        total = 0.0
        for object_index in ordered_indexes:
            total += float(scores[object_index] or 0.0)
        results[float(miss_window_ms)] = total / len(ordered_indexes)
    return results


def _score_baka_events_without_details(
    match_result: dict[str, Any],
    spec: Any,
    *,
    reference: Any,
) -> dict[str, Any]:
    if not isinstance(match_result, dict) or match_result.get("status") != "OK":
        return reference(match_result, spec)
    if getattr(spec, "curve", None) != "quadratic":
        return reference(match_result, spec)
    events = match_result.get("matched_events", [])
    if not isinstance(events, list):
        return reference(match_result, spec)
    module_globals = getattr(reference, "__globals__", {})
    accuracy_for_delta = module_globals.get("_baka_quadratic_accuracy")
    if not callable(accuracy_for_delta):
        return reference(match_result, spec)
    note_normal = module_globals.get("NOTE_NORMAL", 1)
    note_hold_head = module_globals.get("NOTE_HOLD_HEAD", 2)
    note_hold_tail = module_globals.get("NOTE_HOLD_TAIL", 3)

    scoring_states: dict[int, list[Any]] = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            index = int(event.get("notes_map_index", event.get("index", -1)))
            kind = int(event.get("note_kind", note_normal))
        except (TypeError, ValueError):
            continue
        if index < 0 or kind not in {note_normal, note_hold_head, note_hold_tail}:
            continue
        state = scoring_states.get(index)
        if state is None:
            state = [kind, float(event.get("time", 0.0) or 0.0), 0.0, False]
            scoring_states[index] = state

        action = str(event.get("action", "")).upper()
        if action in {"HIT", "HOLD_HEAD"} and kind in {note_normal, note_hold_head}:
            state[2] = accuracy_for_delta(event.get("delta"), float(spec.miss_window_ms))
            state[3] = True
        elif action == "RELEASE" and kind == note_hold_tail and spec.include_tail:
            state[2] = accuracy_for_delta(event.get("delta"), float(spec.tail_window_ms))
            state[3] = True
        elif action in {"MISS", "DROP_HOLD"}:
            state[2] = 0.0
            state[3] = False

    ordered = sorted(
        (
            (float(state[1]), index, float(state[2] or 0.0))
            for index, state in scoring_states.items()
            if state[0] in {note_normal, note_hold_head}
            or spec.include_tail and state[0] == note_hold_tail
        ),
        key=lambda item: (item[0], item[1]),
    )
    if not ordered:
        return reference(match_result, spec)
    total = 0.0
    for _, _, score in ordered:
        total += score
    return {
        "status": "OK",
        "accuracy_fraction": total / len(ordered),
        "note_count": len(ordered),
        "meta": {"algorithm_version": "baka_quadratic_v1"},
    }


class _BakaSourceOnlyLoader(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname: str) -> Any:
        source = self.get_data(self.path)
        self._baka_source_sha256 = hashlib.sha256(source).hexdigest()
        return compile(source, self.path, "exec", dont_inherit=True)

    def exec_module(self, module: ModuleType) -> None:
        code = self.get_code(module.__name__)
        module.__dict__["__baka_source_sha256__"] = self._baka_source_sha256
        exec(code, module.__dict__)


class _BakaSourceFinder(importlib.abc.MetaPathFinder):
    def __init__(self, source_root: Path) -> None:
        self.source_root = source_root
        self.package_name = _PACKAGE_NAME

    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        prefix = f"{self.package_name}."
        if not fullname.startswith(prefix):
            return None
        relative_parts = fullname[len(prefix):].split(".")
        module_root = self.source_root.joinpath(*relative_parts)
        package_init = module_root / "__init__.py"
        if package_init.is_file():
            loader = _BakaSourceOnlyLoader(fullname, str(package_init))
            return importlib.util.spec_from_file_location(
                fullname,
                package_init,
                loader=loader,
                submodule_search_locations=[str(module_root)],
            )
        module_file = module_root.with_suffix(".py")
        if module_file.is_file():
            loader = _BakaSourceOnlyLoader(fullname, str(module_file))
            return importlib.util.spec_from_file_location(fullname, module_file, loader=loader)
        if module_root.is_dir():
            spec = importlib.machinery.ModuleSpec(fullname, loader=None, is_package=True)
            spec.submodule_search_locations = [str(module_root)]
            return spec
        return None


def _current_source_snapshot(
    source_root: Path,
    relative_paths: tuple[str, ...] | None = None,
) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    source_paths = _SOURCE_FILE_PATHS if relative_paths is None else relative_paths
    for relative_path in source_paths:
        path = source_root / relative_path
        if not path.is_file():
            raise BakaToolkitError(f"Authorized Baka toolkit source is missing: {path}")
        snapshot[relative_path] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def _install_source_finder(source_root: Path) -> None:
    global _SOURCE_FINDER
    if _SOURCE_FINDER is not None:
        if _SOURCE_FINDER.source_root != source_root:
            raise BakaToolkitError("Another Baka toolkit source root is already loaded in this process.")
        if _SOURCE_FINDER not in sys.meta_path:
            sys.meta_path.insert(0, _SOURCE_FINDER)
        return
    _SOURCE_FINDER = _BakaSourceFinder(source_root)
    sys.meta_path.insert(0, _SOURCE_FINDER)


class BakaToolkit:
    def __init__(self) -> None:
        default_root = (
            Path(__file__).resolve().parents[2]
            / "vendor"
            / "nonebot_plugin_osumania_toolkit"
        )
        self.source_root = Path(os.environ.get("MALODY_BAKA_TOOLKIT_ROOT", str(default_root))).expanduser()
        self._lock = threading.Lock()
        self._modules: dict[str, Any] | None = None
        self._observed_source_snapshots: list[dict[str, str]] = []
        self._source_snapshot_verified = False
        self._verified_source_snapshot: dict[str, str] | None = None
        self._fingerprint_cache: tuple[tuple[tuple[str, str], ...], str] | None = None
        self._scoring_fingerprint_cache: dict[
            bool,
            tuple[tuple[tuple[str, str], ...], str],
        ] = {}
        self._ruleset_template_cache: tuple[tuple[int, int, int], str] | None = None

    @property
    def _source_root(self) -> Path:
        return self.source_root.resolve()

    def _assert_observed_source_matches(self, snapshot: dict[str, str]) -> None:
        if any(
            any(
                snapshot[path] != digest
                for path, digest in observed.items()
                if path in snapshot
            )
            for observed in self._observed_source_snapshots
        ):
            raise BakaToolkitError(
                "Authorized Baka toolkit source changed after its fingerprint was computed; "
                "restart the service before analyzing more replays."
            )

    def _validate_source_snapshot(self, *, force: bool = False) -> dict[str, str]:
        root_key = str(self._source_root)
        loaded_snapshot = _SOURCE_SNAPSHOTS.get(root_key)
        if (
            not force
            and loaded_snapshot is not None
            and self._source_snapshot_verified
            and self._verified_source_snapshot == loaded_snapshot
        ):
            return loaded_snapshot
        current_snapshot = _current_source_snapshot(self._source_root)
        if loaded_snapshot is not None and current_snapshot != loaded_snapshot:
            raise BakaToolkitError(
                "Authorized Baka toolkit source changed after it was loaded; "
                "restart the service before analyzing more replays."
            )
        if loaded_snapshot is not None:
            self._assert_observed_source_matches(loaded_snapshot)
            self._source_snapshot_verified = True
            self._verified_source_snapshot = loaded_snapshot
        return current_snapshot

    def _validate_scoped_source_snapshot(
        self,
        relative_paths: tuple[str, ...],
    ) -> dict[str, str]:
        root_key = str(self._source_root)
        loaded_snapshot = _SOURCE_SNAPSHOTS.get(root_key)
        if (
            self._source_snapshot_verified
            and self._verified_source_snapshot is not None
            and self._verified_source_snapshot == loaded_snapshot
        ):
            return {
                relative_path: self._verified_source_snapshot[relative_path]
                for relative_path in relative_paths
            }

        current_snapshot = _current_source_snapshot(self._source_root, relative_paths)
        if loaded_snapshot is not None:
            if any(
                loaded_snapshot.get(relative_path) != digest
                for relative_path, digest in current_snapshot.items()
            ):
                raise BakaToolkitError(
                    "Authorized Baka toolkit source changed after it was loaded; "
                    "restart the service before analyzing more replays."
                )
            self._assert_observed_source_matches(current_snapshot)
        return current_snapshot

    def _validate_ruleset_template_snapshot(self) -> None:
        snapshot = self._validate_source_snapshot()
        expected_digest = snapshot.get(_OSU_RULESET_TEMPLATE_PATH)
        template_path = self._source_root / _OSU_RULESET_TEMPLATE_PATH
        try:
            metadata = template_path.stat()
            revision = (
                int(metadata.st_size),
                int(metadata.st_mtime_ns),
                int(metadata.st_ctime_ns),
            )
            if (
                self._ruleset_template_cache is not None
                and self._ruleset_template_cache[0] == revision
                and self._ruleset_template_cache[1] == expected_digest
            ):
                return
            current_digest = hashlib.sha256(template_path.read_bytes()).hexdigest()
        except OSError as error:
            raise BakaToolkitError(
                "Authorized Baka osu! ruleset template changed or became unavailable; "
                "restart the service before analyzing more replays."
            ) from error
        if expected_digest is None or current_digest != expected_digest:
            raise BakaToolkitError(
                "Authorized Baka osu! ruleset template changed after its fingerprint was computed; "
                "restart the service before analyzing more replays."
            )
        self._ruleset_template_cache = (revision, expected_digest)

    def validate_alignment_source_snapshot(self) -> None:
        self._validate_source_snapshot()
        self._validate_ruleset_template_snapshot()

    def _record_fingerprint_snapshot(self, snapshot: dict[str, str], files: list[Path]) -> None:
        if str(self._source_root) in _SOURCE_SNAPSHOTS:
            return
        relative_paths = (path.resolve().relative_to(self._source_root).as_posix() for path in files)
        observed = {relative_path: snapshot[relative_path] for relative_path in relative_paths}
        if observed not in self._observed_source_snapshots:
            self._observed_source_snapshots.append(observed)

    def _loaded_source_snapshot(self) -> dict[str, str]:
        snapshot = _current_source_snapshot(self._source_root)
        for relative_path, module_name in _SOURCE_MODULE_PATHS.items():
            module = sys.modules.get(module_name)
            expected_path = (self._source_root / relative_path).resolve()
            loaded_path = Path(getattr(module, "__file__", "")).resolve() if module else None
            source_hash = getattr(module, "__baka_source_sha256__", None) if module else None
            if (
                loaded_path != expected_path
                or not isinstance(source_hash, str)
                or source_hash != snapshot[relative_path]
            ):
                raise BakaToolkitError(
                    "Authorized Baka toolkit modules do not match their on-disk source; "
                    "restart the service before analyzing more replays."
                )
            snapshot[relative_path] = source_hash
        self._assert_observed_source_matches(snapshot)
        return snapshot

    def fingerprint(self) -> str:
        if (
            self._source_snapshot_verified
            and self._verified_source_snapshot is not None
            and self._fingerprint_cache is not None
            and self._fingerprint_cache[0] == tuple(sorted(self._verified_source_snapshot.items()))
        ):
            return self._fingerprint_cache[1]
        snapshot_was_loaded = str(self._source_root) in _SOURCE_SNAPSHOTS
        source_snapshot = self._validate_source_snapshot(force=True)
        files = [
            self.source_root / "algorithm" / "matching" / "matching.py",
            self.source_root / "algorithm" / "matching" / "helpers.py",
            self.source_root / "algorithm" / "scoring" / "score.py",
            self.source_root / "parser" / "osu_file_parser.py",
            self.source_root / "parser" / "osr_file_parser.py",
            self.source_root / "parser" / "ruleset_file_parser.py",
            self.source_root / "rulesets" / "templates" / "osu.ruleset",
        ]
        digest = hashlib.sha256()
        digest.update(self._fingerprint_files(files).encode("ascii"))
        for adapter in (
            BakaToolkit._load_modules,
            BakaToolkit.align_osu_replay,
            _md5,
        ):
            digest.update(inspect.getsource(adapter).encode("utf-8"))
        if _current_source_snapshot(self._source_root) != source_snapshot:
            raise BakaToolkitError(
                "Authorized Baka toolkit source changed while computing its fingerprint; "
                "restart the service before analyzing more replays."
            )
        if not snapshot_was_loaded:
            self._record_fingerprint_snapshot(source_snapshot, files)
        fingerprint = digest.hexdigest()
        self._fingerprint_cache = (tuple(sorted(source_snapshot.items())), fingerprint)
        return fingerprint

    def scoring_fingerprint(self, include_osu_parser: bool = True) -> str:
        files = [
            self.source_root / "algorithm" / "scoring" / "convert.py",
            self.source_root / "algorithm" / "scoring" / "ruleset.py",
            self.source_root / "algorithm" / "scoring" / "score.py",
        ]
        if include_osu_parser:
            files.append(self.source_root / _OSU_FILE_PARSER_PATH)
        files.append(self.source_root / "rulesets" / "templates" / "osu.ruleset")
        snapshot_paths = (
            _SOURCE_FILE_PATHS
            if include_osu_parser
            else tuple(
                relative_path
                for relative_path in _SOURCE_FILE_PATHS
                if relative_path != _OSU_FILE_PARSER_PATH
            )
        )
        cached_fingerprint = self._scoring_fingerprint_cache.get(include_osu_parser)
        if (
            self._source_snapshot_verified
            and self._verified_source_snapshot is not None
            and cached_fingerprint is not None
        ):
            snapshot_key = tuple(sorted(
                (path, digest)
                for path, digest in self._verified_source_snapshot.items()
                if include_osu_parser or path != _OSU_FILE_PARSER_PATH
            ))
            if cached_fingerprint[0] == snapshot_key:
                return cached_fingerprint[1]

        snapshot_was_loaded = str(self._source_root) in _SOURCE_SNAPSHOTS
        source_snapshot = (
            self._validate_source_snapshot(force=True)
            if include_osu_parser
            else self._validate_scoped_source_snapshot(snapshot_paths)
        )
        snapshot_key = tuple(sorted(source_snapshot.items()))

        digest = hashlib.sha256()
        digest.update(self._fingerprint_files(files).encode("ascii"))
        for adapter in (
            BakaToolkit._load_modules,
            BakaToolkit.score_observations,
            _score_observations_without_event_payload,
            _score_observation_windows_without_event_payload,
        ):
            digest.update(inspect.getsource(adapter).encode("utf-8"))
        current_snapshot = _current_source_snapshot(
            self._source_root,
            None if include_osu_parser else snapshot_paths,
        )
        if current_snapshot != source_snapshot:
            raise BakaToolkitError(
                "Authorized Baka toolkit source changed while computing its fingerprint; "
                "restart the service before analyzing more replays."
            )
        if not snapshot_was_loaded:
            self._record_fingerprint_snapshot(source_snapshot, files)
        fingerprint = digest.hexdigest()
        self._scoring_fingerprint_cache[include_osu_parser] = (snapshot_key, fingerprint)
        return fingerprint

    @staticmethod
    def _fingerprint_files(files: list[Path]) -> str:
        digest = hashlib.sha256()
        for path in files:
            if not path.is_file():
                raise BakaToolkitError(f"Authorized Baka toolkit source is missing: {path}")
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
        return digest.hexdigest()

    def _load_modules(self) -> dict[str, Any]:
        source_root = self._source_root
        if not source_root.is_dir():
            raise BakaToolkitError(f"Baka toolkit source directory was not found: {source_root}")
        _install_nonebot_compatibility()
        with _SOURCE_IMPORT_LOCK:
            current_snapshot = self._validate_source_snapshot(force=True)
            if str(source_root) not in _SOURCE_SNAPSHOTS:
                self._assert_observed_source_matches(current_snapshot)
            package_name = _PACKAGE_NAME
            package = sys.modules.get(package_name)
            if package is None:
                package = ModuleType(package_name)
                package.__path__ = [str(source_root)]
                package.__package__ = package_name
                package.__spec__ = importlib.machinery.ModuleSpec(
                    package_name,
                    loader=None,
                    is_package=True,
                )
                package.__spec__.submodule_search_locations = [str(source_root)]
                sys.modules[package_name] = package
            elif list(getattr(package, "__path__", [])) != [str(source_root)]:
                raise BakaToolkitError("Another Baka toolkit source root is already loaded in this process.")

            _install_source_finder(source_root)
            try:
                scoring_package_name = f"{package_name}.algorithm.scoring"
                scoring_package = sys.modules.get(scoring_package_name)
                if scoring_package is None:
                    scoring_package = types.ModuleType(scoring_package_name)
                    scoring_path = source_root / "algorithm" / "scoring"
                    scoring_package.__path__ = [str(scoring_path)]
                    scoring_package.__package__ = scoring_package_name
                    scoring_package.__spec__ = importlib.machinery.ModuleSpec(
                        scoring_package_name,
                        loader=None,
                        is_package=True,
                    )
                    scoring_package.__spec__.submodule_search_locations = [str(scoring_path)]
                    sys.modules[scoring_package_name] = scoring_package
                osu_parser = importlib.import_module(f"{package_name}.parser.osu_file_parser")
                osr_parser = importlib.import_module(f"{package_name}.parser.osr_file_parser")
                ruleset_parser = importlib.import_module(f"{package_name}.parser.ruleset_file_parser")
                importlib.import_module(f"{package_name}.algorithm.matching.helpers")
                matcher = importlib.import_module(f"{package_name}.algorithm.matching.matching")
                scorer = importlib.import_module(f"{package_name}.algorithm.scoring.score")
                baka_converter = importlib.import_module(f"{package_name}.algorithm.scoring.convert")
                baka_ruleset = importlib.import_module(f"{package_name}.algorithm.scoring.ruleset")
                loaded_snapshot = self._loaded_source_snapshot()
                root_key = str(source_root)
                existing_snapshot = _SOURCE_SNAPSHOTS.get(root_key)
                if existing_snapshot is not None and existing_snapshot != loaded_snapshot:
                    raise BakaToolkitError(
                        "Authorized Baka toolkit modules do not match the process source snapshot; "
                        "restart the service before analyzing more replays."
                    )
                _SOURCE_SNAPSHOTS[root_key] = loaded_snapshot
                self._source_snapshot_verified = True
                self._verified_source_snapshot = loaded_snapshot
            except BakaToolkitError:
                raise
            except Exception as error:
                raise BakaToolkitError(f"Could not load the authorized Baka matching modules: {error}") from error
            return {
                "osu_file": osu_parser.osu_file,
                "osr_file": osr_parser.osr_file,
                "ruleset_file": ruleset_parser.ruleset_file,
                "match_notes_and_presses": matcher.match_notes_and_presses,
                "get_score_result": scorer.get_score_result,
                "compute_baka_score": baka_converter.compute_baka_score,
                "baka_quadratic_accuracy": baka_converter._baka_quadratic_accuracy,
                "BakaScoreSpec": baka_ruleset.BakaScoreSpec,
                "NOTE_NORMAL": osu_parser.NOTE_NORMAL,
                "NOTE_HOLD_HEAD": osu_parser.NOTE_HOLD_HEAD,
                "NOTE_HOLD_TAIL": osu_parser.NOTE_HOLD_TAIL,
            }

    def modules(self) -> dict[str, Any]:
        with self._lock:
            if self._modules is None:
                self._modules = self._load_modules()
            else:
                self._validate_source_snapshot()
            if "compute_baka_score_reference" not in self._modules:
                reference = self._modules["compute_baka_score"]
                if callable(getattr(reference, "__globals__", {}).get("_baka_quadratic_accuracy")):
                    self._modules["compute_baka_score_reference"] = reference
                    self._modules["compute_baka_score"] = partial(
                        _score_baka_events_without_details,
                        reference=reference,
                    )
            return self._modules

    def align_osu_replay(
        self,
        chart_path: Path,
        replay_path: Path,
        *,
        chart_md5: str | None = None,
    ) -> dict[str, Any]:
        modules = self.modules()
        osu_chart = modules["osu_file"](str(chart_path))
        osu_chart.process()
        if osu_chart.status != "OK":
            raise BakaToolkitError(f"osu! chart parser rejected the map: {osu_chart.error_message or osu_chart.status}")
        if int(osu_chart.column_count or 0) != 4 or str(osu_chart.GameMode) != "3":
            raise BakaToolkitError("Only osu!mania 4K charts can be analyzed.")

        osu_replay = modules["osr_file"](str(replay_path))
        osu_replay.process()
        if osu_replay.status != "OK" or int(osu_replay.game_mode) != 3:
            raise BakaToolkitError(f"osu! replay parser rejected the replay: {osu_replay.error_message or osu_replay.status}")
        expected_chart_md5 = _md5(chart_path) if chart_md5 is None else chart_md5.casefold()
        if str(osu_replay.beatmap_hash).casefold() != expected_chart_md5:
            raise BakaToolkitError("osu! replay beatmap MD5 does not match the selected chart.")

        self._validate_ruleset_template_snapshot()
        ruleset = modules["ruleset_file"](("template", "osu", float(osu_chart.od)))
        self._validate_ruleset_template_snapshot()
        if ruleset.status != "OK":
            raise BakaToolkitError(f"Could not build the osu!mania ruleset: {ruleset.errors}")
        match_result = modules["match_notes_and_presses"](
            osu_chart,
            osu_replay,
            ruleset,
            use_chart_time=True,
        )
        if not isinstance(match_result, dict):
            raise BakaToolkitError(
                "osu!mania replay alignment failed: matcher returned an invalid result."
            )
        if match_result.get("status") != "OK":
            raise BakaToolkitError(
                "osu!mania replay alignment failed: "
                f"{match_result.get('error') or match_result.get('status')}"
            )
        self._validate_ruleset_template_snapshot()
        matched_events = match_result.get("matched_events")
        if not isinstance(matched_events, list) or any(
            not isinstance(event, dict) for event in matched_events
        ):
            raise BakaToolkitError(
                "osu!mania replay alignment failed: matcher returned an invalid matched_events list."
            )
        return {
            "chart": osu_chart,
            "replay": osu_replay,
            "ruleset": ruleset,
            "match": match_result,
            "algorithm_fingerprint": self.fingerprint(),
        }

    def score_observations(
        self,
        observations: list[dict[str, Any]],
        miss_window_ms: float,
        include_ln_tails: bool,
    ) -> dict[str, Any]:
        modules = self.modules()
        if callable(modules.get("baka_quadratic_accuracy")):
            return _score_observations_without_event_payload(
                observations,
                miss_window_ms,
                include_ln_tails,
                modules,
            )
        note_ids = list(dict.fromkeys(str(item.get("note_id")) for item in observations))
        note_indexes = {note_id: index for index, note_id in enumerate(note_ids)}
        tail_indexes = {
            note_id: len(note_indexes) + index
            for index, note_id in enumerate(
                dict.fromkeys(
                    str(item.get("note_id"))
                    for item in observations
                    if item.get("kind") == "hold_tail"
                )
            )
        }
        matched_events: list[dict[str, Any]] = []
        for observation in observations:
            note_id = str(observation.get("note_id"))
            kind = observation.get("kind")
            if kind == "hold_tail":
                if not include_ln_tails:
                    continue
                note_index = tail_indexes[note_id]
                note_kind = modules["NOTE_HOLD_TAIL"]
                action = "RELEASE" if observation.get("matched") else "DROP_HOLD"
            elif kind == "hold_head":
                note_index = note_indexes[note_id]
                note_kind = modules["NOTE_HOLD_HEAD"]
                action = "HOLD_HEAD" if observation.get("matched") else "MISS"
            else:
                note_index = note_indexes[note_id]
                note_kind = modules["NOTE_NORMAL"]
                action = "HIT" if observation.get("matched") else "MISS"
            matched_events.append({
                "notes_map_index": note_index,
                "note_kind": note_kind,
                "action": action,
                "time": float(observation.get("time_ms", 0.0)),
                "delta": observation.get("delta_ms"),
            })

        score_spec = modules["BakaScoreSpec"](
            include_tail=include_ln_tails,
            miss_window_ms=float(miss_window_ms),
            curve="quadratic",
        )
        result = modules["compute_baka_score"](
            {
                "status": "OK",
                "matched_events": matched_events,
                "note_count": len(note_indexes) + (len(tail_indexes) if include_ln_tails else 0),
            },
            score_spec,
        )
        if result.get("status") != "OK":
            raise BakaToolkitError(
                f"Authorized lowercase Baka scorer rejected the aligned observations: "
                f"{result.get('error') or result.get('status')}"
            )
        return {
            "accuracy_fraction": float(result["accuracy_fraction"]),
            "scorable_notes": int(result["note_count"]),
            "algorithm_version": result.get("meta", {}).get("algorithm_version"),
        }

    def score_observations_many(
        self,
        observations: list[dict[str, Any]],
        miss_windows_ms: tuple[float, ...],
        include_ln_tails: bool,
    ) -> dict[float, float]:
        modules = self.modules()
        if callable(modules.get("baka_quadratic_accuracy")):
            return _score_observation_windows_without_event_payload(
                observations,
                miss_windows_ms,
                include_ln_tails,
                modules,
            )
        return {
            float(window): float(self.score_observations(
                observations,
                window,
                include_ln_tails,
            )["accuracy_fraction"])
            for window in miss_windows_ms
        }


def _md5(path: Path) -> str:
    return file_md5(path)
