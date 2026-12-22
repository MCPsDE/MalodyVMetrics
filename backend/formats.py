from __future__ import annotations

import io
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import blackboxprotobuf
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


class FormatError(ValueError):
    """Raised when a replay cannot be decoded as a supported Malody format."""


@dataclass
class Cell:
    kind: str
    value: Any

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "value": self.value}


@dataclass
class Record:
    time: int
    index: int
    cells: list[Cell]

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "index": self.index,
            "cells": [cell.to_dict() for cell in self.cells],
        }


@dataclass
class ReplayInfo:
    format: str
    chart_hash: str | None
    player_name: str | None
    user_id: int | None
    title: str | None
    artist: str | None
    version: str | None
    timestamp: int | None
    mode: int | None
    mods: list[str] | None
    judge_level: int | None
    pro_judge: bool | None
    custom_judge: str | None
    judge_settings: dict[str, Any] | None
    records: list[Record]
    missing_fields: list[str]
    mods_mask: int | None = None
    client_version: int | None = None
    score_summary: dict[str, Any] | None = None
    random_seed: int | None = None
    has_random_seed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "chart_hash": self.chart_hash,
            "player_name": self.player_name,
            "user_id": self.user_id,
            "title": self.title,
            "artist": self.artist,
            "version": self.version,
            "timestamp": self.timestamp,
            "mode": self.mode,
            "mods": list(self.mods) if self.mods is not None else None,
            "judge_level": self.judge_level,
            "pro_judge": self.pro_judge,
            "custom_judge": self.custom_judge,
            "judge_settings": dict(self.judge_settings) if self.judge_settings is not None else None,
            "records": [record.to_dict() for record in self.records],
            "missing_fields": list(self.missing_fields),
            "mods_mask": self.mods_mask,
            "client_version": self.client_version,
            "score_summary": dict(self.score_summary) if self.score_summary is not None else None,
            "random_seed": self.random_seed,
            "has_random_seed": self.has_random_seed,
        }


_CELL_INPUT_TOUCH = {
    "1": {"type": "int"},
    "2": {"type": "packed_float"},
    "3": {"type": "int"},
    "4": {"type": "int"},
    "5": {"type": "packed_int"},
}
_CELL_HIT_NOTE = {
    "1": {"type": "int"},
    "2": {"type": "int"},
    "3": {"type": "int"},
}
_CELL_HIT_EMPTY = {
    "1": {"type": "int"},
    "2": {"type": "int"},
}
_CELL = {
    "1": {"type": "uint"},
    "2": {"type": "uint"},
    "11": {"type": "uint"},
    "12": {"type": "uint"},
    "21": {"type": "message", "message_typedef": _CELL_INPUT_TOUCH},
    "31": {"type": "message", "message_typedef": _CELL_HIT_NOTE},
    "32": {"type": "message", "message_typedef": _CELL_HIT_EMPTY},
    "41": {"type": "uint"},
    "42": {"type": "uint"},
    "43": {"type": "float"},
    "44": {"type": "float"},
    "45": {"type": "uint"},
}
_MR_HEADER_MAGIC = "mr format head"
_MR_DATA_MAGIC = "mr data"
_MR_V3_1_0 = (3 << 16) | (1 << 8)
_MR_V5_0_0 = 5 << 16
_MAX_LEGACY_RECORDS = 10_000_000
_MOD_NAMES = (
    (1 << 0, "Auto"),
    (1 << 1, "Luck"),
    (1 << 2, "Flip"),
    (1 << 3, "Const"),
    (1 << 4, "Dash"),
    (1 << 5, "Rush"),
    (1 << 6, "Hide"),
    (1 << 7, "Origin"),
    (1 << 8, "Slow"),
    (1 << 9, "Death"),
    (1 << 10, "Fair"),
    (1 << 11, "Invert"),
    (1 << 12, "Thumb"),
    (1 << 13, "Less"),
    (1 << 14, "Taps"),
    (1 << 15, "Holds"),
)
_ONEOF_CELL_FIELDS = {
    "1": "indexed_down",
    "2": "indexed_up",
    "11": "key_down",
    "12": "key_up",
    "21": "input_touch",
    "31": "hit_note",
    "32": "hit_empty",
    "41": "score",
    "42": "combo",
    "43": "acc",
    "44": "hp",
    "45": "maxcombo",
}
_MRV_PROTO_CELL_FIELD_NAMES = (
    ("1", "field_1"),
    ("2", "field_2"),
    ("11", "field_11"),
    ("12", "field_12"),
    ("21", "touch"),
    ("31", "hit_note"),
    ("32", "hit_empty"),
    ("41", "field_41"),
    ("42", "field_42"),
    ("43", "field_43"),
    ("44", "field_44"),
    ("45", "field_45"),
)


