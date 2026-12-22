from __future__ import annotations

import lzma
import json
import hashlib
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.app.adapters.malody import MalodyFormatError, parse_mc_chart, parse_mc_chart_archive
from backend.app.adapters.osu import ReplayFormatError, parse_osr, parse_osu_chart, parse_osu_chart_text
from backend.app.baka_toolkit import BakaToolkit, BakaToolkitError
from backend.app.fingerprints import (
    FileChangedDuringReadError,
    content_fingerprint,
    file_revision,
    verify_file_revision,
)
from backend.app.store import Store


def _osu_string(value: str) -> bytes:
    if not value:
        return b"\x00"
    encoded = value.encode("utf-8")
    length = len(encoded)
    prefix = bytearray([0x0B])
    while True:
        byte = length & 0x7F
        length >>= 7
        prefix.append(byte | (0x80 if length else 0))
        if not length:
            break
    return bytes(prefix) + encoded


def _osu_chart_text(circle_size: str = "4", hit_objects: list[str] | None = None) -> str:
    objects = hit_objects or ["64,192,1000,1,0,"]
    return "\n".join([
        "osu file format v14",
        "[General]",
        "Mode:3",
        "[Difficulty]",
        f"CircleSize:{circle_size}",
        "OverallDifficulty:7",
        "[HitObjects]",
        *objects,
    ])


