from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from backend.app.scanner import _exclusion_reason
from backend.formats import parse_replay, parse_replay_dict, parse_replay_metadata_dict


def _varint(value: int) -> bytes:
    value = int(value)
    output = bytearray()
    while value > 0x7F:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def _proto_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _proto_bytes(field: int, value: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def _cstring(value: str) -> bytes:
    encoded = value.encode("ascii")
    return struct.pack("<i", len(encoded)) + encoded


class MalodyReplayFormatTests(unittest.TestCase):
    def test_mrv_keeps_record_and_cell_order_without_claiming_hit_index_is_note_id(self) -> None:
        hit = _proto_int(1, 2) + _proto_int(2, 1) + _proto_int(3, 34)
        record = (
            _proto_int(1, 1234)
            + _proto_int(2, 7)
            + _proto_bytes(3, _proto_int(1, 2))
            + _proto_bytes(3, _proto_bytes(31, hit))
        )
        score = (
            _proto_int(1, 0)
            + _proto_int(2, 0)
            + _proto_int(4, 2)
            + _proto_int(7, 1)
            + _proto_int(16, 0)
        )
        message = (
            _proto_bytes(1, b"Chart")
            + _proto_bytes(5, b"0123456789abcdef0123456789abcdef")
            + _proto_bytes(6, b"Player")
            + _proto_int(7, 12345)
            + _proto_bytes(8, score)
            + _proto_bytes(9, record)
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "record.mrv"
            path.write_bytes(message)
            replay = parse_replay(path)

        serialized = replay.to_dict()
        self.assertEqual(serialized["random_seed"], 0)
        self.assertTrue(serialized["has_random_seed"])
        self.assertEqual(replay.player_name, "Player")
        self.assertEqual(replay.user_id, 12345)
        self.assertEqual(replay.mode, 0)
        self.assertEqual(replay.judge_level, 2)
        self.assertEqual(replay.score_summary["best"], 1)
        self.assertEqual(serialized["records"][0]["time"], 1234)
        self.assertEqual(serialized["records"][0]["index"], 7)
        self.assertEqual(serialized["records"][0]["cells"][0]["kind"], "indexed_down")
        hit_cell = serialized["records"][0]["cells"][1]
        self.assertEqual(hit_cell["value"]["index"], 2)
        self.assertIsNone(hit_cell["value"]["lane"])

    def test_mrv_metadata_parser_keeps_identity_without_normalizing_cells(self) -> None:
        hit = _proto_int(1, 2) + _proto_int(2, 1) + _proto_int(3, 34)
        record = _proto_int(1, 1234) + _proto_int(2, 7) + _proto_bytes(3, _proto_bytes(31, hit))
        message = (
            _proto_bytes(5, b"0123456789abcdef0123456789abcdef")
            + _proto_bytes(6, b"Player")
            + _proto_int(7, 12345)
            + _proto_bytes(9, record)
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "metadata.mrv"
            path.write_bytes(message)
            metadata = parse_replay_metadata_dict(path)
            full = parse_replay_dict(path)

        self.assertEqual(metadata["chart_hash"], full["chart_hash"])
        self.assertEqual(metadata["player_name"], full["player_name"])
        self.assertEqual(metadata["user_id"], full["user_id"])
        self.assertEqual(metadata["random_seed"], full["random_seed"])
        self.assertEqual(metadata["records"], [])
        self.assertEqual(len(full["records"]), 1)

    def test_mrv_random_seed_field_11_is_exposed_in_replay_and_dict(self) -> None:
        seed = 123456789
        message = (
            _proto_bytes(5, b"0123456789abcdef0123456789abcdef")
            + _proto_int(11, seed)
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "random-seed.mrv"
            path.write_bytes(message)
            replay = parse_replay(path)
            replay_dict = parse_replay_dict(path)

        self.assertEqual(replay.random_seed, seed)
        self.assertEqual(replay.to_dict()["random_seed"], seed)
        self.assertEqual(replay_dict["random_seed"], seed)

    def test_legacy_mr_exposes_missing_identity_and_judgement_metadata(self) -> None:
        replay_version = 5 << 16
        payload = (
            _cstring("mr format head")
            + struct.pack("<I", replay_version)
            + _cstring("0123456789abcdef0123456789abcdef")
            + _cstring("Hard")
            + _cstring("Chart")
            + _cstring("Artist")
            + struct.pack("<9I", 1, 0, 1, 0, 0, 0, 0, 0, 2)
            + _cstring("mr data")
            + struct.pack("<i", 1)
            + struct.pack("<q", 0)
            + struct.pack("<iBB", 1000, 1, 0)
            + struct.pack("<i", 0)
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "legacy.mr"
            path.write_bytes(payload)
            replay = parse_replay(path)

        self.assertEqual(replay.format, "mr")
        self.assertIsNone(replay.player_name)
        self.assertIsNone(replay.user_id)
        self.assertIsNone(replay.pro_judge)
        self.assertEqual(
            replay.score_summary,
            {
                "score": 1,
                "combo": 0,
                "best": 1,
                "cool": 0,
                "good": 0,
                "miss": 0,
                "mode": 0,
                "mods": 0,
                "judge_level": 2,
            },
        )
        self.assertIn("player_name", replay.missing_fields)
        self.assertEqual(replay.records[0].cells[0].kind, "input_down")

    def test_unknown_mod_bits_are_preserved_and_rejected(self) -> None:
        score = (
            _proto_int(1, 0)
            + _proto_int(2, 1 << 20)
            + _proto_int(4, 2)
            + _proto_int(16, 0)
        )
        message = (
            _proto_bytes(5, b"0123456789abcdef0123456789abcdef")
            + _proto_bytes(6, b"Player")
            + _proto_bytes(8, score)
            + _proto_int(13, 0x06070C)
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "unknown-mod.mrv"
            path.write_bytes(message)
            replay = parse_replay(path).to_dict()

        replay["source"] = "malody"
        self.assertIn("Unknown(0x100000)", replay["mods"])
        self.assertEqual(_exclusion_reason(replay), "包含不支持的 Mod")

    def test_unknown_mrv_cell_payload_is_preserved(self) -> None:
        unknown_cell = _proto_int(99, 13)
        message = _proto_bytes(9, _proto_bytes(3, unknown_cell))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "unknown-cell.mrv"
            path.write_bytes(message)
            replay = parse_replay(path)

        self.assertEqual(replay.records[0].cells[0].kind, "unknown")
        self.assertEqual(replay.records[0].cells[0].value, {"99": 13})

    def test_malody_client_version_and_judgement_metadata_do_not_exclude_replay(self) -> None:
        replay = {
            "source": "malody",
            "format": "mrv",
            "mode": 0,
            "player_name": "Version Test Player",
            "client_version": 0x06072B,
            "score_summary": {
                "judge_level": 2,
                "pro_judge": False,
            },
            "pro_judge": False,
            "custom_judge": "",
            "judge_settings": None,
            "mods": [],
        }
        self.assertIsNone(_exclusion_reason(replay))


if __name__ == "__main__":
    unittest.main()
