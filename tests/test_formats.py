from __future__ import annotations

import io
import json
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.formats import FormatError, _parse_mr_stream, parse_replay


def _varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    encoded = bytearray()
    while value > 0x7F:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _field_varint(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _field_bytes(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _field_string(number: int, value: str) -> bytes:
    return _field_bytes(number, value.encode("utf-8"))


def _field_float(number: int, value: float) -> bytes:
    return _varint((number << 3) | 5) + struct.pack("<f", value)


def _legacy_string(value: str) -> bytes:
    encoded = value.encode("ascii")
    return struct.pack("<i", len(encoded)) + encoded


def _legacy_replay(
    client_version: int,
    *,
    event_count: int = 2,
    mode: int = 0,
    event_times: tuple[int, ...] = (120, 240),
    event_types: tuple[int, ...] = (1, 2),
    keys: tuple[int, ...] = (3, 3),
) -> bytes:
    data = bytearray()
    data += _legacy_string("mr format head")
    data += struct.pack("<I", client_version)
    data += _legacy_string("chart-hash")
    data += _legacy_string("4K")
    data += _legacy_string("Song")
    data += _legacy_string("Artist")
    data += struct.pack(
        "<9I",
        123456,
        10,
        4,
        3,
        2,
        1,
        mode,
        (1 << 2) | (1 << 3),
        2,
    )
    data += _legacy_string("mr data")

    is_legacy = client_version < (5 << 16)
    if is_legacy:
        data += struct.pack("<i", 77)
    data += struct.pack("<i", event_count)
    if event_count == 0:
        return bytes(data)
    if is_legacy:
        data += struct.pack("<B", mode)
    if client_version >= ((3 << 16) | (1 << 8)):
        data += struct.pack("<q", 987654321)

    for index in range(event_count):
        data += struct.pack("<iBB", event_times[index], event_types[index], keys[index])

    if not is_legacy:
        data += struct.pack("<i", 1)
        data += struct.pack("<iBIIff", 360, 0, 5000, 20, 98.5, 0.75)
    return bytes(data)


def _mrv_sample() -> bytes:
    hit_note = (
        _field_varint(1, 45)
        + _field_varint(2, 3)
        + _field_varint(3, -12)
    )
    hit_empty = _field_varint(1, 81) + _field_varint(2, 2)
    touch = (
        _field_varint(1, 4)
        + _field_bytes(2, struct.pack("<2f", 1.25, -2.5))
        + _field_varint(3, 1)
        + _field_varint(4, 2)
        + _field_bytes(5, _varint(7) + _varint(8))
    )

    record_a = (
        _field_varint(1, 900)
        + _field_varint(2, 7)
        + _field_bytes(3, _field_bytes(31, hit_note))
        + _field_bytes(3, _field_varint(1, 2))
        + _field_bytes(3, _field_varint(2, 2))
        + _field_bytes(3, _field_varint(11, 32))
        + _field_bytes(3, _field_varint(12, 32))
        + _field_bytes(3, _field_bytes(32, hit_empty))
        + _field_bytes(3, _field_bytes(21, touch))
    )
    record_b = (
        _field_varint(1, 100)
        + _field_varint(2, 3)
        + _field_bytes(3, _field_varint(41, 777))
    )
    score = (
        _field_varint(1, 0)
        + _field_varint(2, 12)
        + _field_varint(4, 2)
        + _field_varint(16, 1)
        + _field_string(17, "pro-custom")
    )
    judge = (
        _field_float(1, 1.25)
        + _field_varint(2, 1)
        + _field_varint(3, 0)
        + _field_varint(4, 1)
    )
    return (
        _field_string(1, "Song")
        + _field_string(2, "Artist")
        + _field_string(4, "4K")
        + _field_string(5, "chart-hash")
        + _field_string(6, "Player")
        + _field_varint(7, 1234)
        + _field_bytes(8, score)
        + _field_bytes(9, record_a)
        + _field_bytes(9, record_b)
        + _field_bytes(10, judge)
        + _field_varint(12, 1_700_000_000)
        + _field_varint(13, 0x060700)
    )


class ReplayFormatTests(unittest.TestCase):
    def test_mrv_normalizes_fields_and_preserves_record_and_cell_order(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            replay_path = Path(temporary_directory) / "sample.mrv"
            replay_path.write_bytes(_mrv_sample())

            replay = parse_replay(replay_path)

        self.assertEqual(replay.format, "mrv")
        self.assertEqual(replay.chart_hash, "chart-hash")
        self.assertEqual(replay.player_name, "Player")
        self.assertEqual(replay.user_id, 1234)
        self.assertEqual(replay.timestamp, 1_700_000_000)
        self.assertEqual(replay.mode, 0)
        self.assertEqual(replay.mods, ["Flip", "Const"])
        self.assertEqual(replay.judge_level, 2)
        self.assertIs(replay.pro_judge, True)
        self.assertEqual(replay.custom_judge, "pro-custom")
        self.assertEqual(
            replay.judge_settings,
            {
                "speed": 1.25,
                "judge_at_end": True,
                "finger_change": False,
                "miss_window": True,
            },
        )
        self.assertEqual([record.time for record in replay.records], [900, 100])
        self.assertEqual([record.index for record in replay.records], [7, 3])
        self.assertEqual(
            [cell.kind for cell in replay.records[0].cells],
            [
                "hit_note",
                "indexed_down",
                "indexed_up",
                "key_down",
                "key_up",
                "hit_empty",
                "input_touch",
            ],
        )
        self.assertEqual(
            replay.records[0].cells[0].value,
            {"index": 45, "lane": None, "result": 3, "timing": -12},
        )
        self.assertEqual(replay.records[0].cells[1].value, 2)
        self.assertEqual(
            replay.records[0].cells[5].value,
            {"index": 81, "result": 2},
        )
        self.assertEqual(
            replay.records[0].cells[6].value,
            {
                "id": 4,
                "ray": [1.25, -2.5],
                "phase": 1,
                "state": 2,
                "coord": [7, 8],
            },
        )
        self.assertEqual(replay.records[1].cells[0].to_dict(), {"kind": "score", "value": 777})
        json.dumps(replay.to_dict(), allow_nan=False)

    def test_legacy_mr_uses_bytesio_and_marks_unavailable_fields(self) -> None:
        replay = _parse_mr_stream(
            io.BytesIO(_legacy_replay((4 << 16) | (4 << 8))),
            "constructed-v4.mr",
        )

        self.assertEqual(replay.format, "mr")
        self.assertEqual(replay.mode, 0)
        self.assertEqual(replay.mods, ["Flip", "Const"])
        self.assertEqual(replay.judge_level, 2)
        self.assertIsNone(replay.player_name)
        self.assertIsNone(replay.user_id)
        self.assertIsNone(replay.pro_judge)
        self.assertIsNone(replay.custom_judge)
        self.assertIsNone(replay.judge_settings)
        self.assertIsNone(replay.timestamp)
        self.assertEqual(
            replay.missing_fields,
            [
                "player_name",
                "user_id",
                "timestamp",
                "pro_judge",
                "custom_judge",
                "judge_settings",
            ],
        )
        self.assertEqual(
            [
                (record.time, record.cells[0].kind, record.cells[0].value)
                for record in replay.records
            ],
            [(120, "input_down", 3), (240, "input_up", 3)],
        )

    def test_version_five_mr_reads_score_frames(self) -> None:
        replay = _parse_mr_stream(
            io.BytesIO(_legacy_replay(5 << 16)),
            "constructed-v5.mr",
        )

        self.assertEqual(replay.client_version, 5 << 16)
        self.assertEqual(len(replay.records), 3)
        self.assertEqual(replay.records[-1].time, 360)
        self.assertEqual(
            replay.records[-1].cells[0].value,
            {"score": 5000, "combo": 20, "acc": 98.5, "hp": 0.75},
        )

    def test_mrv_rejects_truncated_protobuf(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            replay_path = Path(temporary_directory) / "broken.mrv"
            replay_path.write_bytes(b"\x80")

            with self.assertRaisesRegex(FormatError, "Invalid .mrv protobuf"):
                parse_replay(replay_path)

    def test_mr_rejects_truncated_stream(self) -> None:
        with self.assertRaisesRegex(FormatError, "Truncated .mr replay"):
            _parse_mr_stream(io.BytesIO(b"\x05\x00"))

    def test_parser_rejects_unsupported_extension(self) -> None:
        with self.assertRaisesRegex(FormatError, "Unsupported replay extension"):
            parse_replay(Path("replay.osr"))


if __name__ == "__main__":
    unittest.main()