class OsuAdapterTests(unittest.TestCase):
    def test_osu_chart_requires_mania_4k_and_keeps_timing_points(self) -> None:
        text = "\n".join([
            "osu file format v14",
            "[General]",
            "Mode:3",
            "[Difficulty]",
            "CircleSize:4",
            "OverallDifficulty:7",
            "[TimingPoints]",
            "0,500,4,2,0,100,1,0",
            "2000,400,4,2,0,100,1,0",
            "[HitObjects]",
            "64,192,1000,1,0,",
            "448,192,2200,128,0,3200:0:0:0:0:",
        ])
        chart = parse_osu_chart_text(text)
        self.assertEqual(len(chart["notes"]), 2)
        self.assertEqual(chart["notes"][0]["lane"], 0)
        self.assertEqual(chart["notes"][1]["kind"], "hold")
        self.assertEqual(chart["timing_points"][1]["bpm"], 150)

        with self.assertRaisesRegex(ReplayFormatError, "Mode"):
            parse_osu_chart_text(text.replace("Mode:3", "Mode:0"))
        with self.assertRaisesRegex(ReplayFormatError, "4K"):
            parse_osu_chart_text(text.replace("CircleSize:4", "CircleSize:7"))

    def test_osu_chart_requires_integer_four_key_count(self) -> None:
        chart = parse_osu_chart_text(_osu_chart_text(circle_size="4.0"))
        self.assertEqual(chart["key_count"], 4)

        for circle_size in ("4.5", "3.9", "NaN", "Infinity"):
            with self.subTest(circle_size=circle_size):
                with self.assertRaisesRegex(ReplayFormatError, "CircleSize"):
                    parse_osu_chart_text(_osu_chart_text(circle_size=circle_size))

    def test_osu_chart_maps_playfield_lane_boundaries_without_clamping(self) -> None:
        boundary_cases = (
            (0, 0),
            (127.999, 0),
            (128, 1),
            (256, 2),
            (384, 3),
            (511.999, 3),
        )
        for x, expected_lane in boundary_cases:
            with self.subTest(x=x):
                chart = parse_osu_chart_text(
                    _osu_chart_text(hit_objects=[f"{x},192,1000,1,0,"])
                )
                self.assertEqual(chart["notes"][0]["lane"], expected_lane)

        for x in (-0.001, 512, float("nan"), float("inf")):
            with self.subTest(x=x):
                with self.assertRaisesRegex(ReplayFormatError, "lane x"):
                    parse_osu_chart_text(
                        _osu_chart_text(hit_objects=[f"{x},192,1000,1,0,"])
                    )

    def test_osu_chart_rejects_unsupported_hitobject_types(self) -> None:
        for object_type in (0, 2, 8, 17, 129):
            with self.subTest(object_type=object_type):
                with self.assertRaisesRegex(ReplayFormatError, "HitObject type"):
                    parse_osu_chart_text(
                        _osu_chart_text(
                            hit_objects=[f"64,192,1000,{object_type},0,"]
                        )
                    )

        chart = parse_osu_chart_text(
            _osu_chart_text(hit_objects=[
                "64,192,1000,5,0,",
                "192,192,2000,128,0,3000:0:0:0:0:",
            ])
        )
        self.assertEqual([note["kind"] for note in chart["notes"]], ["tap", "hold"])

    def test_osu_chart_normalizes_unsorted_hitobjects_deterministically(self) -> None:
        same_time_types = [1, 5, 1, 5, 1, 5, 1, 5, 1, 5, 1]
        text = "\n".join([
            "osu file format v14",
            "[General]",
            "Mode:3",
            "[Difficulty]",
            "CircleSize:4",
            "[HitObjects]",
            "448,192,2000,1,0,",
            *[f"64,192,1000,{object_type},0," for object_type in same_time_types],
            "192,192,1000,128,0,1500:0:0:0:0:",
        ])
        notes = parse_osu_chart_text(text)["notes"]
        self.assertEqual(len(notes), 13)
        self.assertEqual(
            [(note["start_ms"], note["lane"], note["kind"]) for note in notes],
            [(1000, 0, "tap")] * len(same_time_types)
            + [(1000, 1, "hold"), (2000, 3, "tap")],
        )
        self.assertEqual(
            [note["object_type"] for note in notes[:len(same_time_types)]],
            same_time_types,
        )
        self.assertEqual([note["id"] for note in notes], [f"osu-{index}" for index in range(13)])
        self.assertEqual(notes[len(same_time_types)]["end_ms"], 1500)
        chart_text = parse_osu_chart_text(text)["osu_text"]
        normalized_hitobjects = chart_text.split("[HitObjects]\n", 1)[1].strip().splitlines()
        self.assertEqual(
            [line.split(",")[2] for line in normalized_hitobjects],
            ["1000"] * 12 + ["2000"],
        )

    def test_osu_chart_rejects_non_finite_note_times(self) -> None:
        for timestamp in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(field="start", timestamp=timestamp):
                with self.assertRaisesRegex(ReplayFormatError, "start time must be finite"):
                    parse_osu_chart_text(
                        _osu_chart_text(hit_objects=[f"64,192,{timestamp},1,0,"])
                    )
            with self.subTest(field="hold end", timestamp=timestamp):
                with self.assertRaisesRegex(ReplayFormatError, "end time must be finite"):
                    parse_osu_chart_text(
                        _osu_chart_text(
                            hit_objects=[f"64,192,1000,128,0,{timestamp}:0:0:0:0:"]
                        )
                    )

    def test_osr_header_and_frames_parse(self) -> None:
        frame_data = "0|0|0|0,100|1|0|0,100|0|0|0,-12345|0|0|0,"
        replay_body = lzma.compress(frame_data.encode("utf-8"))
        data = bytearray()
        data.extend(struct.pack("<B", 3))
        data.extend(struct.pack("<i", 20260101))
        data.extend(_osu_string("a" * 32))
        data.extend(_osu_string("Player"))
        data.extend(_osu_string("score hash"))
        data.extend(struct.pack("<6h", 1, 0, 0, 0, 0, 0))
        data.extend(struct.pack("<i", 1000))
        data.extend(struct.pack("<hB", 1, 0))
        data.extend(struct.pack("<i", 0))
        data.extend(_osu_string(""))
        data.extend(struct.pack("<Q", 638000000000000000))
        data.extend(struct.pack("<i", len(replay_body)))
        data.extend(replay_body)
        data.extend(struct.pack("<q", 42))

        with tempfile.TemporaryDirectory() as temporary:
            replay_path = Path(temporary) / "test.osr"
            replay_path.write_bytes(data)
            replay = parse_osr(replay_path)

        self.assertEqual(replay["player_name"], "Player")
        self.assertEqual(replay["mode"], 3)
        self.assertEqual(replay["score_id"], 42)
        self.assertEqual(
            [
                (frame["time_ms"], frame["keys"], frame["pressed"], frame["released"])
                for frame in replay["frames"]
            ],
            [(0, 0, 0, 0), (100, 1, 1, 0), (200, 0, 0, 1)],
        )
        self.assertEqual(
            [frame["replay_keys"] for frame in replay["frames"]],
            [0, 0, 0],
        )

    def test_osr_rejects_non_mania(self) -> None:
        data = b"\x00"
        with tempfile.TemporaryDirectory() as temporary:
            replay_path = Path(temporary) / "std.osr"
            replay_path.write_bytes(data)
            with self.assertRaises(ReplayFormatError):
                parse_osr(replay_path)