def _build_mrv_replay_class() -> type:
    field = descriptor_pb2.FieldDescriptorProto
    file_descriptor = descriptor_pb2.FileDescriptorProto(
        name="malody_mrv.proto",
        package="malody_metrics",
        syntax="proto2",
    )

    def add_message(
        name: str,
        fields: list[tuple[str, int, int, int, str | None, bool]],
    ) -> None:
        message = file_descriptor.message_type.add()
        message.name = name
        for field_name, number, field_type, label, type_name, packed in fields:
            item = message.field.add()
            item.name = field_name
            item.number = number
            item.type = field_type
            item.label = label
            if type_name is not None:
                item.type_name = type_name
            if packed:
                item.options.packed = True

    optional = field.LABEL_OPTIONAL
    repeated = field.LABEL_REPEATED
    scalar_fields = [
        (f"field_{number}", number, field.TYPE_UINT64, optional, None, False)
        for number in (*range(1, 11), 12, 13, 15, 16)
    ]
    scalar_fields.extend([
        ("field_11", 11, field.TYPE_FLOAT, optional, None, False),
        ("field_14", 14, field.TYPE_BYTES, optional, None, False),
        ("field_17", 17, field.TYPE_BYTES, optional, None, False),
        ("field_18", 18, field.TYPE_FLOAT, optional, None, False),
    ])
    add_message("Score", scalar_fields)
    add_message("Judge", [
        ("field_1", 1, field.TYPE_FLOAT, optional, None, False),
        ("field_2", 2, field.TYPE_UINT64, optional, None, False),
        ("field_3", 3, field.TYPE_UINT64, optional, None, False),
        ("field_4", 4, field.TYPE_UINT64, optional, None, False),
    ])
    add_message("InputTouch", [
        ("field_1", 1, field.TYPE_INT64, optional, None, False),
        ("field_2", 2, field.TYPE_FLOAT, repeated, None, True),
        ("field_3", 3, field.TYPE_INT64, optional, None, False),
        ("field_4", 4, field.TYPE_INT64, optional, None, False),
        ("field_5", 5, field.TYPE_INT64, repeated, None, True),
    ])
    add_message("HitNote", [
        (f"field_{number}", number, field.TYPE_INT64, optional, None, False)
        for number in range(1, 4)
    ])
    add_message("HitEmpty", [
        (f"field_{number}", number, field.TYPE_INT64, optional, None, False)
        for number in range(1, 3)
    ])
    add_message("Cell", [
        *[
            (f"field_{number}", number, field.TYPE_UINT64, optional, None, False)
            for number in (1, 2, 11, 12, 41, 42, 45)
        ],
        ("touch", 21, field.TYPE_MESSAGE, optional, ".malody_metrics.InputTouch", False),
        ("hit_note", 31, field.TYPE_MESSAGE, optional, ".malody_metrics.HitNote", False),
        ("hit_empty", 32, field.TYPE_MESSAGE, optional, ".malody_metrics.HitEmpty", False),
        ("field_43", 43, field.TYPE_FLOAT, optional, None, False),
        ("field_44", 44, field.TYPE_FLOAT, optional, None, False),
    ])
    add_message("Record", [
        ("time", 1, field.TYPE_INT64, optional, None, False),
        ("index", 2, field.TYPE_INT64, optional, None, False),
        ("cells", 3, field.TYPE_MESSAGE, repeated, ".malody_metrics.Cell", False),
    ])
    add_message("Replay", [
        ("title", 1, field.TYPE_BYTES, optional, None, False),
        ("artist", 2, field.TYPE_BYTES, optional, None, False),
        ("field_3", 3, field.TYPE_BYTES, optional, None, False),
        ("version", 4, field.TYPE_BYTES, optional, None, False),
        ("chart_hash", 5, field.TYPE_BYTES, optional, None, False),
        ("player_name", 6, field.TYPE_BYTES, optional, None, False),
        ("user_id", 7, field.TYPE_UINT64, optional, None, False),
        ("score", 8, field.TYPE_MESSAGE, optional, ".malody_metrics.Score", False),
        ("records", 9, field.TYPE_MESSAGE, repeated, ".malody_metrics.Record", False),
        ("judge", 10, field.TYPE_MESSAGE, optional, ".malody_metrics.Judge", False),
        ("field_11", 11, field.TYPE_INT32, optional, None, False),
        ("timestamp", 12, field.TYPE_UINT64, optional, None, False),
        ("client_version", 13, field.TYPE_INT64, optional, None, False),
        ("field_14", 14, field.TYPE_BYTES, optional, None, False),
    ])
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file_descriptor)
    message_descriptor = pool.FindMessageTypeByName("malody_metrics.Replay")
    get_message_class = getattr(message_factory, "GetMessageClass", None)
    if callable(get_message_class):
        return get_message_class(message_descriptor)
    return message_factory.MessageFactory(pool).GetPrototype(message_descriptor)