class OsuChartMd5ReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.chart_path = Path(temporary.name) / "chart.osu"
        self.replay_path = Path(temporary.name) / "replay.osr"
        self.chart_bytes = _osu_chart_text().encode("utf-8")
        self.chart_path.write_bytes(self.chart_bytes)
        self.chart_md5 = hashlib.md5(self.chart_bytes).hexdigest()
        chart = SimpleNamespace(
            status="OK", column_count=4, GameMode="3", od=7.0, process=Mock(),
        )
        self.replay = SimpleNamespace(
            status="OK", game_mode=3, beatmap_hash=self.chart_md5, process=Mock(),
        )
        self.match = {"status": "OK", "matched_events": [{"action": "HIT", "delta": 0}]}
        self.toolkit = BakaToolkit()
        self.toolkit.modules = Mock(return_value={
            "osu_file": Mock(return_value=chart),
            "osr_file": Mock(return_value=self.replay),
            "ruleset_file": Mock(return_value=SimpleNamespace(status="OK")),
            "match_notes_and_presses": Mock(return_value=self.match),
        })
        self.toolkit._validate_ruleset_template_snapshot = Mock()
        self.toolkit.fingerprint = Mock(return_value="test-fingerprint")

    def test_alignment_reuses_parsed_chart_md5_and_still_checks_pairing(self) -> None:
        chart = parse_osu_chart(self.chart_path)
        self.assertEqual(chart["chart_hash"], self.chart_md5)
        with patch(
            "backend.app.adapters.osu.hashlib.md5",
            side_effect=AssertionError("parsed chart MD5 must be reused"),
        ):
            first = self.toolkit.align_osu_replay(self.chart_path, self.replay_path)
            second = self.toolkit.align_osu_replay(
                self.chart_path, self.replay_path.with_name("second.osr"),
            )
            self.replay.beatmap_hash = "0" * 32
            with self.assertRaisesRegex(BakaToolkitError, "beatmap MD5 does not match"):
                self.toolkit.align_osu_replay(self.chart_path, self.replay_path)
        self.assertEqual(first, second)
        self.assertIs(first["match"], self.match)

    def test_alignment_hashes_unparsed_chart_once_for_multiple_replays(self) -> None:
        with patch("backend.app.adapters.osu.hashlib.md5", wraps=hashlib.md5) as md5:
            first = self.toolkit.align_osu_replay(self.chart_path, self.replay_path)
            second = self.toolkit.align_osu_replay(
                self.chart_path, self.replay_path.with_name("second.osr"),
            )
        md5.assert_called_once_with()
        self.assertEqual(first, second)

    def test_supplied_chart_md5_keeps_pairing_check_and_alignment_output(self) -> None:
        expected = self.toolkit.align_osu_replay(self.chart_path, self.replay_path)
        with patch(
            "backend.app.baka_toolkit._md5",
            side_effect=AssertionError("supplied chart MD5 must be reused"),
        ):
            actual = self.toolkit.align_osu_replay(
                self.chart_path, self.replay_path, chart_md5=self.chart_md5.upper(),
            )
            with self.assertRaisesRegex(BakaToolkitError, "beatmap MD5 does not match"):
                self.toolkit.align_osu_replay(
                    self.chart_path, self.replay_path, chart_md5="0" * 32,
                )
        self.assertEqual(actual, expected)

    def test_alignment_invalidates_md5_after_same_size_edit_with_restored_mtime(self) -> None:
        parse_osu_chart(self.chart_path)
        original_stat = self.chart_path.stat()
        replacement = self.chart_bytes.replace(b"1000", b"2000")
        replacement_md5 = hashlib.md5(replacement).hexdigest()
        self.chart_path.write_bytes(replacement)
        os.utime(self.chart_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        with patch("backend.app.adapters.osu.hashlib.md5", wraps=hashlib.md5) as md5:
            with self.assertRaisesRegex(BakaToolkitError, "beatmap MD5 does not match"):
                self.toolkit.align_osu_replay(self.chart_path, self.replay_path)
            self.replay.beatmap_hash = replacement_md5
            result = self.toolkit.align_osu_replay(self.chart_path, self.replay_path)
        md5.assert_called_once_with()
        self.assertIs(result["match"], self.match)

    def test_chart_changed_during_parse_does_not_cache_stale_md5(self) -> None:
        replacement = self.chart_bytes.replace(b"1000", b"2000")

        def parse_and_replace(text: str) -> dict:
            self.chart_path.write_bytes(replacement)
            return parse_osu_chart_text(text)

        with patch("backend.app.adapters.osu.parse_osu_chart_text", side_effect=parse_and_replace):
            chart = parse_osu_chart(self.chart_path)
        self.assertEqual(chart["chart_hash"], self.chart_md5)
        with self.assertRaisesRegex(BakaToolkitError, "beatmap MD5 does not match"):
            self.toolkit.align_osu_replay(self.chart_path, self.replay_path)


class MalodyChartAdapterTests(unittest.TestCase):
    def test_mc_parsers_can_skip_adapter_fingerprint_when_pipeline_already_has_it(self) -> None:
        chart_bytes = json.dumps({
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 2}],
        }, separators=(",", ":")).encode("utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "chart.mc"
            chart_path.write_bytes(chart_bytes)
            archive_path = root / "chart.mc_"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("chart.mc", chart_bytes)

            with patch(
                "backend.app.adapters.malody.hashlib.sha256",
                side_effect=AssertionError("pipeline already has the file fingerprint"),
            ):
                chart = parse_mc_chart(chart_path, include_file_fingerprint=False)
                archive_chart = parse_mc_chart_archive(archive_path, include_file_fingerprint=False)

        self.assertNotIn("file_fingerprint", chart)
        self.assertNotIn("file_fingerprint", archive_chart)
        self.assertEqual(chart["chart_hash"], hashlib.md5(chart_bytes).hexdigest())
        self.assertEqual(archive_chart["chart_hash"], hashlib.md5(chart_bytes).hexdigest())

    def test_mc_archive_parses_single_inner_chart_and_keeps_inner_md5(self) -> None:
        chart_bytes = json.dumps({
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 2}],
        }, separators=(",", ":")).encode("utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "cached-chart.mc_"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("cached-chart.mc", chart_bytes)
            archive_bytes = archive_path.read_bytes()
            chart = parse_mc_chart_archive(archive_path)

        self.assertEqual(chart["chart_hash"], hashlib.md5(chart_bytes).hexdigest())
        self.assertEqual(chart["file_fingerprint"], hashlib.sha256(archive_bytes).hexdigest())
        self.assertEqual(chart["key_count"], 4)
        self.assertEqual(chart["notes"][0]["lane"], 2)

    def test_mc_archive_requires_exactly_one_inner_chart(self) -> None:
        chart_bytes = b'{"meta":{},"time":[],"note":[]}'
        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "multiple.mc_"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("first.mc", chart_bytes)
                archive.writestr("second.mc", chart_bytes)
            with self.assertRaisesRegex(MalodyFormatError, r"exactly one \.mc chart"):
                parse_mc_chart_archive(archive_path)

    def test_mc_archive_normalizes_corrupt_deflate_stream(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "corrupt.mc_"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("chart.mc", b'{"meta":{},"time":[],"note":[]}' * 100)
            archive_bytes = bytearray(archive_path.read_bytes())
            local_header = archive_bytes.index(b"PK\x03\x04")
            name_length = struct.unpack_from("<H", archive_bytes, local_header + 26)[0]
            extra_length = struct.unpack_from("<H", archive_bytes, local_header + 28)[0]
            compressed_length = struct.unpack_from("<I", archive_bytes, local_header + 18)[0]
            compressed_start = local_header + 30 + name_length + extra_length
            archive_bytes[compressed_start + compressed_length // 2] ^= 0xFF
            archive_path.write_bytes(archive_bytes)

            with self.assertRaises(MalodyFormatError):
                parse_mc_chart_archive(archive_path)

    def test_mc_archive_normalizes_unsupported_compression(self) -> None:
        chart_bytes = b'{"meta":{"mode":0,"mode_ext":{"column":4}},"time":[],"note":[]}'
        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "unsupported-compression.mc_"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("chart.mc", chart_bytes)
            archive_bytes = bytearray(archive_path.read_bytes())
            local_header = archive_bytes.index(b"PK\x03\x04")
            central_header = archive_bytes.index(b"PK\x01\x02")
            struct.pack_into("<H", archive_bytes, local_header + 8, 99)
            struct.pack_into("<H", archive_bytes, central_header + 10, 99)
            archive_path.write_bytes(archive_bytes)

            with self.assertRaisesRegex(MalodyFormatError, "Cannot read Malody .mc_ archive"):
                parse_mc_chart_archive(archive_path)

    def test_mc_chart_conversion_keeps_timing_and_note_ids(self) -> None:
        chart_data = {
            "meta": {"mode": 0, "mode_ext": {"column": 4}, "song": {"title": "Timing"}},
            "time": [
                {"beat": [0, 0, 1], "bpm": 120},
                {"beat": [4, 0, 1], "bpm": 150},
            ],
            "note": [
                {"beat": [0, 0, 1], "column": 0},
                {"beat": [4, 0, 1], "column": 3},
                {"beat": [5, 0, 1], "endbeat": [6, 0, 1], "column": 2},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            chart_path = Path(temporary) / "chart.mc"
            chart_path.write_text(json.dumps(chart_data), encoding="utf-8")
            chart = parse_mc_chart(chart_path)

        self.assertEqual(chart["notes"][0]["id"], "mc-0")
        self.assertEqual(chart["notes"][0]["beat_denominator"], 1)
        self.assertEqual(chart["main_bpm"], 120)
        self.assertAlmostEqual(chart["notes"][1]["start_ms"], 2000)
        self.assertAlmostEqual(chart["notes"][2]["start_ms"], 2400)
        self.assertEqual(chart["timing_points"][1]["bpm"], 150)
        self.assertIn("2000.000000,400.000000000", chart["osu_text"])
        self.assertIn("448,192,2000,1,0,", chart["osu_text"])

    def test_classifier_origin_maps_normalized_text_back_to_chart_time(self) -> None:
        chart_data = {
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120, "delay": -1500}],
            "note": [
                {"beat": [0, 0, 1], "column": 0},
                {"beat": [4, 0, 1], "column": 3},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            chart_path = Path(temporary) / "offset.mc"
            chart_path.write_text(json.dumps(chart_data), encoding="utf-8")
            chart = parse_mc_chart(chart_path)

        self.assertEqual(chart["notes"][0]["start_ms"], -3000)
        self.assertIn("64,192,0,1,0,", chart["osu_text"])
        self.assertEqual(chart["classifier_origin_ms"], -3000)

    def test_mc_first_timing_point_delay_matches_client_offset(self) -> None:
        chart_data = {
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 180, "delay": 114.700409}],
            "note": [{"beat": [2, 0, 1], "column": 1}],
        }
        with tempfile.TemporaryDirectory() as temporary:
            chart_path = Path(temporary) / "first-delay.mc"
            chart_path.write_text(json.dumps(chart_data), encoding="utf-8")
            chart = parse_mc_chart(chart_path)

        note_time = chart["notes"][0]["start_ms"]
        self.assertAlmostEqual(note_time, 2 * 114.700409 + 2 * 60000 / 180)
        self.assertEqual(round(note_time) - 865, 31)

    def test_mc_chart_rejects_non_key_or_non_four_key(self) -> None:
        chart_data = {
            "meta": {"mode": 3, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 0}],
        }
        with tempfile.TemporaryDirectory() as temporary:
            chart_path = Path(temporary) / "chart.mc"
            chart_path.write_text(json.dumps(chart_data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Key 4K"):
                parse_mc_chart(chart_path)

    def test_mc_chart_accepts_two_integer_fraction_form_and_invalid_tap_endbeat(self) -> None:
        chart_data = {
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 1], "bpm": 120}],
            "note": [
                {"beat": [3, 2], "endbeat": [5, 2], "column": 2},
                {"beat": [0, 1], "endbeat": [0, 0, 0], "column": 3},
                {"type": 1, "beat": [1, 1], "sound": "sample.wav"},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            chart_path = Path(temporary) / "fraction.mc"
            chart_path.write_text(json.dumps(chart_data), encoding="utf-8")
            chart = parse_mc_chart(chart_path)

        self.assertEqual(len(chart["notes"]), 2)
        self.assertEqual(chart["notes"][0]["lane"], 3)
        self.assertEqual(chart["notes"][0]["kind"], "tap")
        self.assertAlmostEqual(chart["notes"][1]["start_ms"], 750)
        self.assertAlmostEqual(chart["notes"][1]["end_ms"], 1250)
        self.assertEqual(chart["notes"][1]["kind"], "hold")

    def test_mc_chart_rejects_invalid_structure_and_lossy_numeric_values(self) -> None:
        valid_chart = {
            "meta": {"mode": 0, "mode_ext": {"column": 4}},
            "time": [{"beat": [0, 0, 1], "bpm": 120}],
            "note": [{"beat": [0, 0, 1], "column": 0}],
        }
        invalid_charts = [
            [],
            {**valid_chart, "meta": []},
            {**valid_chart, "meta": {"mode": 0, "mode_ext": []}},
            {**valid_chart, "time": [None]},
            {**valid_chart, "note": [None]},
            {
                **valid_chart,
                "meta": {"mode": 0.5, "mode_ext": {"column": 4}},
            },
            {
                **valid_chart,
                "meta": {"mode": 0, "mode_ext": {"column": 4.9}},
            },
            {**valid_chart, "note": [{"beat": [0, 0, 1], "column": 1.5}]},
            {**valid_chart, "note": [{"beat": [0.5, 0, 1], "column": 0}]},
            {**valid_chart, "time": [{"beat": [0, 0, 1], "bpm": float("nan")}]},
            {
                **valid_chart,
                "time": [{"beat": [0, 0, 1], "bpm": 120, "delay": float("inf")}],
            },
            {**valid_chart, "meta": {"mode": 0, "mode_ext": {"column": 4}, "song": {"bpm": float("inf")}}},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            chart_path = Path(temporary) / "invalid.mc"
            for index, chart_data in enumerate(invalid_charts):
                with self.subTest(index=index):
                    chart_path.write_text(json.dumps(chart_data), encoding="utf-8")
                    with self.assertRaises(MalodyFormatError):
                        parse_mc_chart(chart_path)

            chart_path.write_text(
                json.dumps(valid_chart).replace("120", "NaN"),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(MalodyFormatError, "non-standard JSON number"):
                parse_mc_chart(chart_path)


class FileFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        strict_fingerprint_mode = patch.dict(
            os.environ,
            {"MALODY_METRICS_TRUST_CACHED_FILE_INDEX": "0"},
        )
        strict_fingerprint_mode.start()
        self.addCleanup(strict_fingerprint_mode.stop)

    def test_fingerprint_is_stable_for_unchanged_content_and_invalidates_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            sample = root / "input.osu"
            sample.write_bytes(b"unchanged")
            expected_first = hashlib.sha256(b"unchanged").hexdigest()
            first = content_fingerprint(store, sample)
            second = content_fingerprint(store, sample)
            self.assertEqual(first, expected_first)
            self.assertEqual(second, expected_first)

            sample.write_bytes(b"changed-content")
            changed = content_fingerprint(store, sample)
            self.assertEqual(changed, hashlib.sha256(b"changed-content").hexdigest())
            self.assertNotEqual(changed, first)
            store.close()

    def test_fingerprint_hashes_replaced_content_with_restored_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            sample = root / "input.osu"
            original_content = b"first"
            replacement_content = b"other"
            sample.write_bytes(original_content)
            original_stat = sample.stat()
            try:
                original_fingerprint = content_fingerprint(store, sample)

                sample.write_bytes(replacement_content)
                os.utime(
                    sample,
                    ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
                )

                replacement_fingerprint = content_fingerprint(store, sample)

                self.assertEqual(sample.stat().st_size, original_stat.st_size)
                self.assertEqual(sample.stat().st_mtime_ns, original_stat.st_mtime_ns)
                self.assertEqual(
                    original_fingerprint,
                    hashlib.sha256(original_content).hexdigest(),
                )
                self.assertEqual(
                    replacement_fingerprint,
                    hashlib.sha256(replacement_content).hexdigest(),
                )
                self.assertNotEqual(replacement_fingerprint, original_fingerprint)
            finally:
                store.close()

    def test_file_revision_detects_change_during_parse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sample = Path(temporary) / "input.osu"
            sample.write_bytes(b"original")
            revision = file_revision(sample)
            sample.write_bytes(b"changed")
            with self.assertRaises(FileChangedDuringReadError):
                verify_file_revision(sample, revision)


if __name__ == "__main__":
    unittest.main()