_MRV_REPLAY_CLASS = _build_mrv_replay_class()


def _protobuf_fields(
    message: Any,
    fields: dict[str, str],
    text_fields: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for number, field_name in fields.items():
        if not message.HasField(field_name):
            continue
        value = getattr(message, field_name)
        if number in text_fields:
            value = value.decode("utf-8", errors="backslashreplace")
        values[number] = value
    return values


def _normalize_mrv_proto_cell_parts(
    cell: Any,
    record_position: int,
    cell_position: int,
) -> tuple[str, Any]:
    location = f"record {record_position} cell {cell_position}"
    known_fields = [
        number
        for number, field_name in _MRV_PROTO_CELL_FIELD_NAMES
        if cell.HasField(field_name)
    ]
    if len(known_fields) > 1:
        raise FormatError(f".mrv {location} sets multiple cell oneof fields")
    if not known_fields:
        data, _ = blackboxprotobuf.decode_message(cell.SerializeToString(), _CELL)
        return "unknown", _json_value(data, location)

    field = known_fields[0]
    kind = _ONEOF_CELL_FIELDS[field]
    if field in {"1", "2", "11", "12", "41", "42", "43", "44", "45"}:
        value = _json_value(getattr(cell, f"field_{field}"), location)
    elif field == "31":
        hit_note = cell.hit_note
        value = {
            "index": _int_value(hit_note.field_1 if hit_note.HasField("field_1") else 0, f"{location} hit note index"),
            "lane": None,
            "result": _int_value(hit_note.field_2 if hit_note.HasField("field_2") else 0, f"{location} hit note result"),
            "timing": _int_value(hit_note.field_3 if hit_note.HasField("field_3") else 0, f"{location} hit note timing"),
        }
    elif field == "32":
        hit_empty = cell.hit_empty
        value = {
            "index": _int_value(hit_empty.field_1 if hit_empty.HasField("field_1") else 0, f"{location} empty-hit index"),
            "result": _int_value(hit_empty.field_2 if hit_empty.HasField("field_2") else 0, f"{location} empty-hit result"),
        }
    else:
        touch = cell.touch
        value = {
            "id": _int_value(touch.field_1, f"{location} touch ID") if touch.HasField("field_1") else None,
            "ray": _json_value(list(touch.field_2), location),
            "phase": _int_value(touch.field_3, f"{location} touch phase") if touch.HasField("field_3") else None,
            "state": _int_value(touch.field_4, f"{location} touch state") if touch.HasField("field_4") else None,
            "coord": _json_value(list(touch.field_5), location),
        }
    return kind, value


def _normalize_mrv_proto_cell(cell: Any, record_position: int, cell_position: int) -> Cell:
    kind, value = _normalize_mrv_proto_cell_parts(cell, record_position, cell_position)
    return Cell(kind, value)


def _mrv_proto_cell_dict(cell: Any, record_position: int, cell_position: int) -> dict[str, Any]:
    kind, value = _normalize_mrv_proto_cell_parts(cell, record_position, cell_position)
    return {"kind": kind, "value": value}


def _mrv_protobuf_to_dict(message: Any) -> dict[str, Any]:
    fields = _protobuf_fields(
        message,
        {
            "1": "title",
            "2": "artist",
            "3": "field_3",
            "4": "version",
            "5": "chart_hash",
            "6": "player_name",
            "7": "user_id",
            "11": "field_11",
            "12": "timestamp",
            "13": "client_version",
            "14": "field_14",
        },
        frozenset({"1", "2", "3", "4", "5", "6", "14"}),
    )
    if not message.HasField("field_11"):
        fields["11"] = 0
    if message.HasField("score"):
        fields["8"] = _protobuf_fields(
            message.score,
            {
                str(number): f"field_{number}"
                for number in range(1, 19)
            },
            frozenset({"14", "17"}),
        )
    if message.HasField("judge"):
        fields["10"] = _protobuf_fields(
            message.judge,
            {"1": "field_1", "2": "field_2", "3": "field_3", "4": "field_4"},
        )
    fields["9"] = []
    return fields


def _normalize_mrv_protobuf(message: Any, *, include_records: bool = True) -> ReplayInfo:
    replay = _normalize_mrv(
        _mrv_protobuf_to_dict(message),
        include_records=include_records,
    )
    if not include_records:
        return replay
    replay.records = [
        Record(
            time=_int_value(record.time if record.HasField("time") else 0, f"record {record_position} time"),
            index=_int_value(record.index if record.HasField("index") else 0, f"record {record_position} index"),
            cells=[
                _normalize_mrv_proto_cell(cell, record_position, cell_position)
                for cell_position, cell in enumerate(record.cells)
            ],
        )
        for record_position, record in enumerate(message.records)
    ]
    return replay


def _normalize_mrv_protobuf_dict(
    message: Any,
    *,
    include_records: bool = True,
) -> dict[str, Any]:
    replay = _normalize_mrv(
        _mrv_protobuf_to_dict(message),
        include_records=include_records,
    ).to_dict()
    if not include_records:
        return replay
    replay["records"] = [
        {
            "time": _int_value(record.time if record.HasField("time") else 0, f"record {record_position} time"),
            "index": _int_value(record.index if record.HasField("index") else 0, f"record {record_position} index"),
            "cells": [
                _mrv_proto_cell_dict(cell, record_position, cell_position)
                for cell_position, cell in enumerate(record.cells)
            ],
        }
        for record_position, record in enumerate(message.records)
    ]
    return replay


def parse_replay(path: Path) -> ReplayInfo:
    """Parse a Malody .mrv protobuf or legacy .mr replay."""
    replay_path = Path(path)
    suffix = replay_path.suffix.lower()
    if suffix not in {".mrv", ".mr"}:
        raise FormatError(f"Unsupported replay extension: {replay_path.suffix or '<none>'}")

    try:
        data = replay_path.read_bytes()
    except OSError as exc:
        raise FormatError(f"Cannot read replay {replay_path}: {exc}") from exc

    if suffix == ".mrv":
        return _parse_mrv(data, str(replay_path))
    return _parse_mr_stream(io.BytesIO(data), str(replay_path))


def parse_replay_dict(path: Path) -> dict[str, Any]:
    replay_path = Path(path)
    suffix = replay_path.suffix.lower()
    if suffix not in {".mrv", ".mr"}:
        raise FormatError(f"Unsupported replay extension: {replay_path.suffix or '<none>'}")
    try:
        data = replay_path.read_bytes()
    except OSError as exc:
        raise FormatError(f"Cannot read replay {replay_path}: {exc}") from exc
    if suffix == ".mrv":
        return _parse_mrv_dict(data, str(replay_path))
    return _parse_mr_stream(io.BytesIO(data), str(replay_path)).to_dict()


def parse_replay_metadata_dict(path: Path) -> dict[str, Any]:
    """Parse replay metadata without normalizing per-record cells."""
    replay_path = Path(path)
    suffix = replay_path.suffix.lower()
    if suffix not in {".mrv", ".mr"}:
        raise FormatError(f"Unsupported replay extension: {replay_path.suffix or '<none>'}")
    try:
        data = replay_path.read_bytes()
    except OSError as exc:
        raise FormatError(f"Cannot read replay {replay_path}: {exc}") from exc
    if suffix == ".mr":
        return _parse_mr_stream(io.BytesIO(data), str(replay_path)).to_dict()
    if not data:
        raise FormatError(f"Empty .mrv protobuf: {replay_path}")
    try:
        message = _MRV_REPLAY_CLASS()
        message.ParseFromString(data)
        return _normalize_mrv_protobuf_dict(message, include_records=False)
    except FormatError:
        raise
    except Exception as exc:
        raise FormatError(f"Invalid .mrv protobuf in {replay_path}: {exc}") from exc


def _parse_mrv(data: bytes, source: str) -> ReplayInfo:
    if not data:
        raise FormatError(f"Empty .mrv protobuf: {source}")

    try:
        message = _MRV_REPLAY_CLASS()
        message.ParseFromString(data)
        return _normalize_mrv_protobuf(message)
    except FormatError:
        raise
    except Exception as exc:
        raise FormatError(f"Invalid .mrv protobuf in {source}: {exc}") from exc


def _parse_mrv_dict(data: bytes, source: str) -> dict[str, Any]:
    if not data:
        raise FormatError(f"Empty .mrv protobuf: {source}")

    try:
        message = _MRV_REPLAY_CLASS()
        message.ParseFromString(data)
        return _normalize_mrv_protobuf_dict(message)
    except FormatError:
        raise
    except Exception as exc:
        raise FormatError(f"Invalid .mrv protobuf in {source}: {exc}") from exc


def _normalize_mrv(
    message: dict[str, Any],
    *,
    include_records: bool = True,
) -> ReplayInfo:
    score = _message_field(message, "8")
    records_data = _repeated_field(message, "9")
    records = [
        _normalize_mrv_record(record_data, record_position)
        for record_position, record_data in enumerate(records_data)
    ] if include_records else []
    mods_mask = _optional_int(score, "2")
    if score is not None and mods_mask is None:
        mods_mask = 0
    judge = _message_field(message, "10")

    judge_settings = None
    if judge is not None:
        judge_settings = {
            "speed": _optional_float(judge, "1"),
            "judge_at_end": _optional_bool(judge, "2"),
            "finger_change": _optional_bool(judge, "3"),
            "miss_window": _optional_bool(judge, "4"),
        }

    mode = _optional_int(score, "1")
    if score is not None and mode is None:
        mode = 0
    pro_judge = _optional_bool(score, "16")
    if score is not None and pro_judge is None:
        pro_judge = False
    custom_judge = _optional_str(score, "17")
    if score is not None and custom_judge is None:
        custom_judge = ""
    random_seed = _optional_int(message, "11")
    return ReplayInfo(
        format="mrv",
        chart_hash=_optional_str(message, "5"),
        player_name=_optional_str(message, "6"),
        user_id=_optional_int(message, "7"),
        title=_optional_str(message, "1"),
        artist=_optional_str(message, "2"),
        version=_optional_str(message, "4"),
        timestamp=_optional_int(message, "12"),
        mode=mode,
        mods=_mods_from_mask(mods_mask),
        judge_level=_optional_int(score, "4"),
        pro_judge=pro_judge,
        custom_judge=custom_judge,
        judge_settings=judge_settings,
        records=records,
        missing_fields=[],
        mods_mask=mods_mask,
        client_version=_optional_int(message, "13"),
        random_seed=0 if random_seed is None else random_seed,
        has_random_seed=True,
        score_summary={
            name: (_optional_int(score, field) if _optional_int(score, field) is not None else 0)
            for field, name in (
                ("1", "mode"),
                ("2", "mods"),
                ("3", "rank"),
                ("4", "judge_level"),
                ("5", "score"),
                ("6", "combo"),
                ("7", "best"),
                ("8", "cool"),
                ("9", "good"),
                ("10", "miss"),
            )
        } | {
            "accuracy": _optional_float(score, "11"),
            "pro_judge": pro_judge,
            "custom_judge": custom_judge,
        },
    )


def _normalize_mrv_record(data: Any, position: int) -> Record:
    if not isinstance(data, dict):
        raise FormatError(f".mrv record {position} is not a protobuf message")
    cells_data = _repeated_field(data, "3")
    return Record(
        time=_int_value(data.get("1", 0), f"record {position} time"),
        index=_int_value(data.get("2", 0), f"record {position} index"),
        cells=[
            _normalize_mrv_cell(cell_data, position, cell_position)
            for cell_position, cell_data in enumerate(cells_data)
        ],
    )


def _normalize_mrv_cell(data: Any, record_position: int, cell_position: int) -> Cell:
    location = f"record {record_position} cell {cell_position}"
    if not isinstance(data, dict):
        raise FormatError(f".mrv {location} is not a protobuf message")

    known_fields = [field for field in _ONEOF_CELL_FIELDS if field in data]
    if len(known_fields) > 1:
        raise FormatError(f".mrv {location} sets multiple cell oneof fields")
    if not known_fields:
        return Cell("unknown", _json_value(data, location))

    field = known_fields[0]
    kind = _ONEOF_CELL_FIELDS[field]
    value = data[field]

    if field in {"1", "2", "11", "12", "41", "42", "43", "44", "45"}:
        value = _json_value(value, location)
    elif field == "31":
        value = _message_value(value, location)
        note_index = _int_value(value.get("1", 0), f"{location} hit note index")
        value = {
            "index": note_index,
            "lane": None,
            "result": _int_value(value.get("2", 0), f"{location} hit note result"),
            "timing": _int_value(value.get("3", 0), f"{location} hit note timing"),
        }
    elif field == "32":
        value = _message_value(value, location)
        value = {
            "index": _int_value(value.get("1", 0), f"{location} empty-hit index"),
            "result": _int_value(value.get("2", 0), f"{location} empty-hit result"),
        }
    elif field == "21":
        value = _message_value(value, location)
        value = {
            "id": _optional_int(value, "1"),
            "ray": _json_value(_repeated_field(value, "2"), location),
            "phase": _optional_int(value, "3"),
            "state": _optional_int(value, "4"),
            "coord": _json_value(_repeated_field(value, "5"), location),
        }

    return Cell(kind, value)


def _parse_mr_stream(stream: BinaryIO, source: str = "<stream>") -> ReplayInfo:
    try:
        if _read_cstring(stream, "header magic") != _MR_HEADER_MAGIC:
            raise FormatError(f"Invalid .mr header magic in {source}")

        client_version = _read_u32(stream, "client version")
        chart_hash = _read_cstring(stream, "chart hash")
        version = _read_cstring(stream, "chart version")
        title = _read_cstring(stream, "title")
        artist = _read_cstring(stream, "artist")

        score_values = [
            _read_u32(stream, field_name)
            for field_name in (
                "score",
                "combo",
                "best",
                "cool",
                "good",
                "miss",
                "mode",
                "mods",
                "judge level",
            )
        ]
        mode = score_values[6]
        mods_mask = score_values[7]
        judge_level = score_values[8]

        if _read_cstring(stream, "data magic") != _MR_DATA_MAGIC:
            raise FormatError(f"Invalid .mr data marker in {source}")

        legacy_version = client_version < _MR_V5_0_0
        if legacy_version:
            _read_i32(stream, "legacy replay version")
        event_count = _read_count(stream, "record count")
        random_seed = None
        has_random_seed = client_version >= _MR_V3_1_0
        if event_count == 0:
            _ensure_eof(stream, source)
            return _legacy_replay_info(
                chart_hash,
                title,
                artist,
                version,
                mode,
                mods_mask,
                judge_level,
                [],
                client_version,
                score_values,
                random_seed,
                has_random_seed,
            )

        if legacy_version:
            _read_u8(stream, "legacy record mode")
        if has_random_seed:
            random_seed = _read_i64(stream, "random seed")

        records: list[Record] = []
        for index in range(event_count):
            event_time = _read_i32(stream, f"record {index} time")
            event_type = _read_u8(stream, f"record {index} type")
            payload = _read_legacy_payload(stream, mode, index)
            records.append(
                Record(
                    time=event_time,
                    index=index,
                    cells=[_normalize_legacy_event(mode, event_type, payload)],
                )
            )

        if legacy_version:
            _ensure_eof(stream, source)
            return _legacy_replay_info(
                chart_hash,
                title,
                artist,
                version,
                mode,
                mods_mask,
                judge_level,
                records,
                client_version,
                score_values,
                random_seed,
                has_random_seed,
            )

        score_count = _read_count(stream, "score record count")
        for score_index in range(score_count):
            score_time = _read_i32(stream, f"score record {score_index} time")
            _read_u8(stream, f"score record {score_index} type")
            score_value = _read_u32(stream, f"score record {score_index} score")
            combo = _read_u32(stream, f"score record {score_index} combo")
            accuracy = _read_f32(stream, f"score record {score_index} accuracy")
            hp = _read_f32(stream, f"score record {score_index} hp")
            records.append(
                Record(
                    time=score_time,
                    index=event_count + score_index,
                    cells=[
                        Cell(
                            "score",
                            {
                                "score": score_value,
                                "combo": combo,
                                "acc": accuracy,
                                "hp": hp,
                            },
                        )
                    ],
                )
            )

        _ensure_eof(stream, source)
        return _legacy_replay_info(
            chart_hash,
            title,
            artist,
            version,
            mode,
            mods_mask,
            judge_level,
            records,
            client_version,
            score_values,
            random_seed,
            has_random_seed,
        )
    except FormatError:
        raise
    except (OSError, struct.error, ValueError, OverflowError) as exc:
        raise FormatError(f"Invalid .mr replay in {source}: {exc}") from exc


def _legacy_replay_info(
    chart_hash: str,
    title: str,
    artist: str,
    version: str,
    mode: int,
    mods_mask: int,
    judge_level: int,
    records: list[Record],
    client_version: int,
    score_values: list[int],
    random_seed: int | None = None,
    has_random_seed: bool = False,
) -> ReplayInfo:
    return ReplayInfo(
        format="mr",
        chart_hash=chart_hash,
        player_name=None,
        user_id=None,
        title=title,
        artist=artist,
        version=version,
        timestamp=None,
        mode=mode,
        mods=_mods_from_mask(mods_mask),
        judge_level=judge_level,
        pro_judge=None,
        custom_judge=None,
        judge_settings=None,
        records=records,
        missing_fields=[
            "player_name",
            "user_id",
            "timestamp",
            "pro_judge",
            "custom_judge",
            "judge_settings",
        ],
        mods_mask=mods_mask,
        client_version=client_version,
        score_summary={
            "score": score_values[0],
            "combo": score_values[1],
            "best": score_values[2],
            "cool": score_values[3],
            "good": score_values[4],
            "miss": score_values[5],
            "mode": score_values[6],
            "mods": score_values[7],
            "judge_level": score_values[8],
        },
        random_seed=random_seed,
        has_random_seed=has_random_seed,
    )


def _read_legacy_payload(stream: BinaryIO, mode: int, index: int) -> dict[str, Any]:
    if mode == 3:
        return {
            "x": _read_f32(stream, f"record {index} catch x"),
            "in_dash": bool(_read_u8(stream, f"record {index} catch dash")),
        }
    if mode == 7:
        return {
            "x": _read_u8(stream, f"record {index} slide x"),
            "touch_id": _read_u8(stream, f"record {index} slide touch id"),
        }
    return {"key": _read_u8(stream, f"record {index} key")}


def _normalize_legacy_event(mode: int, event_type: int, payload: dict[str, Any]) -> Cell:
    if mode == 3:
        return Cell("legacy_catch", {"record_type": event_type, **payload})
    if mode == 7:
        return Cell("legacy_slide", {"record_type": event_type, **payload})
    if event_type == 1:
        return Cell("input_down", payload["key"])
    if event_type == 2:
        return Cell("input_up", payload["key"])
    return Cell("legacy_event", {"record_type": event_type, **payload})


def _read_exact(stream: BinaryIO, size: int, field_name: str) -> bytes:
    if size < 0:
        raise FormatError(f"Negative byte count while reading {field_name}")
    value = stream.read(size)
    if len(value) != size:
        raise FormatError(f"Truncated .mr replay while reading {field_name}")
    return value


def _read_cstring(stream: BinaryIO, field_name: str) -> str:
    length = struct.unpack("<i", _read_exact(stream, 4, f"{field_name} length"))[0]
    if length < 0:
        return ""
    raw = _read_exact(stream, length, field_name)
    return raw.decode("ascii", errors="replace")


def _read_u8(stream: BinaryIO, field_name: str) -> int:
    return _read_exact(stream, 1, field_name)[0]


def _read_u32(stream: BinaryIO, field_name: str) -> int:
    return struct.unpack("<I", _read_exact(stream, 4, field_name))[0]


def _read_i32(stream: BinaryIO, field_name: str) -> int:
    return struct.unpack("<i", _read_exact(stream, 4, field_name))[0]


def _read_i64(stream: BinaryIO, field_name: str) -> int:
    return struct.unpack("<q", _read_exact(stream, 8, field_name))[0]


def _read_f32(stream: BinaryIO, field_name: str) -> float:
    value = struct.unpack("<f", _read_exact(stream, 4, field_name))[0]
    if not math.isfinite(value):
        raise FormatError(f"Non-finite float in .mr field {field_name}")
    return value


def _read_count(stream: BinaryIO, field_name: str) -> int:
    count = _read_i32(stream, field_name)
    if count < 0 or count > _MAX_LEGACY_RECORDS:
        raise FormatError(f"Invalid .mr {field_name}: {count}")
    return count


def _ensure_eof(stream: BinaryIO, source: str) -> None:
    if stream.read(1):
        raise FormatError(f"Unexpected trailing bytes in .mr replay: {source}")


def _message_field(message: dict[str, Any], field: str) -> dict[str, Any] | None:
    if field not in message:
        return None
    value = message[field]
    if not isinstance(value, dict):
        raise FormatError(f".mrv field {field} is not a message")
    return value


def _message_value(value: Any, location: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FormatError(f".mrv {location} is not a nested message")
    return value


def _repeated_field(message: dict[str, Any], field: str) -> list[Any]:
    value = message.get(field)
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _optional_int(message: dict[str, Any] | None, field: str) -> int | None:
    if message is None or field not in message:
        return None
    return _int_value(message[field], f"field {field}")


def _int_value(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FormatError(f"Invalid integer in {field_name}")
    return value


def _optional_bool(message: dict[str, Any] | None, field: str) -> bool | None:
    if message is None or field not in message:
        return None
    return bool(_int_value(message[field], f"field {field}"))


def _optional_float(message: dict[str, Any] | None, field: str) -> float | None:
    if message is None or field not in message:
        return None
    value = message[field]
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise FormatError(f"Invalid float in field {field}")
    value = float(value)
    if not math.isfinite(value):
        raise FormatError(f"Non-finite float in field {field}")
    return value


def _optional_str(message: dict[str, Any] | None, field: str) -> str | None:
    if message is None or field not in message:
        return None
    value = message[field]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        raise FormatError(f"Invalid string in field {field}")
    return value


def _mods_from_mask(mask: int | None) -> list[str] | None:
    if mask is None:
        return None
    mods = [name for bit, name in _MOD_NAMES if mask & bit]
    known_mask = 0
    for bit, _ in _MOD_NAMES:
        known_mask |= bit
    unknown_mask = mask & ~known_mask
    if unknown_mask:
        mods.append(f"Unknown(0x{unknown_mask:X})")
    return mods


def _json_value(value: Any, field_name: str) -> Any:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.hex()
    if isinstance(value, float):
        if not math.isfinite(value):
            raise FormatError(f"Non-finite float in {field_name}")
        return value
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_value(item, field_name) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _json_value(item, field_name)
            for key, item in value.items()
        }
    raise FormatError(f"Unsupported protobuf value in {field_name}: {type(value).__name__}")
