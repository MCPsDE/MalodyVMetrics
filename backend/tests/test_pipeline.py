from __future__ import annotations

import hashlib
import json
import lzma
import sqlite3
import tempfile
import unittest
import shutil
import struct
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.app.adapters.osu_stable import OSU_STABLE_ALIGNMENT_RULE_VERSION
from backend.app.modules import ModuleRegistry
from backend.app.module_runtime import parser_cache_key
from backend.app.node_worker import NodeAlgorithmWorker, NodeWorkerRequestError
from backend.app.alignment import ReplayAlignmentError
from backend.app.malody_mods import (
    MALODY_MOD_TRANSFORM_VERSION,
    malody_mod_transform_cache_identity,
    prepare_malody_mod_chart,
)
from backend.app.pipeline import (
    _AnalysisCacheBatch,
    _AnalysisTraceMap,
    _AnalysisTraceWriteBatch,
    _ChartParseLRU,
    _ChunkedCachePrefetch,
    _DiskBackedSequence,
    _ResumeCacheStore,
    _build_dimension_layout,
    _cached_stage,
    _cached_alignment_stage,
    _hydrate_fragment_for_joined_scoring,
    _dimension_values,
    _accuracy_for_fragment,
    _accuracy_cache_key,
    _difficulty_cache_contract,
    _difficulty_for_notes,
    _fragment_cache,
    _load_scoring_layout,
    _trace_chart_dimensions,
    _fragment_observations,
    _classifier_osu_text,
    _recompute_joined,
    _select_for_dimension,
    _replay_scoring_is_complete,
    _fragment_trace_id,
    _restore_selection_checkpoint_records,
    _stream_trace_bucket_selection,
    _selected_player_items,
    _exclude_blacklisted_replays,
    _warm_builtin_difficulty_cache,
    _parameter_values,
    _render_notes_at_origin,
    _scorable_note_count,
    _apply_malody_transformed_hold_tail_rule,
    _digest,
    _restore_cached_alignment_item,
    _restore_traced_alignment_item,
    _stage_cache_key,
    _transformed_chart_fingerprint,
    _cached_malody_mod_chart,
    _complete_chart_transform_payload,
    _load_chart_transform,
    _stream_trace_bucket_selections,
    _summarize_aligned_replays,
    _accuracy_prefetch_alignment_key,
    _validate_segmenter_output,
    _merge_traced_dimensions,
    _validate_scanned_replay,
    _validate_alignment_coverage,
    _validate_custom_module_parameters,
    _load_replay,
    run_player_analysis,
)
from backend.app.baka_toolkit import BakaToolkit
from backend.app.algorithms import TimeInterval
from backend.app.store import CACHE_MISS, Store

_BAKA_SOURCE_ROOT = BakaToolkit().source_root
_REWORK_SOURCE_ROOT = NodeAlgorithmWorker().source_root


def _varint(value: int) -> bytes:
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


def _osu_string(value: str) -> bytes:
    if not value:
        return b"\0"
    encoded = value.encode("utf-8")
    length = len(encoded)
    prefix = bytearray([0x0B])
    while True:
        byte = length & 0x7F
        length >>= 7
        prefix.append(byte | (0x80 if length else 0))
        if not length:
            return bytes(prefix) + encoded


def _osu_test_replay(chart_hash: str, note_count: int) -> bytes:
    frames: list[tuple[int, int]] = [(0, 0)]
    for index in range(note_count):
        note_time = 1000 + index * 500
        key_mask = 1 << (index % 2)
        frames.extend(((note_time, key_mask), (note_time + 50, 0)))
    frame_text: list[str] = []
    previous_time = 0
    for time_ms, key_mask in frames:
        frame_text.append(f"{time_ms - previous_time}|{key_mask}|0|0")
        previous_time = time_ms
    frame_text.append("-12345|0|0|0")
    compressed = lzma.compress(",".join(frame_text).encode("ascii"))
    output = bytearray()
    output.extend(struct.pack("<B", 3))
    output.extend(struct.pack("<i", 20260101))
    output.extend(_osu_string(chart_hash))
    output.extend(_osu_string("Pipeline Mania"))
    output.extend(_osu_string("score hash"))
    output.extend(struct.pack("<6h", 0, 0, 0, note_count, 0, 0))
    output.extend(struct.pack("<i", 1_000_000))
    output.extend(struct.pack("<hB", note_count, 1))
    output.extend(struct.pack("<i", 0))
    output.extend(_osu_string(""))
    output.extend(struct.pack("<Q", 638000000000000000))
    output.extend(struct.pack("<i", len(compressed)))
    output.extend(compressed)
    output.extend(struct.pack("<q", 1001))
    return bytes(output)


def _custom_test_replay(chart_hash: str, note_count: int) -> bytes:
    score = (
        _proto_int(1, 0)
        + _proto_int(2, 0)
        + _proto_int(4, 2)
        + _proto_int(7, note_count)
        + _proto_int(16, 0)
    )
    records = []
    for index in range(note_count):
        lane = index % 4
        event_time = index * 200
        timing = (1 << 1) | (1 << 5) | (1 << 26)
        hit_note = _proto_int(1, lane) + _proto_int(2, 1) + _proto_int(3, timing)
        down_record = (
            _proto_int(1, event_time)
            + _proto_int(2, index * 2)
            + _proto_bytes(3, _proto_int(1, lane))
            + _proto_bytes(3, _proto_bytes(31, hit_note))
        )
        up_record = (
            _proto_int(1, event_time + 50)
            + _proto_int(2, index * 2 + 1)
            + _proto_bytes(3, _proto_int(2, lane))
        )
        records.extend((_proto_bytes(9, down_record), _proto_bytes(9, up_record)))
    return (
        _proto_bytes(5, chart_hash.encode("ascii"))
        + _proto_bytes(6, b"Pipeline Player")
        + _proto_int(7, 42)
        + _proto_bytes(8, score)
        + b"".join(records)
        + _proto_int(13, 0x06070C)
    )


def _legacy_test_replay(
    chart_hash: str,
    note_lanes: list[int],
    keycodes_by_lane: list[int],
) -> bytes:
    client_version = 0x06070C
    key_events: list[tuple[int, int, int]] = []
    for index, lane in enumerate(note_lanes):
        event_time = index * 500
        keycode = keycodes_by_lane[lane]
        key_events.extend(((event_time, 1, keycode), (event_time + 50, 2, keycode)))
    score = [
        len(note_lanes) * 1000,
        len(note_lanes),
        len(note_lanes),
        0,
        0,
        0,
        0,
        0,
        2,
    ]
    payload = bytearray()
    for value in ("mr format head",):
        encoded = value.encode("ascii")
        payload.extend(len(encoded).to_bytes(4, "little", signed=True))
        payload.extend(encoded)
    payload.extend(struct.pack("<I", client_version))
    for value in (chart_hash, "4K", "Legacy", "Artist"):
        encoded = value.encode("ascii")
        payload.extend(len(encoded).to_bytes(4, "little", signed=True))
        payload.extend(encoded)
    payload.extend(struct.pack("<9I", *score))
    marker = b"mr data"
    payload.extend(len(marker).to_bytes(4, "little", signed=True))
    payload.extend(marker)
    payload.extend(struct.pack("<i", len(key_events)))
    payload.extend(struct.pack("<q", 0))
    for event in key_events:
        payload.extend(struct.pack("<iBB", *event))
    payload.extend(struct.pack("<i", 0))
    return bytes(payload)


class PipelineValidationTests(unittest.TestCase):
    def test_rc_accuracy_prefetch_reuses_alignment_key_without_building_observations(self) -> None:
        with patch("backend.app.pipeline._fragment_observations_from_index") as build_observations:
            key = _accuracy_prefetch_alignment_key(
                [{"id": "tap-1"}],
                {},
                "alignment-cache-key",
                "RC",
            )

        self.assertEqual(key, "alignment-cache-key")
        build_observations.assert_not_called()

    def test_ln_accuracy_prefetch_keeps_missed_head_tail_alignment_policy(self) -> None:
        observations_by_note = {
            "hold-1": [
                {
                    "note_id": "hold-1", "kind": "hold_head", "time_ms": 100.0,
                    "matched": False, "delta_ms": None, "event_time_ms": None,
                },
                {
                    "note_id": "hold-1", "kind": "hold_tail", "time_ms": 500.0,
                    "matched": False, "delta_ms": None, "event_time_ms": None,
                    "scorable": False, "missing_reason": "hold_head_missed",
                },
            ],
        }

        key = _accuracy_prefetch_alignment_key(
            [{"id": "hold-1"}],
            observations_by_note,
            "alignment-cache-key",
            "LN",
        )

        self.assertNotEqual(key, "alignment-cache-key")

    def test_resume_dimension_metadata_can_be_restored_from_trace(self) -> None:
        dimensions: dict[str, dict[str, Any]] = {}
        chart_trace = {
            "stages": {
                "labels": {
                    "dimensions": [
                        {"dimension_id": "rc-total", "label": "RC", "level": "total", "scope": "RC"},
                        {"dimension_id": "rc-stream", "label": "Stream", "level": "major", "scope": "RC"},
                        {"dimension_id": "rc-stream-sub-abc", "label": "Jumpstream", "level": "sub", "scope": "RC"},
                    ],
                },
            },
        }

        _merge_traced_dimensions(dimensions, chart_trace)
        _merge_traced_dimensions(dimensions, chart_trace)

        self.assertEqual(dimensions["rc-total"]["parent_id"], None)
        self.assertEqual(dimensions["rc-stream"]["parent_id"], "rc-total")
        self.assertEqual(dimensions["rc-stream-sub-abc"]["parent_id"], "rc-stream")
        self.assertEqual(len(dimensions), 3)

    def test_new_fragment_trace_ids_avoid_hash_and_resume_ids_remain_compatible(self) -> None:
        chart_fingerprint = "chart-fingerprint"
        replay_path = str(Path("replays") / "sample.mrv")
        template_id = "rc-stream:0:4"
        replay_trace_key = "00000001:0123456789abcdef"

        new_id = _fragment_trace_id(
            chart_fingerprint,
            replay_path,
            template_id,
            replay_trace_key,
            "composite-v1",
        )
        self.assertEqual(new_id, f"{replay_trace_key}:{template_id}")
        self.assertEqual(
            _fragment_trace_id(
                chart_fingerprint,
                replay_path,
                template_id,
                replay_trace_key,
                "legacy-sha256-v1",
            ),
            _digest([chart_fingerprint, replay_path, template_id])[:24],
        )

    def test_selected_player_items_excludes_blacklisted_sha_before_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            blocked_sha = "a" * 64
            allowed_sha = "b" * 64
            store.set_replay_blacklist(blocked_sha, "manual exclusion")
            scan = {
                "items": [
                    {"player_key": "player-1", "eligible": True, "replay_hash": blocked_sha},
                    {"player_key": "player-1", "eligible": True, "replay_hash": allowed_sha},
                ],
            }
            selected = list(_selected_player_items(scan, {"key": "player-1"}))
            selected, excluded = _exclude_blacklisted_replays(store, selected)
            self.assertEqual([item["replay_hash"] for item in selected], [allowed_sha])
            self.assertEqual(excluded, [blocked_sha])
            store.close()

    def test_fractional_note_times_keep_tap_and_hold_types_for_fixed_density(self) -> None:
        text = _render_notes_at_origin(
            [
                {
                    "id": "short-hold",
                    "lane": 0,
                    "start_ms": 10.1,
                    "end_ms": 10.4,
                    "kind": "hold",
                },
                {
                    "id": "tap",
                    "lane": 1,
                    "start_ms": 11.7,
                    "end_ms": 11.7,
                    "kind": "tap",
                },
            ],
            origin_ms=10.1,
            overall_difficulty=8.0,
        )
        self.assertIn("64,192,0,128,0,1:", text)
        self.assertIn("192,192,2,1,0,", text)

    def test_malody_classifier_text_restores_note_types_after_millisecond_rounding(self) -> None:
        notes = [
            {
                "id": "tap",
                "lane": 0,
                "start_ms": 10.2,
                "end_ms": 10.2,
                "kind": "tap",
            },
            {
                "id": "short-hold",
                "lane": 1,
                "start_ms": 11.2,
                "end_ms": 11.4,
                "kind": "hold",
            },
        ]
        generated_text = _render_notes_at_origin(notes, 10.0, 8.0)
        classifier_text = _classifier_osu_text({
            "source": "malody",
            "notes": notes,
            "osu_text": generated_text,
        })
        hit_objects = classifier_text.split("[HitObjects]\n", 1)[1].strip().splitlines()

        self.assertEqual(hit_objects, [
            "64,192,0,1,0,",
            "192,192,1,128,0,2:0:0:0:0:",
        ])

    def test_non_malody_classifier_text_remains_unchanged(self) -> None:
        osu_text = "[HitObjects]\n64,192,1000,1,0,"
        self.assertEqual(
            _classifier_osu_text({"source": "osu", "osu_text": osu_text}),
            osu_text,
        )

    def test_submillisecond_ln_alone_keeps_a_convertible_classifier_object(self) -> None:
        text = _render_notes_at_origin(
            [{
                "id": "short-hold",
                "lane": 0,
                "start_ms": 100.1,
                "end_ms": 100.4,
                "kind": "hold",
            }],
            origin_ms=100.0,
            overall_difficulty=8.0,
        )
        hit_objects = text.split("[HitObjects]\n", 1)[1].strip().splitlines()
        self.assertEqual(hit_objects, ["64,192,0,128,0,1:0:0:0:0:"])

    def test_alignment_rejects_custom_delta_that_disagrees_with_event_time(self) -> None:
        from backend.app.pipeline import _validate_alignment_coverage
        from backend.app.alignment import ReplayAlignmentError

        chart = {
            "notes": [{
                "id": "tap-1",
                "lane": 0,
                "start_ms": 1000.0,
                "end_ms": 1000.0,
                "kind": "tap",
            }],
        }
        alignment = {
            "observations": [{
                "note_id": "tap-1",
                "lane": 0,
                "kind": "tap",
                "time_ms": 1000.0,
                "event_time_ms": 990.0,
                "delta_ms": 50.0,
                "matched": True,
            }],
            "hold_tails": [],
        }

        with self.assertRaisesRegex(ReplayAlignmentError, "delta 与谱面时间"):
            _validate_alignment_coverage(alignment, chart)

        alignment["observations"][0]["delta_ms"] = 11.0
        with self.assertRaisesRegex(ReplayAlignmentError, "delta 与谱面时间"):
            _validate_alignment_coverage(alignment, chart)

        alignment["observations"][0]["time_ms"] = 1001.0
        alignment["observations"][0]["delta_ms"] = 11.0
        with self.assertRaisesRegex(ReplayAlignmentError, "谱面 note 不匹配"):
            _validate_alignment_coverage(alignment, chart)

        alignment["observations"][0].update({
            "time_ms": 1000.0,
            "delta_ms": None,
            "matched": False,
        })
        with self.assertRaisesRegex(ReplayAlignmentError, "未命中观测"):
            _validate_alignment_coverage(alignment, chart)

    def test_malody_alignment_uses_integer_judgement_clock(self) -> None:
        from backend.app.pipeline import _validate_alignment_coverage
        from backend.app.alignment import ReplayAlignmentError

        chart = {
            "source": "malody",
            "notes": [{
                "id": "tap-1",
                "lane": 0,
                "start_ms": 1000.4,
                "end_ms": 1000.4,
                "kind": "tap",
            }],
        }
        alignment = {
            "observations": [{
                "note_id": "tap-1",
                "lane": 0,
                "kind": "tap",
                "time_ms": 1000.0,
                "event_time_ms": 990.0,
                "delta_ms": 10.0,
                "matched": True,
            }],
            "hold_tails": [],
        }

        _validate_alignment_coverage(alignment, chart, alignment_source="malody")

        alignment["observations"][0]["time_ms"] = 1000.4
        alignment["observations"][0]["delta_ms"] = 10.4
        with self.assertRaisesRegex(ReplayAlignmentError, "谱面 note 不匹配"):
            _validate_alignment_coverage(alignment, chart)

    def test_malody_replay_alignment_uses_integer_clock_for_imported_osu_chart(self) -> None:
        chart = {
            "source": "osu",
            "notes": [{
                "id": "hold-1",
                "lane": 0,
                "start_ms": 1000.4,
                "end_ms": 2000.4,
                "kind": "hold",
            }],
        }
        alignment = {
            "source": "malody",
            "observations": [{
                "note_id": "hold-1",
                "lane": 0,
                "kind": "hold_head",
                "time_ms": 1000.0,
                "event_time_ms": 990.0,
                "delta_ms": 10.0,
                "matched": True,
            }],
            "hold_tails": [{
                "note_id": "hold-1",
                "lane": 0,
                "kind": "hold_tail",
                "time_ms": 2000.0,
                "event_time_ms": 1990.0,
                "delta_ms": 10.0,
                "matched": True,
            }],
        }

        _validate_alignment_coverage(alignment, chart, alignment_source="malody")

    def test_custom_module_choice_parameters_reject_boolean_numeric_aliases(self) -> None:
        from backend.app.pipeline import _validate_custom_module_parameters

        schema = {"mode": {"type": "choice", "values": [1], "default": 1}}
        self.assertEqual(_validate_custom_module_parameters(schema, {"mode": 1}), {"mode": 1})
        with self.assertRaisesRegex(ValueError, "不在允许的选项"):
            _validate_custom_module_parameters(schema, {"mode": True})

    def test_joined_fusion_preserves_fragment_timing_and_blank_edges(self) -> None:
        selected = [
            {
                "id": "first",
                "start_ms": 1000.0,
                "duration_seconds": 5.0,
                "overall_difficulty": 8.0,
                "chart_fingerprint": "chart-a",
                "notes": [
                    {"id": "hold", "lane": 0, "start_ms": 1200.0, "end_ms": 3000.0},
                    {"id": "tap", "lane": 1, "start_ms": 3600.0, "end_ms": 3600.0},
                ],
                "observations": [{"note_id": "hold", "kind": "hold_head", "matched": True, "delta_ms": 0.0}],
            },
            {
                "id": "second",
                "start_ms": 10000.0,
                "duration_seconds": 6.0,
                "overall_difficulty": 8.0,
                "chart_fingerprint": "chart-b",
                "notes": [
                    {"id": "hold", "lane": 2, "start_ms": 11000.0, "end_ms": 11000.0},
                ],
                "observations": [{"note_id": "hold", "kind": "tap", "matched": True, "delta_ms": -10.0}],
            },
        ]
        seen: dict[str, Any] = {}

        def calculate_difficulty(payload: dict[str, Any]) -> dict[str, float]:
            seen["notes"] = payload["notes"]
            seen["duration_ms"] = payload["duration_ms"]
            return {"rcValue": 8.0, "lnValue": 12.0}

        def calculate_accuracy(payload: dict[str, Any]) -> float:
            seen["observations"] = payload["observations"]
            return 0.9

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            score = _recompute_joined(
                store=store,
                node_worker=None,
                node_fingerprint="test-node",
                selected=selected,
                scope="RC",
                miss_window=100,
                difficulty_calculator=calculate_difficulty,
                difficulty_module_identity={"id": "test-difficulty", "version": "1"},
                accuracy_calculator=calculate_accuracy,
                accuracy_module_identity={"id": "test-accuracy", "version": "1"},
            )
            store.close()

        self.assertEqual([note["start_ms"] for note in seen["notes"]], [200.0, 2600.0, 6000.0])
        self.assertEqual(seen["notes"][0]["end_ms"], 2000.0)
        self.assertEqual(seen["duration_ms"], 11000.0)
        self.assertEqual(
            [note["id"] for note in seen["notes"]],
            ["joined-0-0", "joined-0-1", "joined-1-0"],
        )
        self.assertEqual(
            [observation["note_id"] for observation in seen["observations"]],
            ["joined-0-0", "joined-1-0"],
        )
        self.assertEqual(
            [observation["source_note_id"] for observation in seen["observations"]],
            ["hold", "hold"],
        )
        self.assertAlmostEqual(score, 7.578947368421053)

    def test_joined_fusion_rejects_out_of_range_custom_accuracy(self) -> None:
        selected = [{
            "id": "fragment",
            "start_ms": 0.0,
            "duration_seconds": 6.0,
            "overall_difficulty": 8.0,
            "chart_fingerprint": "chart",
            "notes": [{"id": "note", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0}],
            "observations": [{
                "note_id": "note",
                "kind": "tap",
                "matched": True,
                "delta_ms": 0.0,
            }],
        }]

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                with self.assertRaisesRegex(ValueError, r"\[0, 1\]"):
                    _recompute_joined(
                        store=store,
                        node_worker=None,
                        node_fingerprint="test-node",
                        selected=selected,
                        scope="RC",
                        miss_window=100,
                        difficulty_calculator=lambda _: {"rcValue": 8.0, "lnValue": 0.0},
                        difficulty_module_identity={"id": "test-difficulty", "version": "1"},
                        accuracy_calculator=lambda _: 1.01,
                        accuracy_module_identity={"id": "test-accuracy", "version": "1"},
                    )
            finally:
                store.close()

    def test_note_weight_counts_a_hold_head_and_tail_as_one_note(self) -> None:
        observations = [
            {"note_id": "hold-1", "kind": "hold_head"},
            {"note_id": "hold-1", "kind": "hold_tail"},
            {"note_id": "tap-1", "kind": "tap"},
        ]

        self.assertEqual(_scorable_note_count(observations), 2)

    def test_rc_total_is_parent_interval_union_and_ignores_unclassified_ranges(self) -> None:
        dimensions = _build_dimension_layout([
            {"family": "Stream", "subtype": "Rolls", "start_ms": 0, "end_ms": 10000},
            {"family": "Chordstream", "subtype": "Brackets", "start_ms": 5000, "end_ms": 15000},
            {"family": "Jacks", "subtype": None, "start_ms": 20000, "end_ms": 30000},
        ])
        rc_total = dimensions["rc-total"]["intervals"]
        self.assertEqual(rc_total, [TimeInterval(0, 15000), TimeInterval(20000, 30000)])
        self.assertNotIn("unclassified", dimensions)
        self.assertEqual(dimensions["rc-stream"]["intervals"], [TimeInterval(0, 10000)])

    def test_custom_segmenter_must_preserve_exact_interval_notes_and_blank_edges(self) -> None:
        notes = [
            {"id": "first", "lane": 0, "start_ms": 1100.0, "end_ms": 1100.0},
            {"id": "second", "lane": 1, "start_ms": 1800.0, "end_ms": 1800.0},
        ]
        result = _validate_segmenter_output(
            [{
                "note_ids": ["first", "second"],
                "start_ms": 1000.0,
                "end_ms": 2000.0,
            }],
            notes,
            TimeInterval(1000.0, 2000.0),
        )
        self.assertEqual(result[0]["start_ms"], 1000.0)
        self.assertEqual(result[0]["end_ms"], 2000.0)
        self.assertEqual([note["id"] for note in result[0]["notes"]], ["first", "second"])

        with self.assertRaisesRegex(ValueError, "segmenter"):
            _validate_segmenter_output(
                [{"note_ids": ["first"], "start_ms": 1000.0, "end_ms": 1200.0}],
                notes,
                TimeInterval(1000.0, 2000.0),
            )

    def test_custom_segmenter_rejects_overlapping_time_ranges(self) -> None:
        notes = [
            {"id": "first", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
            {"id": "second", "lane": 1, "start_ms": 2500.0, "end_ms": 2500.0},
        ]
        with self.assertRaisesRegex(ValueError, "区间不得重叠"):
            _validate_segmenter_output(
                [
                    {"note_ids": ["first"], "start_ms": 0.0, "end_ms": 3000.0},
                    {"note_ids": ["second"], "start_ms": 2000.0, "end_ms": 4000.0},
                ],
                notes,
                TimeInterval(0.0, 4000.0),
            )

    def test_custom_segmenter_must_split_note_gaps_over_threshold(self) -> None:
        notes = [
            {"id": "first", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
            {"id": "second", "lane": 1, "start_ms": 4000.0, "end_ms": 4000.0},
        ]
        with self.assertRaisesRegex(ValueError, "超过空档阈值"):
            _validate_segmenter_output(
                [{"note_ids": ["first", "second"], "start_ms": 0.0, "end_ms": 5000.0}],
                notes,
                TimeInterval(0.0, 5000.0),
                break_gap_seconds=2.0,
            )

        preserved_gap = _validate_segmenter_output(
            [
                {"note_ids": ["first"], "start_ms": 0.0, "end_ms": 2500.0},
                {"note_ids": ["second"], "start_ms": 2500.0, "end_ms": 5000.0},
            ],
            notes,
            TimeInterval(0.0, 5000.0),
            break_gap_seconds=2.0,
        )
        self.assertEqual(len(preserved_gap), 2)

    def test_custom_segmenter_gap_validation_respects_active_hold_notes(self) -> None:
        notes = [
            {"id": "hold", "lane": 0, "start_ms": 0.0, "end_ms": 10000.0},
            {"id": "tap-first", "lane": 1, "start_ms": 500.0, "end_ms": 500.0},
            {"id": "tap-second", "lane": 2, "start_ms": 7001.0, "end_ms": 7001.0},
        ]
        result = _validate_segmenter_output(
            [{
                "note_ids": ["hold", "tap-first", "tap-second"],
                "start_ms": 0.0,
                "end_ms": 11000.0,
            }],
            notes,
            TimeInterval(0.0, 11000.0),
            break_gap_seconds=2.0,
        )
        self.assertEqual(len(result), 1)

    def test_custom_segmenter_preserves_long_inter_fragment_blank(self) -> None:
        notes = [
            {"id": "first", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
            {"id": "second", "lane": 1, "start_ms": 3001.0, "end_ms": 3001.0},
        ]
        preserved = _validate_segmenter_output(
            [
                {"note_ids": ["first"], "start_ms": 0.0, "end_ms": 2000.5},
                {"note_ids": ["second"], "start_ms": 2000.5, "end_ms": 4000.0},
            ],
            notes,
            TimeInterval(0.0, 4000.0),
        )
        self.assertEqual(len(preserved), 2)
        self.assertEqual(preserved[0]["end_ms"], 2000.5)
        self.assertEqual(preserved[1]["start_ms"], 2000.5)

    def test_analysis_thresholds_budgets_and_accuracy_windows_are_configurable(self) -> None:
        self.assertEqual(
            _parameter_values({"parameters": {}})["joined_od_weight_by"],
            "notes",
        )
        parameters = _parameter_values({
            "parameters": {
                "min_accuracy": 92,
                "break_gap_seconds": 2.5,
                "min_segment_seconds": 4,
                "burst_max_seconds": 12,
                "regular_max_seconds": 36,
                "difficulty_od": 7.5,
                "miss_windows_ms": [50, 200],
                "weight_by": "notes",
                "joined_od_weight_by": "duration",
                "budgets": {
                    "sub": {"burst": 80, "regular": 400, "endurance": 600},
                    "parent": {"burst": 250, "regular": 800, "endurance": 1200},
                },
            },
        })
        self.assertEqual(parameters["miss_windows"], (50, 200))
        self.assertEqual(parameters["weight_by"], "notes")
        self.assertEqual(parameters["joined_od_weight_by"], "duration")
        self.assertEqual(parameters["burst_max_seconds"], 12)
        self.assertEqual(parameters["regular_max_seconds"], 36)
        self.assertEqual(parameters["difficulty_od"], 7.5)
        self.assertEqual(parameters["budgets"]["parent"]["endurance"], 1200)

    def test_joined_fusion_od_weighting_is_configurable(self) -> None:
        selected = [
            {
                "id": "short-low-od",
                "start_ms": 0.0,
                "duration_seconds": 5.0,
                "overall_difficulty": 2.0,
                "chart_fingerprint": "chart-a",
                "notes": [{"id": "a", "lane": 0, "start_ms": 0.0, "end_ms": 0.0}],
                "observations": [{"note_id": "a", "kind": "tap", "matched": True, "delta_ms": 0.0}],
            },
            {
                "id": "long-high-od",
                "start_ms": 0.0,
                "duration_seconds": 20.0,
                "overall_difficulty": 10.0,
                "chart_fingerprint": "chart-b",
                "notes": [
                    {"id": "b1", "lane": 1, "start_ms": 0.0, "end_ms": 0.0},
                    {"id": "b2", "lane": 2, "start_ms": 1000.0, "end_ms": 1000.0},
                    {"id": "b3", "lane": 3, "start_ms": 2000.0, "end_ms": 2000.0},
                ],
                "observations": [{"note_id": "b1", "kind": "tap", "matched": True, "delta_ms": 0.0}],
            },
        ]
        observed_ods: list[float] = []

        def calculate_difficulty(payload: dict[str, Any]) -> dict[str, float]:
            observed_ods.append(float(payload["overall_difficulty"]))
            return {"rcValue": float(payload["overall_difficulty"]), "lnValue": 0.0}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            common = {
                "store": store,
                "node_worker": None,
                "node_fingerprint": "test-node",
                "selected": selected,
                "scope": "RC",
                "miss_window": 100,
                "difficulty_calculator": calculate_difficulty,
                "difficulty_module_identity": {"id": "capture-od", "version": "1"},
                "accuracy_calculator": lambda _: 1.0,
                "accuracy_module_identity": {"id": "perfect-accuracy", "version": "1"},
            }
            note_weighted = _recompute_joined(**common, od_weight_by="notes")
            duration_weighted = _recompute_joined(**common, od_weight_by="duration")
            store.close()

        self.assertAlmostEqual(note_weighted or 0.0, 8.0)
        self.assertAlmostEqual(duration_weighted or 0.0, 8.4)
        self.assertEqual(observed_ods, [8.0, 8.4])

    def test_analysis_rejects_empty_or_unsupported_accuracy_windows(self) -> None:
        for windows in ([], [75], [100.5], [True]):
            with self.subTest(windows=windows), self.assertRaisesRegex(ValueError, "参数格式|Miss 窗口"):
                _parameter_values({"parameters": {"miss_windows_ms": windows}})

    def test_analysis_rejects_unsupported_joined_od_weighting(self) -> None:
        with self.assertRaisesRegex(ValueError, "拼接重算 OD 加权"):
            _parameter_values({"parameters": {"joined_od_weight_by": "score"}})

    def test_analysis_rejects_non_finite_and_boolean_numeric_parameters_early(self) -> None:
        invalid_parameters = (
            {"min_accuracy": float("nan")},
            {"break_gap_seconds": float("inf")},
            {"min_segment_seconds": True},
            {"budgets": {"sub": {"burst": float("nan")}}},
        )
        for parameters in invalid_parameters:
            with self.subTest(parameters=parameters), self.assertRaisesRegex(ValueError, "无效|有限|非有限"):
                _parameter_values({"parameters": parameters})

    def test_missing_note_observation_fails_closed(self) -> None:
        chart = {
            "notes": [
                {"id": "tap-1", "kind": "tap"},
                {"id": "tap-2", "kind": "tap"},
            ],
        }
        alignment = {
            "observations": [
                {"note_id": "tap-1", "matched": True, "delta_ms": 0},
            ],
            "hold_tails": [],
        }
        with self.assertRaisesRegex(ReplayAlignmentError, "不完整"):
            _validate_alignment_coverage(alignment, chart)

    def test_every_hold_tail_requires_an_explicit_observation(self) -> None:
        chart = {
            "notes": [
                {"id": "hold-1", "kind": "hold"},
            ],
        }
        alignment = {
            "observations": [
                {"note_id": "hold-1", "matched": True, "delta_ms": 0},
            ],
            "hold_tails": [],
        }
        with self.assertRaisesRegex(ReplayAlignmentError, "hold 尾部"):
            _validate_alignment_coverage(alignment, chart)

    def test_plugin_parameters_are_typed_and_range_checked(self) -> None:
        schema = {
            "window_ms": {"type": "choice", "values": [50, 100, 200], "default": 100},
            "scale": {"type": "number", "min": 0.0, "max": 2.0, "default": 1.0},
            "enabled": {"type": "boolean", "default": True},
        }
        values = _validate_custom_module_parameters(schema, {"window_ms": 50, "scale": 1.5})
        self.assertEqual(values, {"window_ms": 50, "scale": 1.5, "enabled": True})
        with self.assertRaisesRegex(ValueError, "选项"):
            _validate_custom_module_parameters(schema, {"window_ms": 75})
        with self.assertRaisesRegex(ValueError, "未声明"):
            _validate_custom_module_parameters(schema, {"unknown": 1})

    def test_scanned_replay_fingerprint_and_player_identity_are_rechecked(self) -> None:
        replay = {
            "source": "osu",
            "player_name": "Alice",
            "player_key": "osu:name:alice",
            "mode": 3,
            "mods": 0,
        }
        item = {
            "source": "osu",
            "player_key": "osu:name:alice",
            "replay_hash": "sha-current",
        }
        player = {"key": "osu:name:alice"}
        _validate_scanned_replay(item, replay, "sha-current", player)

        with self.assertRaisesRegex(ReplayAlignmentError, "发生变化"):
            _validate_scanned_replay(item, replay, "sha-changed", player)

        changed_player = {**replay, "player_name": "Bob"}
        with self.assertRaisesRegex(ReplayAlignmentError, "玩家身份"):
            _validate_scanned_replay(item, changed_player, "sha-current", player)

        changed_mods = {**replay, "mods": 1}
        with self.assertRaisesRegex(ReplayAlignmentError, "纳入规则"):
            _validate_scanned_replay(item, changed_mods, "sha-current", player)

    def test_manual_player_merge_selects_only_listed_original_keys(self) -> None:
        scan = {"items": [
            {"eligible": True, "player_key": "malody:name:TestPlayerA", "source": "malody", "replay_hash": "sha-1"},
            {"eligible": True, "player_key": "malody:name:TestPlayerA", "source": "malody", "replay_hash": "sha-1"},
            {"eligible": True, "player_key": "malody:name:TestPlayerB", "source": "malody", "replay_hash": "sha-2"},
            {"eligible": True, "player_key": "malody:name:legacyplayer", "source": "malody", "replay_hash": "sha-3"},
            {"eligible": True, "player_key": "malody:name:other", "source": "malody", "replay_hash": "sha-4"},
            {"eligible": True, "player_key": "osu:name:TestPlayerA", "source": "osu", "replay_hash": "sha-5"},
            {"eligible": True, "player_key": "osu:name:TestPlayerA", "source": "osu", "replay_hash": "sha-5"},
        ]}
        player = {
            "key": "manual-merge:test",
            "identity_selection": "manual",
            "original_player_keys": [
                "malody:name:TestPlayerA",
                "malody:name:TestPlayerB",
                "osu:name:TestPlayerA",
            ],
        }

        selected = _selected_player_items(scan, player)

        self.assertEqual(
            [item["player_key"] for item in selected],
            ["malody:name:TestPlayerA", "malody:name:TestPlayerB", "osu:name:TestPlayerA"],
        )
        self.assertEqual(
            [item["replay_hash"] for item in selected],
            ["sha-1", "sha-2", "sha-5"],
        )

    def test_manual_player_merge_rechecks_replay_original_identity(self) -> None:
        replay = {
            "source": "malody",
            "player_name": "TestPlayer",
            "user_id": 42,
            "format": "mrv",
            "mode": 0,
            "mods": 0,
        }
        item = {
            "source": "malody",
            "player_key": "malody:id:42:name:TestPlayerB",
            "replay_hash": "sha-current",
        }
        player = {
            "key": "manual-merge:test",
            "identity_selection": "manual",
            "original_player_keys": ["malody:id:42:name:TestPlayerB", "malody:id:43:name:other"],
        }

        _validate_scanned_replay(item, replay, "sha-current", player)

        changed_replay = {**replay, "user_id": 99}
        with self.assertRaisesRegex(ReplayAlignmentError, "手动合并的所选身份"):
            _validate_scanned_replay(item, changed_replay, "sha-current", player)

        unselected_alias = {**replay, "player_name": "Other"}
        with self.assertRaisesRegex(ReplayAlignmentError, "手动合并的所选身份"):
            _validate_scanned_replay(item, unselected_alias, "sha-current", player)


class StreamingDimensionSelectionTests(unittest.TestCase):
    def test_aligned_replay_metadata_is_summarized_in_one_pass(self) -> None:
        class SinglePass:
            def __init__(self, rows: list[dict[str, Any]]) -> None:
                self.rows = rows
                self.iterations = 0

            def __iter__(self):
                self.iterations += 1
                if self.iterations > 1:
                    raise AssertionError("aligned replay summary must traverse the queue once")
                yield from self.rows

        queue = SinglePass([
            {
                "item": {
                    "source": "malody", "format": "mrv", "client_version": 321,
                    "legacy_confirmation": {"miss_window_rule": "custom"},
                    "identity_source": "replay", "replay_hash": "a" * 64,
                },
                "alignment_module": {"id": "malody-align", "version": "2"},
                "playback_rate": 0.8,
            },
            {
                "item": {
                    "source": "malody", "format": "mr", "client_version": 321,
                    "legacy_confirmation": {"miss_window_rule": "custom"},
                    "identity_source": "manual", "replay_hash": "b" * 64,
                    "player_key": "player", "player_name": "Player", "user_id": "id",
                },
                "alignment_module": {"id": "malody-align", "version": "2"},
                "playback_rate": 0.6,
            },
            {
                "item": {"source": "osu", "format": "osr", "game_version": 2026},
                "alignment_module": {"id": "osu-align", "version": "3"},
                "playback_rate": 1.0,
            },
        ])

        summary = _summarize_aligned_replays(queue)

        self.assertEqual(queue.iterations, 1)
        self.assertEqual(summary["aligned_replay_count"], 3)
        self.assertEqual(summary["source_types"], ["malody", "osu"])
        self.assertEqual(summary["malody_replay_count"], 2)
        self.assertEqual(summary["non_1x_replay_count"], 2)
        self.assertEqual(summary["playback_rates"], {0.8: 1, 0.6: 1})
        self.assertEqual(summary["sources"]["malody"]["alignment_module"]["id"], "malody-align")
        self.assertEqual(summary["sources"]["malody"]["client_versions"], {321})
        self.assertEqual(summary["sources"]["malody"]["legacy_miss_window_rules"], {"custom"})
        self.assertEqual(summary["sources"]["osu"]["game_versions"], {2026})
        self.assertEqual(summary["manually_attributed_legacy_replays"], [{
            "replay_sha256": "b" * 64,
            "player_key": "player",
            "player_name": "Player",
            "user_id": "id",
            "confirmation": {"miss_window_rule": "custom"},
        }])

    def test_selection_checkpoint_restores_dimensions_and_compact_replay_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            storage_id = "selection-checkpoint"
            store.put_analysis_trace_records(storage_id, "chart", [
                ("chart-a", {
                    "stages": {
                        "labels": {"dimensions": [{
                            "dimension_id": "rc-stream",
                            "label": "Stream",
                            "level": "major",
                            "scope": "RC",
                        }]},
                    },
                }),
            ])
            store.put_analysis_trace_records(storage_id, "replay", [
                ("good", {
                    "status": "completed",
                    "source": "malody",
                    "format": "mrv",
                    "replay_sha256": "a" * 64,
                    "chart_ref": "chart-a",
                    "stages": {"alignment": {
                        "module": {"id": "alignment"},
                        "playback_rate": 0.8,
                    }},
                }),
                ("blocked-replay", {
                    "status": "excluded",
                    "replay_sha256": "b" * 64,
                    "rejection": {"stage": "input_filter", "reason": "global_replay_blacklist"},
                }),
                ("blocked-chart", {
                    "status": "excluded",
                    "replay_sha256": "c" * 64,
                    "rejection": {"stage": "input_filter", "reason": "global_chart_blacklist"},
                }),
                ("vibro", {
                    "status": "excluded",
                    "replay_sha256": "d" * 64,
                    "rejection": {"stage": "classification", "reason": "Vibro 标签谱面"},
                }),
                ("invalid", {
                    "status": "rejected",
                    "replay_sha256": "e" * 64,
                    "rejection": {"stage": "alignment", "reason": "无法对齐"},
                }),
            ])
            dimensions = {}
            aligned = _DiskBackedSequence(Path(temporary), "compact-aligned-")
            try:
                restored = _restore_selection_checkpoint_records(
                    store,
                    storage_id,
                    {"name": "Player"},
                    dimensions,
                    aligned,
                )
                aligned_items = list(aligned)
            finally:
                aligned.close()
                store.close()

        self.assertEqual(dimensions["rc-stream"]["scope"], "RC")
        self.assertEqual(len(aligned_items), 1)
        self.assertEqual(aligned_items[0]["trace_replay_key"], "good")
        self.assertEqual(aligned_items[0]["playback_rate"], 0.8)
        self.assertEqual(restored["policy_excluded_replays"], 1)
        self.assertEqual(restored["replay_rejection_count"], 1)
        self.assertEqual(restored["blacklisted_hashes"], ["b" * 64])
        self.assertEqual(restored["chart_blocked_hashes"], ["c" * 64])

    def test_disk_backed_replay_queue_is_reiterable_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            queue = _DiskBackedSequence(Path(temporary), "analysis-queue-")
            queue_directory = Path(queue._temporary_directory.name)
            try:
                for index in range(600):
                    queue.append({"index": index, "replay": f"replay-{index}.mrv"})

                self.assertEqual(len(queue), 600)
                self.assertEqual(next(iter(queue)), {"index": 0, "replay": "replay-0.mrv"})
                self.assertEqual(list(queue)[-1], {"index": 599, "replay": "replay-599.mrv"})
            finally:
                queue.close()

            self.assertFalse(queue_directory.exists())

    def test_difficulty_uses_prefetched_cache_without_single_key_read(self) -> None:
        class NoReadStore:
            def get_cache(self, stage: str, cache_key: str) -> Any:
                raise AssertionError("prefetched difficulty cache should avoid individual reads")

        notes = [{
            "id": "tap",
            "lane": 0,
            "kind": "tap",
            "start_ms": 100.0,
            "end_ms": 100.0,
        }]
        module_identity = {"id": "test-difficulty", "version": "1.0.0"}
        inputs, module, parameters = _difficulty_cache_contract(
            notes, 100.0, 8.0, "chart", "worker", None, module_identity, 100.0,
        )
        cache_key = _stage_cache_key("difficulty", inputs, module, parameters)
        result = _difficulty_for_notes(
            NoReadStore(),
            None,
            notes,
            100.0,
            8.0,
            "chart",
            "worker",
            module_identity=module_identity,
            end_ms=200.0,
            prefetched_cache={cache_key: {"rcValue": 6.5, "lnValue": 0.25}},
        )
        self.assertEqual(result, {"rcValue": 6.5, "lnValue": 0.25})

    def test_difficulty_cache_contract_uses_compact_fragment_identity(self) -> None:
        notes = [
            {"id": "note-a", "lane": 0, "start_ms": 100.0, "end_ms": 100.0},
            {"id": "note-b", "lane": 1, "start_ms": 200.0, "end_ms": 300.0},
        ]
        inputs, _, _ = _difficulty_cache_contract(
            notes,
            100.0,
            8.0,
            "chart-fingerprint",
            "node-fingerprint",
            None,
            None,
            200.0,
        )
        self.assertEqual(inputs["note_ids"], ["note-a", "note-b"])
        self.assertEqual(inputs["note_count"], 2)
        self.assertNotIn("notes", inputs)

    def test_builtin_difficulty_cache_is_warmed_through_batched_node_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")

            class BatchWorker:
                MAX_BATCH_SIZE = 32

                def __init__(self) -> None:
                    self.batches: list[list[tuple[str, str, dict[str, Any] | None]]] = []

                def request_batch(self, requests):
                    self.batches.append(list(requests))
                    return [{"rcValue": 7.0, "lnValue": 0.0} for _ in requests]

                def request(self, *args, **kwargs):
                    raise AssertionError("prewarmed difficulty should not issue individual requests")

            worker = BatchWorker()
            chart_fingerprint = "chart-fingerprint"
            node_fingerprint = "node-fingerprint"
            notes = [
                {"id": "note-1", "lane": 0, "kind": "tap", "start_ms": 1000.0, "end_ms": 1000.0},
                {"id": "note-2", "lane": 1, "kind": "tap", "start_ms": 2000.0, "end_ms": 2000.0},
            ]
            dimensions = {"rc-stream": {"id": "rc-stream"}}
            fragments = {"rc-stream": [{
                "duration_class": "regular",
                "note_ids": ["note-1", "note-2"],
                "start_ms": 1000.0,
                "end_ms": 2000.0,
            }]}
            try:
                warmed = _warm_builtin_difficulty_cache(
                    store,
                    worker,
                    {"notes": notes},
                    chart_fingerprint,
                    dimensions,
                    fragments,
                    8.0,
                    node_fingerprint,
                )
                result = _difficulty_for_notes(
                    store,
                    worker,
                    notes,
                    1000.0,
                    8.0,
                    chart_fingerprint,
                    node_fingerprint,
                    end_ms=2000.0,
                )
            finally:
                store.close()

        self.assertEqual(warmed, 1)
        self.assertEqual(len(worker.batches), 1)
        self.assertEqual(len(worker.batches[0]), 1)
        self.assertEqual(result, {"rcValue": 7.0, "lnValue": 0.0})

    def test_sqlite_stream_selection_matches_default_order_with_bounded_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            storage_id = "stream-analysis"
            dimension = {"id": "rc-stream", "label": "Stream", "level": "sub", "scope": "RC"}
            candidates = []
            eligible = []
            for index in range(1800):
                accuracy = 0.95 if index % 3 == 0 else 0.89 if index % 3 == 1 else None
                fragment = {
                    "id": f"fragment-{index:04d}",
                    "duration_class": "regular" if index % 2 == 0 else "endurance",
                    "duration_seconds": 0.25,
                    "difficulty": float(index % 7),
                    "scorable_notes": index + 1,
                    "accuracy_by_window": {"100": accuracy},
                    "replay_id": f"replay-{index}",
                    "replay_name": f"replay-{index}.mrv",
                    "replay_hash": f"{index:064x}",
                    "trace_replay_key": f"replay-key-{index}",
                    "chart_hash": f"chart-{index}",
                    "chart_name": f"chart-{index}.mc",
                    "source": "malody",
                    "trace_ref": f"fragment-{index:04d}",
                    "start_ms": float(index * 1000),
                    "end_ms": float(index * 1000 + 250),
                }
                candidates.append((fragment["id"], fragment))
                if accuracy is not None and accuracy >= 0.9:
                    eligible.append(fragment)

            store.put_analysis_trace_records(storage_id, "candidate:rc-stream", candidates)
            write_batch_sizes = []
            progress_updates = []
            statements: list[str] = []
            store._connection.set_trace_callback(statements.append)
            put_batch = store.put_analysis_segment_batch

            def track_batch(batch_storage_id, segments, selections, **kwargs):
                write_batch_sizes.append((len(segments), len(selections)))
                return put_batch(batch_storage_id, segments, selections, **kwargs)

            store.put_analysis_segment_batch = track_batch
            try:
                expected = _select_for_dimension(eligible, 3.1, "regular")["ids"]
                result = _stream_trace_bucket_selection(
                    store=store,
                    trace_storage_id=storage_id,
                    dimension=dimension,
                    bucket="regular",
                    miss_window=100,
                    target_seconds=3.1,
                    min_accuracy=0.9,
                    weight_key="duration_seconds",
                    custom_fusion_identity=None,
                    trace_observer=lambda stage, detail: progress_updates.append((stage, detail)),
                )
            finally:
                store.put_analysis_segment_batch = put_batch
                store._connection.set_trace_callback(None)

            self.assertEqual([fragment["id"] for fragment in result["selected"]], expected)
            self.assertTrue(all(fragment["scope"] == "RC" for fragment in result["selected"]))
            self.assertEqual({fragment["scope"] for fragment in result["selected"]}, {dimension["scope"]})
            self.assertEqual(result["candidate_count"], 1800)
            self.assertEqual(result["eligible_count"], len(eligible))
            self.assertEqual(
                [detail["processed"] for stage, detail in progress_updates if stage == "selection_progress"],
                [0, 256, 512, 768, 1024, 1280, 1536, 1792, 1800],
            )
            self.assertTrue(all(
                detail["dimension_id"] == dimension["id"]
                and detail["scope"] == dimension["scope"]
                and detail["total"] == 1800
                for stage, detail in progress_updates
                if stage == "selection_progress"
            ))
            self.assertTrue(write_batch_sizes)
            self.assertLessEqual(max(size for pair in write_batch_sizes for size in pair), 512)
            page, total = store.list_analysis_segments(storage_id, limit=500, dimension_id="rc-stream")
            self.assertEqual(total, len(eligible))
            self.assertEqual(len(page), 500)
            self.assertEqual(len(page[0]["selection_trace"]), 1)
            self.assertEqual(page[0]["selection_trace"][0]["bucket"], "regular")
            self.assertTrue(any(
                not selection["selected"]
                and selection["reason"] == "budget_exhausted"
                and selection["difficulty"] is not None
                and selection["individual_score"] is not None
                for item in page
                for selection in item.get("selection_trace", [])
            ))
            ranking, ranking_total = store.list_analysis_segment_selections(
                storage_id, "rc-stream", 100, "regular", limit=256,
            )
            self.assertEqual(ranking_total, len(eligible))
            self.assertTrue(any(not item["selected"] for item in ranking))
            rejected = next(item for item in ranking if not item["selected"])
            source_fragment = next(
                fragment for fragment in eligible
                if rejected["segment_id"] == f"{fragment['id']}:100"
            )
            self.assertEqual(rejected["reason"], "budget_exhausted")
            self.assertEqual(rejected["difficulty"], source_fragment["difficulty"])
            self.assertEqual(rejected["accuracy"], source_fragment["accuracy_by_window"]["100"])
            self.assertEqual(rejected["duration_seconds"], source_fragment["duration_seconds"])
            self.assertEqual(rejected["scorable_note_count"], source_fragment["scorable_notes"])
            self.assertGreaterEqual(rejected["cumulative_seconds_before"], 3.1)
            self.assertEqual(
                rejected["cumulative_seconds_before"],
                rejected["cumulative_seconds_after"],
            )
            self.assertIsNone(rejected["selection_rank"])
            self.assertIsNone(rejected["weight"])
            compact_payload = store._connection.execute(
                "SELECT payload FROM analysis_segment_selections "
                "WHERE storage_id=? AND dimension_id=? AND window_ms=? AND bucket=? AND selected=0 LIMIT 1",
                (storage_id, "rc-stream", 100, "regular"),
            ).fetchone()
            compact_payload_value = Store._decode(compact_payload["payload"])
            self.assertEqual(compact_payload_value, {
                "reason": "budget_exhausted",
                "cumulative_seconds_before": 3.25,
                "cumulative_seconds_after": 3.25,
            })
            self.assertFalse(any(
                statement.lstrip().upper().startswith("UPDATE ANALYSIS_SEGMENTS SET SELECTED")
                for statement in statements
            ))
            self.assertGreaterEqual(
                sum(bool(item.get("selected_for_budgets")) for item in page),
                len(expected),
            )
            store.close()

    def test_trace_backed_dimension_uses_streamed_default_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            storage_id = "trace-dimension-analysis"
            dimension = {"id": "rc-total", "label": "RC", "level": "total", "scope": "RC"}
            fragments = [{
                "id": fragment_id,
                "duration_class": "regular",
                "duration_seconds": 12.0,
                "difficulty": difficulty,
                "scorable_notes": 12,
                "accuracy_by_window": {"100": accuracy},
                "replay_id": fragment_id,
                "replay_name": f"{fragment_id}.mrv",
                "replay_hash": f"{index:064x}",
                "trace_replay_key": f"replay-{index}",
                "chart_hash": f"chart-{index}",
                "chart_name": f"chart-{index}.mc",
                "source": "malody",
                "trace_ref": fragment_id,
            } for index, (fragment_id, difficulty, accuracy) in enumerate((
                ("high", 9.0, 0.95),
                ("low", 7.0, 0.95),
                ("below", 8.0, 0.89),
                ("unavailable", 10.0, None),
            ))]
            store.put_analysis_trace_records(
                storage_id,
                "candidate:rc-total",
                [(fragment["id"], fragment) for fragment in fragments],
            )
            candidate_reads = []
            iter_candidates = store.iter_analysis_trace_candidates

            def count_candidate_reads(*args, **kwargs):
                candidate_reads.append(args[2])
                return iter_candidates(*args, **kwargs)

            store.iter_analysis_trace_candidates = count_candidate_reads

            def hydrate_selected(selected):
                for fragment in selected:
                    self.assertEqual(fragment["scope"], "RC")
                    fragment["notes"] = []
                    fragment["observations"] = []
                    fragment["overall_difficulty"] = 8.0
                    fragment["chart_fingerprint"] = "chart-fingerprint"

            try:
                with patch("backend.app.pipeline._recompute_joined", return_value=8.5):
                    values, details = _dimension_values(
                        store=store,
                        node_worker=None,
                        node_fingerprint="test",
                        dimension=dimension,
                        fragments=[],
                        miss_windows=(100,),
                        parameters={
                            "budgets": {
                                "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
                                "parent": {"burst": 500.0, "regular": 12.0, "endurance": 1000.0},
                            },
                            "weight_by": "duration",
                            "joined_od_weight_by": "duration",
                        },
                        fusion_ids=["weighted-mean", "recompute-joined"],
                        min_accuracy=0.9,
                        accuracy_calculators={},
                        accuracy_module_identities={},
                        difficulty_calculator=None,
                        difficulty_module_identity={"id": "fixed-density"},
                        selector=None,
                        selector_module_identity={"id": "difficulty-rank-truncate", "version": "1"},
                        custom_fusion=None,
                        custom_fusion_identity=None,
                        trace_storage_id=storage_id,
                        hydrate_selected_fragments=hydrate_selected,
                    )
                self.assertEqual(values["quality"]["regular"]["100"]["candidate_segments"], 4)
                self.assertEqual(values["quality"]["regular"]["100"]["eligible_segments"], 2)
                self.assertEqual(values["quality"]["regular"]["100"]["selected_segments"], 1)
                self.assertEqual(values["values"]["regular"]["100"]["weighted"], 9.0)
                self.assertEqual(values["values"]["regular"]["100"]["recomputed"], 8.5)
                self.assertEqual(candidate_reads, ["all"])
                self.assertEqual(details, [])
                page, total = store.list_analysis_segments(storage_id, dimension_id="rc-total")
                self.assertEqual(total, 2)
                selected = next(item for item in page if item["id"] == "high:100")
                self.assertEqual(selected["selected_for_budgets"], ["regular"])
                self.assertEqual(selected["selection_trace"][0]["selection_rank"], 1)

                hydrated_scopes = []

                def hydrate_selected(selected_fragments):
                    for fragment in selected_fragments:
                        hydrated_scopes.append(fragment.get("scope"))
                        fragment["notes"] = []
                        fragment["observations"] = []
                        fragment["overall_difficulty"] = 8.0
                        fragment["chart_fingerprint"] = "chart-fingerprint"

                with patch("backend.app.pipeline._recompute_joined", return_value=8.5):
                    joined_values, _ = _dimension_values(
                        store=store,
                        node_worker=None,
                        node_fingerprint="test",
                        dimension=dimension,
                        fragments=[],
                        miss_windows=(100,),
                        parameters={
                            "budgets": {
                                "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
                                "parent": {"burst": 500.0, "regular": 12.0, "endurance": 1000.0},
                            },
                            "weight_by": "duration",
                            "joined_od_weight_by": "duration",
                        },
                        fusion_ids=["recompute-joined"],
                        min_accuracy=0.9,
                        accuracy_calculators={},
                        accuracy_module_identities={},
                        difficulty_calculator=None,
                        difficulty_module_identity={"id": "fixed-density"},
                        selector=None,
                        selector_module_identity={"id": "difficulty-rank-truncate", "version": "1"},
                        custom_fusion=None,
                        custom_fusion_identity=None,
                        trace_storage_id=storage_id,
                        hydrate_selected_fragments=hydrate_selected,
                    )
                self.assertEqual(hydrated_scopes, ["RC"])
                self.assertEqual(joined_values["values"]["regular"]["100"]["recomputed"], 8.5)
            finally:
                store.close()

    def test_trace_joined_selection_reuses_hydration_across_windows_and_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            storage_id = "trace-joined-hydration-analysis"
            dimension = {"id": "rc-total", "label": "RC", "level": "total", "scope": "RC"}
            fragment = {
                "id": "endurance-fragment",
                "duration_class": "endurance",
                "duration_seconds": 35.0,
                "timeline_duration_seconds": 35.0,
                "difficulty": 9.0,
                "scorable_notes": 2,
                "accuracy_by_window": {"50": 0.95, "100": 0.96},
                "overall_difficulty": 8.0,
                "chart_fingerprint": "chart-fingerprint",
                "alignment_cache_key": "alignment-cache-key",
                "scoring_alignment_key": "alignment-cache-key",
                "note_ids": ["n1"],
                "replay_id": "replay",
                "replay_name": "replay.mrv",
                "replay_hash": "a" * 64,
                "trace_replay_key": "replay-key",
                "chart_hash": "chart-hash",
                "chart_name": "chart.mc",
                "source": "malody",
                "trace_ref": "fragment-ref",
                "start_ms": 0.0,
                "end_ms": 35000.0,
                "replay_tail_metadata": {"source": "malody", "format": "mrv", "mods": []},
            }
            store.put_analysis_trace_records(
                storage_id,
                "candidate:rc-total",
                [(fragment["id"], fragment)],
            )
            hydrate_calls = []

            def hydrate_selected(selected):
                hydrate_calls.append([item["id"] for item in selected])
                for item in selected:
                    item["notes"] = [{
                        "id": "n1", "lane": 0, "start_ms": 0.0, "end_ms": 0.0,
                    }]
                    item["observations"] = [{
                        "note_id": "n1", "kind": "tap", "delta_ms": 0.0,
                    }]

            try:
                with patch("backend.app.pipeline._recompute_joined", return_value=8.5):
                    values, _ = _dimension_values(
                        store=store,
                        node_worker=None,
                        node_fingerprint="test",
                        dimension=dimension,
                        fragments=[],
                        miss_windows=(50, 100),
                        parameters={
                            "budgets": {
                                "sub": {"burst": 100.0, "regular": 100.0, "endurance": 100.0},
                                "parent": {"burst": 100.0, "regular": 100.0, "endurance": 100.0},
                            },
                            "weight_by": "duration",
                            "joined_od_weight_by": "duration",
                        },
                        fusion_ids=["recompute-joined"],
                        min_accuracy=0.9,
                        accuracy_calculators={},
                        accuracy_module_identities={},
                        difficulty_calculator=None,
                        difficulty_module_identity={"id": "fixed-density"},
                        selector=None,
                        selector_module_identity={"id": "difficulty-rank-truncate", "version": "1"},
                        custom_fusion=None,
                        custom_fusion_identity=None,
                        trace_storage_id=storage_id,
                        hydrate_selected_fragments=hydrate_selected,
                    )
                self.assertEqual(hydrate_calls, [["endurance-fragment"]])
                for bucket in ("regular", "endurance"):
                    for window in ("50", "100"):
                        self.assertEqual(values["values"][bucket][window]["recomputed"], 8.5)
            finally:
                store.close()


class CacheStageTests(unittest.TestCase):
    def test_chart_parse_lru_uses_parser_key_and_enforces_note_limit(self) -> None:
        cache = _ChartParseLRU(max_notes=3, max_entries=10)
        first_chart = {
            "notes": [{"id": "a"}, {"id": "b"}],
            "raw_text": "source",
            "path": "chart.mc",
        }
        second_chart = {"notes": [{"id": "c"}]}
        third_chart = {"notes": [{"id": "d"}]}

        cache.put("parser-key-a", first_chart)
        self.assertEqual(cache.get("parser-key-a"), {"notes": first_chart["notes"]})
        self.assertIsNone(cache.get("parser-key-b"))

        cache.put("parser-key-b", second_chart)
        self.assertEqual(cache.get("parser-key-a"), {"notes": first_chart["notes"]})
        cache.put("parser-key-c", third_chart)
        self.assertIsNone(cache.get("parser-key-b"))
        self.assertIsNone(cache.get("other-parser-key"))
        self.assertEqual(cache.get("parser-key-a"), {"notes": first_chart["notes"]})
        self.assertEqual(cache.get("parser-key-c"), third_chart)

        oversized_chart = {"notes": [{"id": str(index)} for index in range(4)]}
        cache.put("parser-key-large", oversized_chart)
        self.assertIsNone(cache.get("parser-key-large"))
        cache.put("parser-key-invalid", {"notes": [None]})
        self.assertIsNone(cache.get("parser-key-invalid"))

    def test_deterministic_malody_mod_chart_transform_is_cached_by_inputs(self) -> None:
        chart = {
            "source": "malody",
            "format": "mc",
            "key_count": 4,
            "main_bpm": 120.0,
            "overall_difficulty": 8.0,
            "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
            "classifier_origin_ms": 0.0,
            "osu_text": "original",
            "notes": [{
                "id": f"tap-{lane}",
                "lane": lane,
                "start_ms": 100.0,
                "end_ms": 100.0,
                "kind": "tap",
                "beat_denominator": 1,
                "mod_start_offset_ms": 100,
                "mod_end_offset_ms": 100,
            } for lane in range(4)],
        }
        thumb_replay = {"mods": ["Thumb"]}
        direct = prepare_malody_mod_chart(chart, thumb_replay)
        luck_identity = malody_mod_transform_cache_identity({"mods": ["Luck"], "random_seed": 17})
        self.assertEqual(luck_identity["random_seed"], 17)
        cache = OrderedDict()
        with patch(
            "backend.app.pipeline.prepare_malody_mod_chart",
            wraps=prepare_malody_mod_chart,
        ) as transform:
            first = _cached_malody_mod_chart(chart, "chart-input", thumb_replay, cache)
            second = _cached_malody_mod_chart(chart, "chart-input", thumb_replay, cache)
            flipped = _cached_malody_mod_chart(
                chart,
                "chart-input",
                {"mods": ["Thumb", "Flip"]},
                cache,
            )
        self.assertEqual(transform.call_count, 2)
        self.assertEqual(first, second)
        self.assertEqual(first, direct)
        self.assertEqual(flipped["malody_mod_transform"]["lane_mapping"]["source_to_play_lane"], [3, 2, 1, 0])
        self.assertEqual([note["id"] for note in chart["notes"]], [f"tap-{lane}" for lane in range(4)])
        self.assertLessEqual(len(cache), 2)

        first["notes"][0]["lane"] = 3
        self.assertEqual(second["notes"][0]["lane"], 0)
        third = _cached_malody_mod_chart(chart, "chart-input", thumb_replay, cache)
        self.assertEqual(third["notes"][0]["lane"], 0)

    def test_cached_chart_transform_preserves_text_and_repairs_legacy_payload(self) -> None:
        base_chart = {
            "source": "malody",
            "format": "mc",
            "mode": 0,
            "key_count": 4,
            "overall_difficulty": 8.0,
            "notes": [{"id": "original", "lane": 0, "kind": "tap", "start_ms": 0.0, "end_ms": 0.0}],
            "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
            "osu_text": "original chart text",
        }
        cached_transform = {
            "notes": [{"id": "transformed", "lane": 2, "kind": "tap", "start_ms": 125.0, "end_ms": 125.0}],
            "timing_points": [{"offset_ms": 0.0, "bpm": 150.0}],
            "classifier_origin_ms": 125.0,
            "malody_mod_transform": {"id": "mod-transform"},
        }

        restored = _complete_chart_transform_payload(base_chart, cached_transform)

        self.assertEqual(restored["notes"][0]["id"], "transformed")
        self.assertIn("320,192,0,1,0,", restored["osu_text"])
        self.assertNotEqual(restored["osu_text"], base_chart["osu_text"])

        class CacheStore:
            def __init__(self) -> None:
                self.values = {}

            def get_cache(self, stage: str, key: str) -> Any:
                return self.values.get((stage, key), CACHE_MISS)

            def put_cache(self, stage: str, key: str, value: Any) -> None:
                self.values[(stage, key)] = value

        classifier_inputs: list[str] = []

        def classify(payload: dict[str, Any]) -> list[dict[str, Any]]:
            classifier_inputs.append(payload["osu_text"])
            return []

        _load_scoring_layout(
            store=CacheStore(),
            node_worker=None,
            chart=restored,
            chart_trace={},
            chart_fingerprint="legacy-chart",
            classifier_fingerprint="classifier",
            classifier_module_identity={"id": "legacy-cache-classifier"},
            classifier=classify,
            break_gap_seconds=2.0,
            minimum_seconds=5.0,
            burst_max_seconds=10.0,
            regular_max_seconds=30.0,
            segmenter_module_identity={"id": "note-gap-segmenter"},
            segmenter=None,
        )
        self.assertEqual(len(classifier_inputs), 1)
        self.assertIn("320,192,0,1,0,", classifier_inputs[0])

        scaled_cached_transform = {
            **cached_transform,
            "playback_time_transform": {"id": "playback", "playback_rate": 0.8},
        }
        restored_scaled = _complete_chart_transform_payload(base_chart, scaled_cached_transform)
        self.assertIn("320,192,125,1,0,", restored_scaled["osu_text"])

        legacy_base = {
            **base_chart,
            "classifier_origin_ms": 125.0,
            "notes": [{"id": "note", "lane": 2, "kind": "tap", "start_ms": 125.0, "end_ms": 125.0}],
        }
        legacy_repaired = _complete_chart_transform_payload(legacy_base, {})
        self.assertIn("320,192,0,1,0,", legacy_repaired["osu_text"])

    def test_legacy_chart_transform_repair_persists_for_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database_path = Path(temporary) / "metrics.sqlite3"
            store = Store(database_path)
            legacy = {
                "source": "malody",
                "format": "mc",
                "mode": 0,
                "key_count": 4,
                "overall_difficulty": 8.0,
                "classifier_origin_ms": 125.0,
                "timing_points": [{"offset_ms": 0.0, "bpm": 150.0}],
                "notes": [{"id": "transformed", "lane": 2, "start_ms": 125.0, "end_ms": 125.0}],
            }
            store.put_cache("chart_transform", "legacy-chart", legacy)
            repaired = _load_chart_transform(store, "legacy-chart", {"source": "malody"})
            self.assertIn("320,192,0,1,0,", repaired["osu_text"])
            store.close()

            reopened = Store(database_path)
            try:
                restored = _load_chart_transform(reopened, "legacy-chart", {"source": "malody"})
                self.assertEqual(restored["osu_text"], repaired["osu_text"])
                persisted = reopened.get_cache("chart_transform", "legacy-chart")
                self.assertEqual(persisted["osu_text"], repaired["osu_text"])
            finally:
                reopened.close()

    def test_transformed_chart_fingerprint_uses_compact_deterministic_identity(self) -> None:
        metadata = {
            "id": "malody-key-mod-chart-transform",
            "version": MALODY_MOD_TRANSFORM_VERSION,
            "applied_mods": ["Luck"],
            "lane_mapping": {
                "kind": "luck",
                "source_to_play_lane": [1, 2, 0, 3],
            },
        }
        first = _transformed_chart_fingerprint("parsed-chart-sha", metadata)
        self.assertEqual(first, _transformed_chart_fingerprint("parsed-chart-sha", dict(metadata)))
        changed_transform = {
            **metadata,
            "lane_mapping": {"kind": "luck", "source_to_play_lane": [0, 2, 1, 3]},
        }
        self.assertNotEqual(
            first,
            _transformed_chart_fingerprint("parsed-chart-sha", changed_transform),
        )
        self.assertNotEqual(first, _transformed_chart_fingerprint("another-chart-sha", metadata))

    def test_analysis_trace_write_batch_flushes_multiple_record_groups(self) -> None:
        class TraceSink:
            def __init__(self) -> None:
                self.transactions: list[list[tuple[str, str, dict[str, int]]]] = []

            def put_analysis_trace_record_groups(self, storage_id, groups) -> None:
                self.assert_storage_id = storage_id
                self.transactions.append([
                    (kind, key, payload)
                    for kind, records in groups
                    for key, payload in records
                ])

        sink = TraceSink()
        batch = _AnalysisTraceWriteBatch(sink, "analysis-id")
        batch.append([
            ("candidate:rc-stream", ((f"candidate-{index}", {"index": index}) for index in range(1100))),
            ("fragment-notes", ((f"notes-{index}", {"index": index}) for index in range(1100))),
        ])

        self.assertEqual([len(transaction) for transaction in sink.transactions], [1024, 1024])
        batch.flush()
        self.assertEqual([len(transaction) for transaction in sink.transactions], [1024, 1024, 152])
        self.assertEqual(sink.assert_storage_id, "analysis-id")
        self.assertEqual(sum(len(transaction) for transaction in sink.transactions), 2200)

    def test_analysis_cache_batch_reuses_pending_values_across_replays(self) -> None:
        class CacheSink:
            def __init__(self) -> None:
                self.read_calls = 0
                self.writes: list[list[tuple[str, str, object]]] = []

            def get_cache(self, _stage: str, _key: str) -> object:
                self.read_calls += 1
                return CACHE_MISS

            def put_cache_records(self, records: list[tuple[str, str, object]]) -> None:
                self.writes.append(records)

        store = CacheSink()
        cache = _AnalysisCacheBatch(store)
        cache.put_cache("difficulty", "same-chart-fragment", {"rcValue": 8.0})

        self.assertEqual(
            cache.get_cache("difficulty", "same-chart-fragment"),
            {"rcValue": 8.0},
        )
        self.assertEqual(store.read_calls, 0)
        self.assertEqual(store.writes, [])

        cache.flush()
        self.assertEqual(len(store.writes), 1)
        self.assertEqual(len(store.writes[0]), 1)

    def test_analysis_cache_batch_flushes_at_requested_replay_boundary(self) -> None:
        class CacheSink:
            def __init__(self) -> None:
                self.writes: list[list[tuple[str, str, object]]] = []

            def put_cache_records(self, records: list[tuple[str, str, object]]) -> None:
                self.writes.append(records)

        source = CacheSink()
        cache = _AnalysisCacheBatch(source)
        cache.put_cache("accuracy", "replay-one", 0.91)
        cache.flush()
        cache.put_cache("accuracy", "replay-two", 0.92)
        self.assertEqual([len(batch) for batch in source.writes], [1])
        cache.flush()
        self.assertEqual([len(batch) for batch in source.writes], [1, 1])

    def test_chunked_cache_prefetch_keeps_only_one_bounded_batch(self) -> None:
        class CacheSource:
            def __init__(self) -> None:
                self.batch_sizes: list[int] = []

            def get_cache_many(self, stage: str, keys: list[str]) -> dict[str, int]:
                self.batch_sizes.append(len(keys))
                return {key: int(key.rsplit("-", 1)[1]) for key in keys if int(key.rsplit("-", 1)[1]) % 3 == 0}

        source = CacheSource()
        entries = [
            ((f"rc-dimension-{index % 7}", f"fragment-{index}", 100 + index % 3), f"cache-{index}")
            for index in range(700)
        ]
        prefetched = _ChunkedCachePrefetch(source, "accuracy", iter(entries))
        for index, (identity, key) in enumerate(entries):
            self.assertEqual(prefetched.get_cache_key(identity), key)
            self.assertIn(key, prefetched)
            value = prefetched[key]
            self.assertEqual(value, index if index % 3 == 0 else CACHE_MISS)
            if value is CACHE_MISS:
                prefetched[key] = index
            self.assertLessEqual(len(prefetched._values), 256)

        self.assertEqual(source.batch_sizes, [256, 256, 188])

    def test_analysis_cache_writes_flush_in_bounded_batches(self) -> None:
        class CacheSink:
            def __init__(self) -> None:
                self.batch_sizes: list[int] = []

            def put_cache_records(self, records: list[tuple[str, str, object]]) -> None:
                self.batch_sizes.append(len(records))

        store = CacheSink()
        cache = _AnalysisCacheBatch(store)
        for index in range(1025):
            cache.put_cache("accuracy", f"key-{index}", 0.95)

        self.assertEqual(store.batch_sizes, [1024])
        cache.flush()
        self.assertEqual(store.batch_sizes, [1024, 1])

    def test_resume_legacy_scan_uses_saved_replay_trace_and_stage_caches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            replay_path = (root / "cached-replay.mrv").resolve()
            chart_path = (root / "cached-chart.mc").resolve()
            replay_sha = "b" * 64
            chart_sha = "a" * 64
            chart_parse_key = "chart-parse-cache-key"
            replay_parse_key = "replay-parse-cache-key"
            chart_ref = "transformed-chart-cache-key"
            alignment_module = {"id": "replay-alignment", "version": "2.3.0", "source_sha256": "alignment-v1"}
            alignment_source = Path(__file__).resolve().parents[1] / "app" / "alignment.py"
            parameters = {
                "format": "canonical-1",
                "timing_delta_rule": "malody-input-events-baka-200ms-v8-mod-transforms",
                "mod_transform_version": MALODY_MOD_TRANSFORM_VERSION,
            }
            alignment_key = _stage_cache_key(
                "alignment",
                {
                    "replay": replay_parse_key,
                    "chart": chart_parse_key,
                    "transformed_chart": chart_ref,
                    "source": "malody",
                    "legacy_confirmation": None,
                    "identity_source": "replay",
                },
                alignment_module,
                parameters,
                alignment_source,
            )
            store.put_cache("chart_transform", chart_ref, {
                "chart_hash": "chart-md5",
                "source": "malody",
                "format": "mc",
                "key_count": 4,
                "mode": 0,
                "overall_difficulty": 8.0,
                "classifier_origin_ms": 0.0,
                "notes": [{"id": "note-1", "lane": 0, "start_ms": 100.0, "end_ms": 100.0, "kind": "tap"}],
            })
            store.put_cache("replay_parse", replay_parse_key, {
                "source": "malody", "format": "mrv", "mods": [], "records": [],
                "player_name": "Player", "user_id": 1,
            })
            store.put_cache("alignment", alignment_key, {
                "observations": [], "hold_tails": [], "validated": True,
            })
            replay_trace_key = f"00000000:{_digest([str(replay_path).casefold(), replay_sha])[:16]}"
            chart_trace = {
                "chart_ref": chart_ref,
                "stages": {"classification": {"available": True, "cache_key": "classifier-key"}},
            }
            replay_trace = {
                "trace_key": replay_trace_key,
                "replay_sha256": replay_sha,
                "replay_path": str(replay_path),
                "chart_path": str(chart_path),
                "chart_ref": chart_ref,
                "source": "malody",
                "format": "mrv",
                "status": "rejected",
                "rejection": {"stage": "accuracy", "reason": "alignment_cache_miss"},
                "stages": {
                    "chart_parse": {"available": True, "cache_key": chart_parse_key},
                    "replay_parse": {"available": True, "cache_key": replay_parse_key},
                    "alignment": {
                        "available": True,
                        "module": alignment_module,
                        "cache_key": alignment_key,
                        "rule_version": parameters["timing_delta_rule"],
                    },
                },
            }
            trace = {"charts": {chart_ref: chart_trace}, "replays": {replay_trace_key: replay_trace}}
            try:
                restored = _restore_traced_alignment_item(
                    trace=trace,
                    item={
                        "replay_path": str(replay_path), "replay_hash": replay_sha,
                        "chart_path": str(chart_path), "chart_hash": "chart-md5",
                        "source": "malody", "format": "mrv", "identity_source": "replay",
                    },
                    trace_replay_key=replay_trace_key,
                    replay_trace=replay_trace,
                    custom_alignment=None,
                    alignment_source_path=alignment_source,
                )
                self.assertIsNotNone(restored)
                aligned_item, restored_chart_trace, restored_replay_trace = restored
                self.assertEqual(aligned_item["alignment_cache_key"], alignment_key)
                self.assertEqual(aligned_item["chart_fingerprint"], chart_ref)
                self.assertEqual(aligned_item["trace_replay_key"], replay_trace_key)
                self.assertEqual(restored_chart_trace, chart_trace)
                self.assertEqual(restored_replay_trace["status"], "aligned")
                completed_trace = {
                    **replay_trace,
                    "status": "completed",
                    "fragment_refs": ["fragment-1"],
                }
                restored_completed = _restore_traced_alignment_item(
                    trace=trace,
                    item={
                        "replay_path": str(replay_path), "replay_hash": replay_sha,
                        "chart_path": str(chart_path), "chart_hash": "chart-md5",
                        "source": "malody", "format": "mrv", "identity_source": "replay",
                    },
                    trace_replay_key=replay_trace_key,
                    replay_trace=completed_trace,
                    custom_alignment=None,
                    alignment_source_path=alignment_source,
                )
                self.assertEqual(restored_completed[2]["status"], "completed")
                self.assertTrue(_replay_scoring_is_complete(restored_completed[2]))
                self.assertTrue(_replay_scoring_is_complete({
                    "status": "aligned",
                    "fragment_refs": ["fragment-1"],
                }))
                self.assertFalse(_replay_scoring_is_complete({
                    "status": "aligned",
                }))
                self.assertTrue(_replay_scoring_is_complete({
                    "status": "aligned",
                    "fragment_refs": ["fragment-1"],
                }))
                self.assertFalse(_replay_scoring_is_complete({
                    "status": "aligned",
                    "fragment_refs": ["fragment-1"],
                    "rejection": {"stage": "accuracy"},
                }))
            finally:
                store.close()

    def test_resume_alignment_work_item_uses_saved_stage_caches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            chart_path = (root / "cached-chart.mc").resolve()
            replay_path = (root / "cached-replay.mrv").resolve()
            chart_hash = "chart-md5"
            chart_sha = "a" * 64
            replay_sha = "b" * 64
            store.put_scan_charts("scan-1", [{
                "chart_hash": chart_hash,
                "path": str(chart_path),
                "source": "malody",
                "file_fingerprint": chart_sha,
            }])
            chart_parser = {"identity": {"id": "chart-cache", "stage": "chart_parser", "version": "1"}}
            replay_parser = {"identity": {"id": "replay-cache", "stage": "replay_parser", "version": "1"}}
            chart_key = parser_cache_key(chart_parser, {
                "path": str(chart_path), "format": "mc", "file_sha256": chart_sha, "source": "malody",
            })
            replay_key = parser_cache_key(replay_parser, {
                "path": str(replay_path), "format": "mrv", "file_sha256": replay_sha, "source": "malody",
            })
            chart = {
                "chart_hash": chart_hash,
                "source": "malody",
                "format": "mc",
                "key_count": 4,
                "mode": 0,
                "overall_difficulty": 8.0,
                "classifier_origin_ms": 0.0,
                "main_bpm": 120.0,
                "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
                "notes": [{"id": "note-1", "lane": 0, "start_ms": 100.0, "end_ms": 100.0, "kind": "tap"}],
            }
            chart["osu_text"] = _render_notes_at_origin(
                chart["notes"], origin_ms=0.0, overall_difficulty=8.0,
            )
            replay = {
                "source": "malody", "format": "mrv", "chart_hash": chart_hash,
                "player_name": "Player", "user_id": 1, "mods": [], "records": [],
            }
            store.put_cache("chart_parse", chart_key, chart)
            store.put_cache("replay_parse", replay_key, replay)
            transformed_chart_key = _digest([chart_sha, chart_key])
            classifier_module = {"id": "classifier", "fingerprint": "classifier-v1"}
            classifier_key = _stage_cache_key(
                "classifier",
                {
                    "chart": transformed_chart_key,
                    "classifier_input": _digest(_classifier_osu_text(chart)),
                },
                classifier_module,
                {"mode": "4k", "raw_intervals": True},
            )
            store.put_cache("classifier", classifier_key, [{
                "family": "Stream", "subtype": "Trill", "start_ms": 0.0, "end_ms": 1000.0,
            }])
            alignment_module = {"id": "alignment", "version": "1", "source_sha256": "alignment-v1"}
            alignment_source = Path(__file__).resolve().parents[1] / "app" / "alignment.py"
            alignment_key = _stage_cache_key(
                "alignment",
                {
                    "replay": replay_key,
                    "chart": chart_key,
                    "transformed_chart": transformed_chart_key,
                    "source": "malody",
                    "legacy_confirmation": None,
                    "identity_source": "replay",
                },
                alignment_module,
                {
                    "format": "canonical-1",
                    "timing_delta_rule": "malody-input-events-baka-200ms-v8-mod-transforms",
                    "mod_transform_version": "1.0.1",
                },
                alignment_source,
            )
            store.put_cache("alignment", alignment_key, {
                "observations": [], "hold_tails": [], "validated": True,
            })
            try:
                restored = _restore_cached_alignment_item(
                    store=store,
                    scan_id="scan-1",
                    item={
                        "replay_path": str(replay_path), "replay_hash": replay_sha,
                        "chart_path": str(chart_path), "chart_hash": chart_hash,
                        "source": "malody", "format": "mrv", "identity_source": "replay",
                    },
                    index=0,
                    parser_modules={"chart_parser": chart_parser, "replay_parser": replay_parser},
                    alignment_modules_by_source={"malody": alignment_module},
                    custom_alignment=None,
                    classifier_module_identity=classifier_module,
                    parameters={},
                    alignment_source_path=alignment_source,
                )
                self.assertIsNotNone(restored)
                aligned_item, chart_trace, replay_trace = restored
                self.assertEqual(aligned_item["alignment_cache_key"], alignment_key)
                self.assertEqual(aligned_item["trace_replay_key"], replay_trace["trace_key"])
                self.assertIn("classification", chart_trace["stages"])
                self.assertEqual(replay_trace["status"], "aligned")
                self.assertIsNotNone(store.get_cache("chart_transform", transformed_chart_key))
            finally:
                store.close()

    def test_analysis_trace_map_flushes_disk_records_with_one_current_item(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                trace_map = _AnalysisTraceMap(store, "analysis-id", "replay")
                for index in range(300):
                    trace_map[str(index)] = {"file_name": f"replay-{index}.mrv"}
                self.assertEqual(len(trace_map._pending), 44)
                self.assertEqual(
                    trace_map.get("299"),
                    {"file_name": "replay-299.mrv"},
                )
                trace_map.flush()
                self.assertEqual(len(trace_map._pending), 0)
                records, total = store.list_analysis_trace_records(
                    "analysis-id", "replay", 0, 10,
                )
                self.assertEqual(total, 300)
                self.assertEqual([key for key, _ in records], sorted(map(str, range(300)))[:10])
            finally:
                store.close()

    def test_chart_trace_omits_fragment_templates_but_keeps_segmentation_totals(self) -> None:
        chart = {
            "notes": [
                {
                    "id": f"n{index}",
                    "lane": index % 4,
                    "kind": "tap",
                    "start_ms": float(index * 1000),
                    "end_ms": float(index * 1000),
                }
                for index in range(7)
            ],
        }
        dimensions = _build_dimension_layout([{
            "family": "Stream",
            "subtype": "Jumpstream",
            "start_ms": 0.0,
            "end_ms": 6000.0,
        }])
        fragments = {
            dimension_id: [{
                "id": f"{dimension_id}:0:0",
                "duration_class": "regular",
                "start_ms": 0.0,
                "end_ms": 6000.0,
                "duration_seconds": 6.0,
                "note_ids": [f"n{index}" for index in range(7)],
            }]
            if dimension_id in {"rc-total", "rc-stream", next(
                key for key, value in dimensions.items() if value.get("subtype") == "Jumpstream"
            )}
            else []
            for dimension_id in dimensions
        }
        trace_dimensions = _trace_chart_dimensions(
            chart,
            dimensions,
            fragments,
            {
                "break_gap_seconds": 2.0,
                "minimum_seconds": 5.0,
                "burst_max_seconds": 10.0,
                "regular_max_seconds": 30.0,
            },
        )
        segmentation = trace_dimensions["rc-stream"]["segmentation"]

        self.assertNotIn("fragments", segmentation)
        self.assertEqual(segmentation["fragment_count"], 1)
        self.assertEqual(segmentation["duration_class_counts"], {"regular": 1})
        self.assertEqual(
            trace_dimensions["rc-stream"]["labels"]["intervals_ms"],
            [[0.0, 6000.0]],
        )

    def test_scoring_layout_reloads_classifier_and_fragment_caches_per_chart(self) -> None:
        class MemoryCacheStore:
            def __init__(self) -> None:
                self.values = {
                    ("classifier", "classifier-key"): [{
                        "family": "Stream",
                        "subtype": "Jumpstream",
                        "start_ms": 0.0,
                        "end_ms": 6000.0,
                    }],
                }

            def get_cache(self, stage: str, key: str) -> Any:
                return self.values.get((stage, key), CACHE_MISS)

            def put_cache(self, stage: str, key: str, value: Any) -> None:
                self.values[(stage, key)] = value

        store = MemoryCacheStore()
        chart = {
            "classifier_origin_ms": 0.0,
            "notes": [
                {
                    "id": f"n{index}",
                    "lane": index % 4,
                    "kind": "tap",
                    "start_ms": float(index * 1000),
                    "end_ms": float(index * 1000),
                }
                for index in range(7)
            ],
        }

        dimensions, fragments = _load_scoring_layout(
            store=store,
            node_worker=None,
            chart=chart,
            chart_trace={"stages": {"classification": {"cache_key": "classifier-key"}}},
            chart_fingerprint="chart-key",
            classifier_fingerprint="classifier-fingerprint",
            classifier_module_identity={"id": "test-classifier"},
            classifier=None,
            break_gap_seconds=2.0,
            minimum_seconds=5.0,
            burst_max_seconds=10.0,
            regular_max_seconds=30.0,
            segmenter_module_identity={"id": "test-segmenter"},
            segmenter=None,
        )

        self.assertEqual(dimensions["rc-stream"]["intervals"], [TimeInterval(0.0, 6000.0)])
        self.assertEqual(len(fragments["rc-total"]), 1)
        self.assertEqual(fragments["rc-total"][0]["note_ids"], [f"n{index}" for index in range(7)])
        self.assertTrue(any(stage == "fragment" for stage, _ in store.values))

    def test_joined_fusion_hydrates_only_selected_compact_fragments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            fragment = {
                "id": "selected-fragment",
                "dimension_id": "rc-total",
                "parent_id": None,
                "dimension_level": "total",
                "duration_class": "regular",
                "duration_seconds": 12.0,
                "timeline_duration_seconds": 12.0,
                "start_ms": 0.0,
                "end_ms": 12000.0,
                "difficulty": 8.0,
                "scorable_notes": 1,
                "accuracy_by_window": {"100": 0.95},
                "overall_difficulty": 8.0,
                "chart_fingerprint": "chart",
                "alignment_cache_key": "alignment",
                "scoring_alignment_key": "alignment",
                "accuracy_alignment_key": "alignment",
                "replay_tail_metadata": {"source": "malody", "format": "mrv", "mods": []},
                "note_ids": ["n1"],
                "replay_id": "replay",
                "replay_hash": "replay-hash",
                "chart_hash": "chart-hash",
                "replay_name": "replay.mrv",
                "chart_name": "chart.mc",
                "source": "malody",
            }
            store.put_cache("chart_transform", "chart", {
                "notes": [{
                    "id": "n1", "lane": 0, "start_ms": 0.0, "end_ms": 0.0,
                    "kind": "tap",
                }],
            })
            store.put_cache("alignment", "alignment", {
                "observations": [{
                    "note_id": "n1", "lane": 0, "kind": "tap", "matched": True,
                    "scorable": True, "time_ms": 0.0, "event_time_ms": 0.0,
                    "delta_ms": 0.0,
                }],
                "hold_tails": [],
            })

            try:
                values, _ = _dimension_values(
                    store=store,
                    node_worker=None,
                    node_fingerprint="test",
                    dimension={"id": "rc-total", "label": "RC", "level": "total", "scope": "RC"},
                    fragments=[fragment],
                    miss_windows=(100,),
                    parameters={
                        "budgets": {
                            "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
                            "parent": {"burst": 500.0, "regular": 12.0, "endurance": 1000.0},
                        },
                        "weight_by": "duration",
                        "joined_od_weight_by": "duration",
                        "burst_max_seconds": 10.0,
                        "regular_max_seconds": 30.0,
                    },
                    fusion_ids=["weighted-mean", "recompute-joined"],
                    min_accuracy=0.9,
                    accuracy_calculators={"RC": lambda _: 0.95},
                    accuracy_module_identities={"RC": {"id": "test-accuracy"}},
                    difficulty_calculator=lambda _: {"rcValue": 8.0, "lnValue": 8.0},
                    difficulty_module_identity={"id": "test-difficulty"},
                    selector=None,
                    selector_module_identity={"id": "difficulty-rank-truncate", "version": "1"},
                    custom_fusion=None,
                    custom_fusion_identity=None,
                    hydrate_selected_fragments=lambda selected: [
                        _hydrate_fragment_for_joined_scoring(
                            store,
                            item,
                            {},
                            {},
                        )
                        for item in selected
                    ],
                )
                regular = values["values"]["regular"]["100"]
                self.assertIsNotNone(regular["recomputed"])
                self.assertIn("notes", fragment)
                self.assertIn("observations", fragment)
            finally:
                store.close()

    def test_joined_fusion_hydrates_compact_fragment_from_cached_chart_and_alignment(self) -> None:
        class FragmentCacheStore:
            def get_cache(self, stage: str, cache_key: str) -> Any:
                values = {
                    ("chart_transform", "chart"): {
                        "notes": [{"id": "n1", "lane": 2, "start_ms": 1000.0, "end_ms": 1000.0}],
                    },
                    ("alignment", "aligned"): {
                        "observations": [{
                            "note_id": "n1",
                            "kind": "tap",
                            "scope": "RC",
                            "matched": True,
                            "scorable": True,
                            "delta_ms": 0.0,
                        }],
                        "hold_tails": [],
                    },
                }
                return values.get((stage, cache_key), CACHE_MISS)

        fragment = {
            "id": "fragment-1",
            "chart_fingerprint": "chart",
            "alignment_cache_key": "aligned",
            "scoring_alignment_key": "aligned",
            "scope": "RC",
            "note_ids": ["n1"],
        }

        _hydrate_fragment_for_joined_scoring(FragmentCacheStore(), fragment, {}, {})

        self.assertEqual(fragment["notes"], [{"id": "n1", "lane": 2, "start_ms": 1000.0, "end_ms": 1000.0}])
        self.assertEqual(fragment["observations"][0]["note_id"], "n1")

    def test_resume_recomputes_cache_entry_after_repeated_sqlite_io_error(self) -> None:
        class UnreadableCacheStore:
            def __init__(self) -> None:
                self.read_count = 0
                self.write_count = 0

            def get_cache(self, stage: str, cache_key: str) -> Any:
                self.read_count += 1
                raise sqlite3.OperationalError("disk I/O error")

            def put_cache(self, stage: str, cache_key: str, value: Any) -> None:
                self.write_count += 1

            def has_cache(self, stage: str, cache_key: str) -> bool:
                raise sqlite3.OperationalError("disk I/O error")

        with tempfile.TemporaryDirectory() as temporary:
            store = UnreadableCacheStore()
            store.database_path = Path(temporary) / "main.sqlite3"
            cache_misses: list[str] = []
            resumed_store = _ResumeCacheStore(store, {"chart_parse"}, cache_misses.append)
            self.assertIs(resumed_store.get_cache("chart_parse", "chart-key"), CACHE_MISS)
            self.assertEqual(store.read_count, 2)
            self.assertEqual(cache_misses, ["chart_parse"])
            self.assertFalse(resumed_store.has_cache("chart_transform", "transform-key"))

            resumed_store.put_cache("chart_parse", "chart-key", {"notes": []})
            resumed_store.put_cache("chart_transform", "transform-key", {"notes": []})

            self.assertEqual(resumed_store.get_cache("chart_parse", "chart-key"), {"notes": []})
            self.assertEqual(store.write_count, 0)
            self.assertTrue(resumed_store.has_cache("chart_transform", "transform-key"))
            resumed_store.close()

    def test_luck_replay_cache_recovers_random_seed_from_source_file(self) -> None:
        from backend.app.fingerprints import content_fingerprint
        from backend.app.module_runtime import parser_cache_key, resolve_stage_module

        seed = 123456789
        score = _proto_int(1, 0) + _proto_int(2, 1 << 1)
        replay_bytes = (
            _proto_bytes(5, b"0123456789abcdef0123456789abcdef")
            + _proto_bytes(6, b"TestPlayer")
            + _proto_int(7, 1693832)
            + _proto_bytes(8, score)
            + _proto_int(11, seed)
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_path = root / "luck.mrv"
            replay_path.write_bytes(replay_bytes)
            store = Store(root / "metrics.sqlite3")
            try:
                parser = resolve_stage_module(
                    ModuleRegistry(),
                    {},
                    None,
                    "replay_parser",
                    "auto-replay-parser",
                    {},
                )
                fingerprint = content_fingerprint(store, replay_path)
                payload = {
                    "path": str(replay_path.resolve()),
                    "format": "mrv",
                    "file_sha256": fingerprint,
                    "source": "malody",
                }
                cache_key = parser_cache_key(parser, payload)
                store.put_cache("replay_parse", cache_key, {
                    "format": "mrv",
                    "source": "malody",
                    "chart_hash": "0123456789abcdef0123456789abcdef",
                    "player_name": "TestPlayer",
                    "user_id": 1693832,
                    "mode": 0,
                    "mods": ["Luck"],
                    "random_seed": None,
                    "has_random_seed": False,
                })

                replay, loaded_fingerprint, loaded_key = _load_replay(
                    store,
                    replay_path,
                    parser,
                )

                self.assertEqual(loaded_fingerprint, fingerprint)
                self.assertEqual(loaded_key, cache_key)
                self.assertEqual(replay["random_seed"], seed)
                self.assertTrue(replay["has_random_seed"])
                self.assertEqual(
                    store.get_cache("replay_parse", cache_key)["random_seed"],
                    seed,
                )
            finally:
                store.close()

    def test_fixed_density_cache_reuses_results_across_unmeasured_trailing_silence(self) -> None:
        class TestNodeWorker:
            def __init__(self) -> None:
                self.difficulty_calls = 0

            def request(self, operation: str, *_: Any) -> dict[str, float]:
                if operation != "difficulty":
                    raise AssertionError(f"Unexpected Node operation: {operation}")
                self.difficulty_calls += 1
                return {"rcValue": 8.0, "lnValue": 0.0}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            worker = TestNodeWorker()
            notes = [{"id": "note", "lane": 0, "start_ms": 100.0, "end_ms": 100.0}]
            common = (store, worker, notes, 100.0, 8.0, "chart", "node")
            _difficulty_for_notes(*common, end_ms=500.0)
            _difficulty_for_notes(*common, end_ms=900.0)
            calls = worker.difficulty_calls
            store.close()
        self.assertEqual(calls, 1)

    def test_streamed_overlap_buckets_write_consistent_any_selected_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            storage_id = "stream-overlap-analysis"
            dimension = {"id": "rc-stream", "label": "Stream", "level": "sub", "scope": "RC"}
            fragments = []
            for index, difficulty in enumerate((10.0, 9.0, 8.0), start=1):
                fragment = {
                    "id": f"endurance-{index}",
                    "duration_class": "endurance",
                    "duration_seconds": 36.0,
                    "difficulty": difficulty,
                    "scorable_notes": 240,
                    "accuracy_by_window": {"50": 0.95, "100": 0.96},
                    "replay_id": f"replay-{index}",
                    "replay_name": f"replay-{index}.mrv",
                    "replay_hash": f"{index:064x}",
                    "trace_replay_key": f"replay-key-{index}",
                    "chart_hash": f"chart-{index}",
                    "chart_name": f"chart-{index}.mc",
                    "source": "malody",
                    "trace_ref": f"fragment-{index}",
                    "start_ms": float(index * 40000),
                    "end_ms": float(index * 40000 + 36000),
                }
                fragments.append((fragment["id"], fragment))
            store.put_analysis_trace_records(storage_id, "candidate:rc-stream", fragments)

            try:
                result = _stream_trace_bucket_selections(
                    store=store,
                    trace_storage_id=storage_id,
                    dimension=dimension,
                    buckets=("regular", "endurance"),
                    miss_windows=(50, 100),
                    target_seconds={"regular": 12.0, "endurance": 72.0},
                    min_accuracy=0.9,
                    weight_key="duration_seconds",
                    custom_fusion_identity=None,
                )

                self.assertEqual(
                    [item["id"] for item in result[("regular", 100)]["selected"]],
                    ["endurance-1"],
                )
                self.assertEqual(
                    [item["id"] for item in result[("endurance", 100)]["selected"]],
                    ["endurance-1", "endurance-2"],
                )
                segments, total = store.list_analysis_segments(
                    storage_id, limit=20, dimension_id="rc-stream", window_ms=100,
                )
                self.assertEqual(total, 3)
                by_id = {segment["id"].rsplit(":", 1)[0]: segment for segment in segments}
                self.assertEqual(by_id["endurance-1"]["selected_for_budgets"], ["regular", "endurance"])
                self.assertEqual(by_id["endurance-2"]["selected_for_budgets"], ["endurance"])
                self.assertEqual(by_id["endurance-3"]["selected_for_budgets"], [])
                selected_flags = {
                    row["segment_id"]: row["selected"]
                    for row in store._connection.execute(
                        "SELECT segment_id,selected FROM analysis_segments WHERE storage_id=? AND window_ms=100",
                        (storage_id,),
                    )
                }
                self.assertEqual(selected_flags, {
                    "endurance-1:100": 1,
                    "endurance-2:100": 1,
                    "endurance-3:100": 0,
                })
                aggregates = store.aggregate_analysis_chart_data(
                    storage_id, scope="RC", dimension_level="sub", dimension_id="rc-stream",
                    window_ms=100, min_accuracy=90,
                )
                self.assertEqual(aggregates["total_count"], 3)
                self.assertEqual(aggregates["selected_count"], 2)
            finally:
                store.close()

    def test_difficulty_cache_includes_fragment_end_time_for_custom_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls: list[float | None] = []
            notes = [{"id": "note", "lane": 0, "start_ms": 100.0, "end_ms": 100.0}]

            def calculate(payload: dict[str, Any]) -> dict[str, float]:
                duration_ms = payload["duration_ms"]
                calls.append(duration_ms)
                return {"rcValue": float(duration_ms), "lnValue": 0.0}

            module_identity = {
                "id": "duration-aware-difficulty",
                "version": "1",
                "source_sha256": "duration-aware-source",
            }
            first = _difficulty_for_notes(
                store,
                None,
                notes,
                100.0,
                8.0,
                "chart",
                "node",
                calculate,
                module_identity,
                end_ms=500.0,
            )
            second = _difficulty_for_notes(
                store,
                None,
                notes,
                100.0,
                8.0,
                "chart",
                "node",
                calculate,
                module_identity,
                end_ms=900.0,
            )
            store.close()

            self.assertEqual(first["rcValue"], 400.0)
            self.assertEqual(second["rcValue"], 800.0)
            self.assertEqual(calls, [400.0, 800.0])

    def test_fragment_cache_rekeys_when_core_fragment_contract_changes(self) -> None:
        from backend.app import pipeline

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls = 0
            chart = {
                "notes": [
                    {"id": "first", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
                    {"id": "second", "lane": 1, "start_ms": 3000.0, "end_ms": 3000.0},
                ],
            }
            dimensions = {
                "rc-total": {
                    "scope": "RC",
                    "intervals": [TimeInterval(0.0, 4000.0)],
                },
            }

            def segmenter(payload: dict[str, Any]) -> list[dict[str, Any]]:
                nonlocal calls
                calls += 1
                return [{
                    "note_ids": ["first", "second"],
                    "start_ms": payload["interval"]["start_ms"],
                    "end_ms": payload["interval"]["end_ms"],
                }]

            def run(validation_fingerprint: str) -> None:
                with patch.object(
                    pipeline,
                    "_fragment_cache_contract_fingerprint",
                    return_value=validation_fingerprint,
                ):
                    _fragment_cache(
                        store,
                        chart,
                        "chart-fingerprint",
                        dimensions,
                        2.0,
                        5.0,
                        10.0,
                        30.0,
                        {"id": "custom-segmenter", "version": "1", "source_sha256": "plugin"},
                        segmenter,
                    )

            try:
                run("contract-v1")
                run("contract-v1")
                self.assertEqual(calls, 1)
                run("contract-v2")
                self.assertEqual(calls, 2)
            finally:
                store.close()

    def test_cached_alignment_revalidates_source_after_cache_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            inputs = {"chart": "chart-key", "replay": "replay-key"}
            module = {"id": "alignment", "version": "1", "source_sha256": "source"}
            parameters = {"rule_version": "osu-stable-v1"}
            expected = {"validated": True}
            _cached_stage(
                store,
                "alignment",
                inputs,
                module,
                parameters,
                lambda: expected,
            )
            validation_calls = 0

            def validate_source() -> None:
                nonlocal validation_calls
                validation_calls += 1
                if validation_calls == 2:
                    raise ValueError("authorized source changed during alignment cache lookup")

            with self.assertRaisesRegex(ValueError, "source changed"):
                _cached_alignment_stage(
                    store,
                    inputs,
                    module,
                    parameters,
                    lambda: self.fail("the aligned result should already be cached"),
                    None,
                    validate_source,
                )

            self.assertEqual(validation_calls, 2)

            validation_calls = 0
            cached_alignment, _, cache_hit = _cached_alignment_stage(
                store,
                inputs,
                module,
                parameters,
                lambda: self.fail("the aligned result should already be cached"),
                None,
                validate_source,
                skip_cached_validation=True,
            )
            self.assertEqual(cached_alignment, expected)
            self.assertTrue(cache_hit)
            self.assertEqual(validation_calls, 0)
            store.close()

    def test_endurance_budget_uses_whole_long_fragments_across_replays(self) -> None:
        candidates = [
            {"id": "long-a", "duration_class": "endurance", "difficulty": 9, "duration_seconds": 31, "replay_id": "r1"},
            {"id": "long-b", "duration_class": "endurance", "difficulty": 8, "duration_seconds": 32, "replay_id": "r2"},
            {"id": "regular", "duration_class": "regular", "difficulty": 10, "duration_seconds": 20, "replay_id": "r3"},
        ]
        selected = _select_for_dimension(candidates, 45, "endurance")
        self.assertEqual(selected["ids"], ["long-a", "long-b"])
        self.assertEqual(selected["effective_seconds"], 63)

        regular = _select_for_dimension(candidates, 45, "regular")
        self.assertEqual(regular["ids"], ["regular", "long-a"])
        self.assertEqual(regular["effective_seconds"], 51)

    def test_custom_segmenter_is_cached_by_module_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            chart = {
                "notes": [
                    {"id": "n1", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
                    {"id": "n2", "lane": 1, "start_ms": 1500.0, "end_ms": 1500.0},
                ],
            }
            dimensions = {
                "rc-total": {
                    "id": "rc-total",
                    "level": "total",
                    "scope": "RC",
                    "intervals": [TimeInterval(100.0, 6000.0)],
                },
            }
            calls = {"count": 0}

            def segmenter(payload: dict[str, Any]) -> list[dict[str, Any]]:
                calls["count"] += 1
                notes = payload["notes"]
                return [{
                    "note_ids": [note["id"] for note in notes],
                    "start_ms": float(notes[0]["start_ms"]),
                    "end_ms": max(float(note.get("end_ms", note["start_ms"])) for note in notes),
                }]

            first = _fragment_cache(
                store, chart, "chart", dimensions, 2, 5, 10, 30,
                {"id": "custom-segmenter", "version": "1", "source_sha256": "a"},
                segmenter,
            )
            second = _fragment_cache(
                store, chart, "chart", dimensions, 2, 5, 10, 30,
                {"id": "custom-segmenter", "version": "1", "source_sha256": "a"},
                segmenter,
            )
            changed = _fragment_cache(
                store, chart, "chart", dimensions, 2, 5, 10, 30,
                {"id": "custom-segmenter", "version": "2", "source_sha256": "b"},
                segmenter,
            )

            self.assertEqual(first, second)
            self.assertEqual(first["rc-total"][0]["start_ms"], 1000.0)
            self.assertEqual(first["rc-total"][0]["end_ms"], 1500.0)
            self.assertEqual(changed["rc-total"][0]["note_ids"], ["n1", "n2"])
            self.assertEqual(calls["count"], 2)
            store.close()

    def test_fragment_cache_splits_sparse_excerpt_on_original_note_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            chart = {
                "notes": [
                    {"id": "n1", "lane": 0, "start_ms": 3500.0, "end_ms": 3500.0},
                    {"id": "n2", "lane": 1, "start_ms": 4300.0, "end_ms": 4300.0},
                    {"id": "unlabeled", "lane": 2, "start_ms": 10000.0, "end_ms": 10000.0},
                    {"id": "n3", "lane": 2, "start_ms": 13500.0, "end_ms": 13500.0},
                    {"id": "n4", "lane": 3, "start_ms": 18100.0, "end_ms": 18100.0},
                    {"id": "chart-end", "lane": 3, "start_ms": 25000.0, "end_ms": 25000.0},
                ],
            }
            dimensions = {
                "rc-stream": {
                    "id": "rc-stream",
                    "level": "major",
                    "scope": "RC",
                    "intervals": [
                        TimeInterval(0.0, 4000.0),
                        TimeInterval(4200.0, 9000.0),
                        TimeInterval(12000.0, 16000.0),
                        TimeInterval(18000.0, 21000.0),
                    ],
                },
            }

            fragments = _fragment_cache(
                store,
                chart,
                "chart",
                dimensions,
                2,
                5,
                10,
                30,
                {"id": "note-gap-segmenter", "version": "1"},
            )["rc-stream"]
            store.close()
            valid_fragments = [
                fragment
                for fragment in fragments
                if fragment["duration_class"] is not None
            ]

            self.assertEqual(len(fragments), 3)
            self.assertEqual(
                [fragment["duration_seconds"] for fragment in fragments],
                [0.8, 0.0, 0.0],
            )
            self.assertEqual(
                [fragment["note_ids"] for fragment in fragments],
                [["n1", "n2"], ["n3"], ["n4"]],
            )
            self.assertEqual([fragment["duration_class"] for fragment in fragments], [None, None, None])
            self.assertEqual([fragment["timeline_duration_seconds"] for fragment in fragments], [5.4, 6.9, 9.2])
            self.assertEqual(fragments[2]["timeline_duration_seconds"], 9.2)
            self.assertNotIn(
                "unlabeled",
                [note_id for fragment in fragments for note_id in fragment["note_ids"]],
            )

    def test_fragment_cache_keeps_trailing_tag_blank_after_last_included_note(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            chart = {
                "notes": [
                    {"id": "included", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
                    {"id": "outside", "lane": 1, "start_ms": 10000.0, "end_ms": 10000.0},
                ],
            }
            dimensions = {
                "rc-stream": {
                    "id": "rc-stream",
                    "level": "major",
                    "scope": "RC",
                    "intervals": [
                        TimeInterval(0.0, 500.0),
                        TimeInterval(500.0, 4000.0),
                        TimeInterval(7000.0, 9000.0),
                    ],
                },
            }

            fragments = _fragment_cache(
                store,
                chart,
                "chart",
                dimensions,
                2,
                0,
                10,
                30,
                {"id": "note-gap-segmenter", "version": "1"},
            )["rc-stream"]
            store.close()

            self.assertEqual(len(fragments), 1)
            self.assertEqual(fragments[0]["start_ms"], 1000.0)
            self.assertEqual(fragments[0]["end_ms"], 10000.0)
            self.assertEqual(fragments[0]["note_ids"], ["included"])
            self.assertEqual(fragments[0]["duration_seconds"], 0.0)
            self.assertEqual(fragments[0]["timeline_duration_seconds"], 9.0)

    def test_fragment_cache_splits_only_when_excerpt_note_gap_exceeds_two_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            chart = {
                "notes": [
                    {"id": "first", "lane": 0, "start_ms": 1000.0, "end_ms": 1000.0},
                    {"id": "exact-gap", "lane": 1, "start_ms": 3000.0, "end_ms": 3000.0},
                    {"id": "over-gap", "lane": 2, "start_ms": 5001.0, "end_ms": 5001.0},
                ],
            }
            dimensions = {
                "rc-stream": {
                    "id": "rc-stream",
                    "level": "major",
                    "scope": "RC",
                    "intervals": [
                        TimeInterval(500.0, 1500.0),
                        TimeInterval(2500.0, 3500.0),
                        TimeInterval(4500.0, 6000.0),
                    ],
                },
            }

            fragments = _fragment_cache(
                store,
                chart,
                "chart",
                dimensions,
                2,
                0,
                10,
                30,
                {"id": "note-gap-segmenter", "version": "1"},
            )["rc-stream"]
            store.close()

            self.assertEqual(
                [fragment["note_ids"] for fragment in fragments],
                [["first", "exact-gap"], ["over-gap"]],
            )
            self.assertEqual(fragments[0]["start_ms"], 1000.0)
            self.assertEqual(fragments[0]["end_ms"], 4000.5)
            self.assertEqual(fragments[0]["duration_seconds"], 2.0)
            self.assertEqual(fragments[1]["start_ms"], 4000.5)
            self.assertEqual(fragments[1]["end_ms"], 5001.0)
            self.assertEqual(fragments[1]["duration_seconds"], 0.0)

    def test_cache_key_includes_stage_parameters_and_module_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls = {"count": 0}

            def compute(value: int) -> dict[str, int]:
                calls["count"] += 1
                return {"value": value}

            first, _ = _cached_stage(
                store,
                "difficulty",
                {"chart": "chart-v1"},
                {"id": "fixed-density", "source": "sha-a"},
                {"od": 8},
                lambda: compute(8),
            )
            second, _ = _cached_stage(
                store,
                "difficulty",
                {"chart": "chart-v1"},
                {"id": "fixed-density", "source": "sha-a"},
                {"od": 8},
                lambda: compute(99),
            )
            changed_od, _ = _cached_stage(
                store,
                "difficulty",
                {"chart": "chart-v1"},
                {"id": "fixed-density", "source": "sha-a"},
                {"od": 9},
                lambda: compute(9),
            )
            changed_module, _ = _cached_stage(
                store,
                "difficulty",
                {"chart": "chart-v1"},
                {"id": "fixed-density", "source": "sha-b"},
                {"od": 8},
                lambda: compute(80),
            )
            self.assertEqual(first, {"value": 8})
            self.assertEqual(second, first)
            self.assertEqual(changed_od, {"value": 9})
            self.assertEqual(changed_module, {"value": 80})
            self.assertEqual(calls["count"], 3)
            store.close()

    def test_custom_module_identity_is_combined_with_stage_implementation_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            implementation = root / "alignment.py"
            implementation.write_text("implementation = 1\n", encoding="utf-8")
            calls = {"count": 0}

            def compute() -> dict[str, int]:
                calls["count"] += 1
                return {"value": calls["count"]}

            first, _ = _cached_stage(
                store,
                "alignment",
                {"replay": "replay-v1"},
                {
                    "id": "custom-alignment",
                    "version": "1.0",
                    "source_sha256": "custom-source-a",
                    "manifest_sha256": "custom-manifest",
                },
                {},
                compute,
                implementation,
            )
            changed_module, _ = _cached_stage(
                store,
                "alignment",
                {"replay": "replay-v1"},
                {
                    "id": "custom-alignment",
                    "version": "1.0",
                    "source_sha256": "custom-source-b",
                    "manifest_sha256": "custom-manifest",
                },
                {},
                compute,
                implementation,
            )

            self.assertEqual(first, {"value": 1})
            self.assertEqual(changed_module, {"value": 2})
            self.assertEqual(calls["count"], 2)
            store.close()

    def test_accuracy_windows_filter_and_select_fragments_independently(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            dimension = {
                "id": "rc-total",
                "label": "RC 总值",
                "level": "total",
                "scope": "RC",
            }
            fragments = [
                {
                    "id": "only-50",
                    "dimension_id": "rc-total",
                    "parent_id": None,
                    "dimension_level": "total",
                    "scope": "RC",
                    "duration_class": "regular",
                    "duration_seconds": 12.0,
                    "difficulty": 8.0,
                    "scorable_notes": 12,
                    "accuracy_by_window": {"50": 0.9, "100": 0.8, "200": 0.7},
                    "replay_id": "replay-50",
                    "chart_hash": "chart-50",
                    "replay_name": "50.mrv",
                    "chart_name": "50.mc",
                    "source": "malody",
                },
                {
                    "id": "only-100",
                    "dimension_id": "rc-total",
                    "parent_id": None,
                    "dimension_level": "total",
                    "scope": "RC",
                    "duration_class": "regular",
                    "duration_seconds": 12.0,
                    "difficulty": 9.0,
                    "scorable_notes": 12,
                    "accuracy_by_window": {"50": 0.8, "100": 0.9, "200": 0.7},
                    "replay_id": "replay-100",
                    "chart_hash": "chart-100",
                    "replay_name": "100.mrv",
                    "chart_name": "100.mc",
                    "source": "malody",
                },
                {
                    "id": "only-200",
                    "dimension_id": "rc-total",
                    "parent_id": None,
                    "dimension_level": "total",
                    "scope": "RC",
                    "duration_class": "regular",
                    "duration_seconds": 12.0,
                    "difficulty": 10.0,
                    "scorable_notes": 12,
                    "accuracy_by_window": {"50": 0.8, "100": 0.8, "200": 0.9},
                    "replay_id": "replay-200",
                    "chart_hash": "chart-200",
                    "replay_name": "200.mrv",
                    "chart_name": "200.mc",
                    "source": "malody",
                },
                {
                    "id": "no-accuracy",
                    "dimension_id": "rc-total",
                    "parent_id": None,
                    "dimension_level": "total",
                    "scope": "RC",
                    "duration_class": "regular",
                    "duration_seconds": 12.0,
                    "difficulty": 11.0,
                    "scorable_notes": 12,
                    "accuracy_by_window": {"50": None, "100": None, "200": None},
                    "replay_id": "replay-no-accuracy",
                    "chart_hash": "chart-no-accuracy",
                    "replay_name": "no-accuracy.mrv",
                    "chart_name": "no-accuracy.mc",
                    "source": "malody",
                },
                {
                    "id": "not-selected",
                    "dimension_id": "rc-total",
                    "parent_id": None,
                    "dimension_level": "total",
                    "scope": "RC",
                    "duration_class": "regular",
                    "duration_seconds": 12.0,
                    "difficulty": 1.0,
                    "scorable_notes": 12,
                    "accuracy_by_window": {"50": 0.95, "100": 0.95, "200": 0.95},
                    "replay_id": "replay-extra",
                    "chart_hash": "chart-extra",
                    "replay_name": "extra.mrv",
                    "chart_name": "extra.mc",
                    "source": "malody",
                },
            ]
            result, details = _dimension_values(
                store=store,
                node_worker=None,
                node_fingerprint="test",
                dimension=dimension,
                fragments=fragments,
                miss_windows=(50, 100, 200),
                parameters={
                    "budgets": {
                        "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
                        "parent": {"burst": 500.0, "regular": 12.0, "endurance": 1000.0},
                    },
                    "weight_by": "duration",
                    "burst_max_seconds": 10.0,
                    "regular_max_seconds": 30.0,
                },
                fusion_ids=["weighted-mean"],
                min_accuracy=0.9,
                accuracy_calculators={},
                accuracy_module_identities={},
                difficulty_calculator=None,
                difficulty_module_identity={"id": "test"},
                selector=None,
                selector_module_identity={"id": "difficulty-rank-truncate", "version": "1"},
                custom_fusion=None,
                custom_fusion_identity=None,
            )

            self.assertEqual([
                result["quality"]["regular"][str(window)]["selected_segments"]
                for window in (50, 100, 200)
            ], [1, 1, 1])
            for window in (50, 100, 200):
                quality = result["quality"]["regular"][str(window)]
                self.assertEqual(quality["candidate_segments"], 5)
                self.assertEqual(quality["eligible_segments"], 2)
                self.assertEqual(quality["rejected_no_accuracy"], 1)
                self.assertEqual(quality["rejected_below_accuracy"], 2)
                self.assertEqual(quality["rejected_low_accuracy"], 2)
                self.assertEqual(quality["rejected_unavailable_accuracy"], 1)
                self.assertEqual(quality["not_selected_by_budget"], 1)
            self.assertEqual([
                result["values"]["regular"][str(window)]["weighted"]
                for window in (50, 100, 200)
            ], [7.578947368421052, 8.526315789473685, 9.473684210526317])
            for window in (50, 100, 200):
                window_details = [item for item in details if item["window_ms"] == window]
                self.assertEqual(len(window_details), 2)
                selected_details = [item for item in window_details if item["selected_for_budgets"]]
                self.assertEqual(len(selected_details), 1)
                self.assertEqual(selected_details[0]["selected_for_budgets"], ["regular"])
            store.close()

    def test_custom_selector_chooses_only_whole_valid_fragments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            dimension = {"id": "rc-total", "label": "RC", "level": "total", "scope": "RC"}
            fragments = [{
                "id": "selected",
                "dimension_id": "rc-total",
                "parent_id": None,
                "dimension_level": "total",
                "scope": "RC",
                "duration_class": "regular",
                "duration_seconds": 12.0,
                "difficulty": 8.0,
                "scorable_notes": 16,
                "accuracy_by_window": {"100": 0.95},
                "replay_id": "r",
                "chart_hash": "c",
                "replay_name": "r.mrv",
                "chart_name": "c.mc",
                "source": "malody",
            }]
            calls: list[dict[str, object]] = []

            def selector(payload: dict[str, object]) -> list[str]:
                calls.append(payload)
                if not payload["fragments"]:
                    return []
                return [payload["fragments"][0]["id"]]

            hydrated_scopes: list[str] = []

            def hydrate_selected(selected_fragments: list[dict[str, Any]]) -> None:
                for fragment in selected_fragments:
                    hydrated_scopes.append(str(fragment.get("scope")))
                    fragment["notes"] = []
                    fragment["observations"] = []
                    fragment["overall_difficulty"] = 8.0
                    fragment["chart_fingerprint"] = "chart-fingerprint"

            try:
                with patch("backend.app.pipeline._recompute_joined", return_value=8.5):
                    values, _ = _dimension_values(
                        store=store,
                        node_worker=None,
                        node_fingerprint="test",
                        dimension=dimension,
                        fragments=fragments,
                        miss_windows=(100,),
                        parameters={
                            "budgets": {
                                "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
                                "parent": {"burst": 500.0, "regular": 12.0, "endurance": 1000.0},
                            },
                            "weight_by": "notes",
                            "joined_od_weight_by": "duration",
                            "burst_max_seconds": 10.0,
                            "regular_max_seconds": 30.0,
                        },
                        fusion_ids=["weighted-mean", "recompute-joined"],
                        min_accuracy=0.9,
                        accuracy_calculators={},
                        accuracy_module_identities={},
                        difficulty_calculator=None,
                        difficulty_module_identity={"id": "test-difficulty"},
                        selector=selector,
                        selector_module_identity={"id": "custom-selector", "version": "1.0", "source_sha256": "sha"},
                        custom_fusion=None,
                        custom_fusion_identity=None,
                        hydrate_selected_fragments=hydrate_selected,
                    )
                self.assertTrue(calls)
                self.assertEqual(next(call["target_seconds"] for call in calls if call["fragments"]), 12.0)
                self.assertEqual(values["values"]["regular"]["100"]["weighted"], 8.0)
                self.assertEqual(values["values"]["regular"]["100"]["recomputed"], 8.5)
                self.assertEqual(hydrated_scopes, ["RC"])
            finally:
                store.close()

    def test_selector_output_must_keep_difficulty_descending(self) -> None:
        from backend.app.pipeline import _validate_selection_difficulty_order

        _validate_selection_difficulty_order([
            {"difficulty": 9.0},
            {"difficulty": 8.0},
            {"difficulty": 8.0},
        ])
        with self.assertRaisesRegex(ValueError, "难度从高到低"):
            _validate_selection_difficulty_order([
                {"difficulty": 8.0},
                {"difficulty": 9.0},
            ])

    def test_selector_cache_key_includes_scorable_note_count(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            dimension = {"id": "rc-total", "label": "RC", "level": "total", "scope": "RC"}
            fragments = [{
                "id": "fragment",
                "dimension_id": "rc-total",
                "parent_id": None,
                "dimension_level": "total",
                "scope": "RC",
                "duration_class": "regular",
                "duration_seconds": 12.0,
                "difficulty": 8.0,
                "scorable_notes": 1,
                "accuracy_by_window": {"100": 0.95},
                "replay_id": "replay",
                "chart_hash": "chart",
                "replay_name": "replay.mrv",
                "chart_name": "chart.mc",
                "source": "malody",
            }]
            selector_calls = 0

            def selector(payload: dict[str, Any]) -> list[str]:
                nonlocal selector_calls
                if payload["duration_class"] != "regular" or not payload["fragments"]:
                    return []
                selector_calls += 1
                return (
                    [payload["fragments"][0]["id"]]
                    if payload["fragments"][0]["scorable_notes"] >= 2
                    else []
                )

            def run_dimension() -> dict[str, Any]:
                values, _ = _dimension_values(
                    store=store,
                    node_worker=None,
                    node_fingerprint="test",
                    dimension=dimension,
                    fragments=fragments,
                    miss_windows=(100,),
                    parameters={
                        "budgets": {
                            "sub": {"burst": 100.0, "regular": 500.0, "endurance": 500.0},
                            "parent": {"burst": 500.0, "regular": 12.0, "endurance": 1000.0},
                        },
                        "weight_by": "notes",
                        "burst_max_seconds": 10.0,
                        "regular_max_seconds": 30.0,
                    },
                    fusion_ids=["weighted-mean"],
                    min_accuracy=0.9,
                    accuracy_calculators={},
                    accuracy_module_identities={},
                    difficulty_calculator=None,
                    difficulty_module_identity={"id": "test-difficulty"},
                    selector=selector,
                    selector_module_identity={
                        "id": "note-count-selector",
                        "version": "1",
                        "source_sha256": "selector-source",
                    },
                    custom_fusion=None,
                    custom_fusion_identity=None,
                )
                return values

            try:
                first = run_dimension()
                fragments[0]["scorable_notes"] = 2
                second = run_dimension()
                self.assertEqual(first["quality"]["regular"]["100"]["selected_segments"], 0)
                self.assertEqual(second["quality"]["regular"]["100"]["selected_segments"], 1)
                self.assertEqual(selector_calls, 2)
            finally:
                store.close()

    def test_difficulty_cache_includes_local_adapter_fingerprint(self) -> None:
        class TestNodeWorker:
            def __init__(self) -> None:
                self.difficulty_calls = 0

            def request(self, operation: str, *_: Any) -> dict[str, float]:
                if operation != "difficulty":
                    raise AssertionError(f"Unexpected Node operation: {operation}")
                self.difficulty_calls += 1
                return {"rcValue": 8.0, "lnValue": 0.0}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            worker = TestNodeWorker()
            notes = [{"id": "note", "lane": 0, "start_ms": 100.0, "end_ms": 100.0}]

            def run_with_adapter(adapter_fingerprint: str) -> dict[str, float | None]:
                with patch(
                    "backend.app.pipeline._difficulty_adapter_fingerprint",
                    return_value=adapter_fingerprint,
                ):
                    return _difficulty_for_notes(
                        store,
                        worker,
                        notes,
                        100.0,
                        8.0,
                        "chart",
                        "node",
                    )

            try:
                run_with_adapter("adapter-v1")
                run_with_adapter("adapter-v1")
                run_with_adapter("adapter-v2")
                self.assertEqual(worker.difficulty_calls, 2)
            finally:
                store.close()

    def test_difficulty_cache_includes_custom_module_origin(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            notes = [{"id": "note", "lane": 0, "start_ms": 100.0, "end_ms": 100.0}]

            def calculate(payload: dict[str, object]) -> dict[str, float]:
                return {"rcValue": float(payload["origin_ms"]), "lnValue": 0.0}

            first = _difficulty_for_notes(
                store,
                None,
                notes,
                100.0,
                8.0,
                "chart",
                "node",
                calculate,
                {"id": "origin-aware", "version": "1"},
            )
            second = _difficulty_for_notes(
                store,
                None,
                notes,
                200.0,
                8.0,
                "chart",
                "node",
                calculate,
                {"id": "origin-aware", "version": "1"},
            )

            self.assertEqual(first["rcValue"], 100.0)
            self.assertEqual(second["rcValue"], 200.0)
            store.close()

    def test_custom_difficulty_cache_rekeys_when_local_adapter_changes(self) -> None:
        from backend.app import pipeline

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls = 0
            notes = [{"id": "note", "lane": 0, "start_ms": 100.0, "end_ms": 100.0}]

            def calculate(_: dict[str, object]) -> dict[str, float]:
                nonlocal calls
                calls += 1
                return {"rcValue": 8.0, "lnValue": 0.0}

            def run(adapter: str) -> dict[str, float | None]:
                with patch.object(pipeline, "_difficulty_adapter_fingerprint", return_value=adapter):
                    return _difficulty_for_notes(
                        store,
                        None,
                        notes,
                        100.0,
                        8.0,
                        "chart",
                        "node",
                        calculate,
                        {"id": "custom-difficulty", "version": "1", "source_sha256": "plugin"},
                    )

            run("adapter-v1")
            run("adapter-v1")
            self.assertEqual(calls, 1)
            run("adapter-v2")
            self.assertEqual(calls, 2)
            store.close()

    def test_parser_identity_changes_parse_and_alignment_dependency_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls: list[str] = []

            def parse(parser_version: str) -> dict[str, str]:
                calls.append(parser_version)
                return {"parser": parser_version}

            first_parse, first_parse_key = _cached_stage(
                store,
                "chart_parse",
                {"input_sha256": "same-file"},
                {"id": "custom-chart-parser", "version": "1", "source_sha256": "source-1"},
                {},
                lambda: parse("1"),
            )
            second_parse, second_parse_key = _cached_stage(
                store,
                "chart_parse",
                {"input_sha256": "same-file"},
                {"id": "custom-chart-parser", "version": "2", "source_sha256": "source-2"},
                {},
                lambda: parse("2"),
            )
            _, first_alignment_key = _cached_stage(
                store,
                "alignment",
                {"chart_parse": first_parse_key, "replay_parse": "replay-key"},
                {"id": "alignment", "version": "1"},
                {},
                lambda: {"parse": first_parse},
            )
            _, second_alignment_key = _cached_stage(
                store,
                "alignment",
                {"chart_parse": second_parse_key, "replay_parse": "replay-key"},
                {"id": "alignment", "version": "1"},
                {},
                lambda: {"parse": second_parse},
            )

            self.assertNotEqual(first_parse_key, second_parse_key)
            self.assertNotEqual(first_alignment_key, second_alignment_key)
            self.assertEqual(calls, ["1", "2"])
            store.close()


@unittest.skipUnless(
    shutil.which("node")
    and _REWORK_SOURCE_ROOT.is_dir()
    and _BAKA_SOURCE_ROOT.is_dir(),
    "authorized algorithm sources or Node.js are unavailable",
)
class PipelineFailureDiagnosticsTests(unittest.TestCase):
    def test_no_accepted_replays_error_lists_bounded_file_rejection_details(self) -> None:
        import backend.app.pipeline as pipeline_module

        reject_all = True
        difficulty_calls = [0]

        class TestRegistry:
            @staticmethod
            def list_modules(trusted: dict[str, Any]) -> list[dict[str, Any]]:
                return ModuleRegistry().list_modules(trusted) + [
                    {
                        "id": "failure-test-alignment",
                        "stage": "alignment",
                        "language": "Python",
                        "version": "1",
                        "parameters": {},
                    },
                    {
                        "id": "failure-test-classifier",
                        "stage": "classifier",
                        "language": "Python",
                        "version": "1",
                        "parameters": {},
                    },
                    {
                        "id": "failure-test-difficulty",
                        "stage": "difficulty",
                        "language": "Python",
                        "version": "1",
                        "parameters": {},
                    },
                    {
                        "id": "failure-test-accuracy",
                        "stage": "rc_accuracy",
                        "language": "Python",
                        "version": "1",
                        "parameters": {},
                    },
                ]

            @staticmethod
            def load_module(module_id: str, _: dict[str, Any]) -> SimpleNamespace:
                def align(payload: dict[str, Any]) -> dict[str, Any]:
                    replay_path = payload["replay"]["path"]
                    if reject_all or Path(replay_path).name not in {
                        "00-replay.mrv",
                        "01-replay.mrv",
                        "02-replay.mrv",
                    }:
                        raise ReplayAlignmentError(
                            f"bad replay {replay_path} paired with "
                            f"{payload['chart']['path']} " + ("x" * 400)
                        )
                    chart = payload["chart"]
                    return {
                        "source": payload["source"],
                        "observations": [{
                            "note_id": note["id"],
                            "lane": note["lane"],
                            "time_ms": note["start_ms"],
                            "event_time_ms": note["start_ms"],
                            "delta_ms": 0.0,
                            "kind": "tap",
                            "matched": True,
                            "category": "best",
                        } for note in chart["notes"]],
                        "hold_tails": [],
                    }

                def classify(payload: dict[str, Any]) -> list[dict[str, Any]]:
                    if Path(payload["chart"]["path"]).name == "bad-chart.mc":
                        raise NodeWorkerRequestError(
                            "Stacked note at 29743, column 2, coincides with 3"
                        )
                    return [{
                        "family": "Stream",
                        "subtype": "Trill",
                        "start_ms": 0.0,
                        "end_ms": 12000.0,
                    }]

                def difficulty(_: dict[str, Any]) -> dict[str, float]:
                    difficulty_calls[0] += 1
                    if not reject_all and difficulty_calls[0] == 1:
                        raise NodeWorkerRequestError(
                            "Beatmap has no hitobjects after conversion"
                        )
                    return {"rcValue": 8.0, "lnValue": 0.0}

                runners = {
                    "failure-test-alignment": align,
                    "failure-test-classifier": classify,
                    "failure-test-difficulty": difficulty,
                    "failure-test-accuracy": lambda _: 0.98,
                }
                if module_id not in runners:
                    raise KeyError(module_id)
                return SimpleNamespace(run=runners[module_id])

        class TestBakaToolkit:
            @staticmethod
            def scoring_fingerprint(include_osu_parser: bool = True) -> str:
                return "test-scoring-fingerprint"

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "sample.mc"
            chart_data = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 150}],
                "note": [
                    {"beat": [index // 2, index % 2, 2], "column": index % 4}
                    for index in range(60)
                ],
            }
            chart_bytes = json.dumps(chart_data, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            bad_chart_data = {
                **chart_data,
                "meta": {**chart_data["meta"], "title": "Bad chart"},
            }
            bad_chart_bytes = json.dumps(bad_chart_data, separators=(",", ":")).encode("utf-8")
            bad_chart_path = root / "bad-chart.mc"
            bad_chart_path.write_bytes(bad_chart_bytes)
            bad_chart_hash = hashlib.md5(bad_chart_bytes).hexdigest()
            items = []
            for index in range(10):
                item_chart_path = bad_chart_path if index == 0 else chart_path
                item_chart_hash = bad_chart_hash if index == 0 else chart_hash
                replay_bytes = (
                    _custom_test_replay(item_chart_hash, 60)
                    + _proto_bytes(20, str(index).encode("ascii"))
                )
                replay_hash = hashlib.sha256(replay_bytes).hexdigest()
                replay_path = root / f"{index:02d}-replay.mrv"
                replay_path.write_bytes(replay_bytes)
                items.append({
                    "eligible": True,
                    "source": "malody",
                    "player_key": "malody:id:42:name:pipeline player",
                    "replay_hash": replay_hash,
                    "replay_path": str(replay_path),
                    "chart_path": str(item_chart_path),
                })
            scan = {
                "module_config": {
                    "module_selection": {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                },
                "items": items,
            }
            store = Store(root / "metrics.sqlite3")
            trusted_modules = {
                module_id: {
                    "source_sha256": f"{module_id}-source",
                    "manifest_sha256": f"{module_id}-manifest",
                }
                for module_id in (
                    "failure-test-alignment",
                    "failure-test-classifier",
                    "failure-test-difficulty",
                    "failure-test-accuracy",
                )
            }
            configuration = {
                "module_selection": {
                    "alignment": "failure-test-alignment",
                    "classifier": "failure-test-classifier",
                    "difficulty": "failure-test-difficulty",
                    "rc_accuracy": "failure-test-accuracy",
                },
                "parameters": {"miss_windows_ms": [100]},
            }
            try:
                with (
                    patch.object(
                        pipeline_module,
                        "_node_source_fingerprint",
                        return_value="test-node-fingerprint",
                    ),
                    patch.object(pipeline_module, "BakaToolkit", TestBakaToolkit),
                ):
                    with self.assertRaises(ValueError) as caught:
                        run_player_analysis(
                            store=store,
                            node_worker=SimpleNamespace(),
                            module_registry=TestRegistry(),
                            trusted_modules=trusted_modules,
                            scan=scan,
                            player={"key": "malody:id:42:name:pipeline player", "name": "Pipeline Player"},
                            configuration=configuration,
                        )
                    reject_all = False
                    normal_result = run_player_analysis(
                        store=store,
                        node_worker=SimpleNamespace(),
                        module_registry=TestRegistry(),
                        trusted_modules=trusted_modules,
                        scan=scan,
                        player={"key": "malody:id:42:name:pipeline player", "name": "Pipeline Player"},
                        configuration=configuration,
                    )
            finally:
                store.close()

        message = str(caught.exception)
        self.assertIn("拒绝 10 个", message)
        self.assertIn("最多显示 8 条", message)
        self.assertIn("00-replay.mrv", message)
        self.assertIn("07-replay.mrv", message)
        self.assertNotIn("08-replay.mrv", message)
        self.assertIn("另有 2 个回放的原因未显示", message)
        self.assertIn("bad replay 00-replay.mrv paired with bad-chart.mc", message)
        self.assertNotIn(str(root), message)
        self.assertLess(len(message), 3000)
        self.assertIn("…", message)
        self.assertEqual(normal_result["alignment"]["validated_replays"], 1)
        self.assertEqual(normal_result["alignment"]["rejected_replays"], 9)
        self.assertEqual(normal_result["exclusions"]["回放对齐或谱面分析失败"], 9)
        stacked_note_rejections = [
            rejection
            for rejection in normal_result["alignment"]["replay_rejections"]
            if rejection["replay"] == "00-replay.mrv"
        ]
        self.assertEqual(
            stacked_note_rejections,
            [{
                "replay": "00-replay.mrv",
                "chart": "bad-chart.mc",
                "reason": "Stacked note at 29743, column 2, coincides with 3",
            }],
        )
        conversion_rejections = [
            rejection
            for rejection in normal_result["alignment"]["replay_rejections"]
            if rejection["replay"] == "01-replay.mrv"
        ]
        self.assertEqual(
            conversion_rejections,
            [{
                "replay": "01-replay.mrv",
                "chart": "sample.mc",
                "reason": "Beatmap has no hitobjects after conversion",
            }],
        )


class PipelineCacheIntegrationTests(unittest.TestCase):
    def test_malody_analysis_initialization_reuses_parser_fingerprints(self) -> None:
        import backend.app.module_runtime as module_runtime
        import backend.app.pipeline as pipeline_module

        class InitializationReached(Exception):
            pass

        def stop_after_initialization() -> Any:
            raise InitializationReached
            yield {}

        matcher_fingerprint_calls = 0
        scoring_fingerprint_calls: list[bool] = []

        def matcher_fingerprint() -> str:
            nonlocal matcher_fingerprint_calls
            matcher_fingerprint_calls += 1
            return "matcher-fingerprint"

        def scoring_fingerprint(include_osu_parser: bool = True) -> str:
            scoring_fingerprint_calls.append(include_osu_parser)
            return "scoring-fingerprint"

        fake_toolkit = SimpleNamespace(
            fingerprint=matcher_fingerprint,
            scoring_fingerprint=scoring_fingerprint,
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            scan = {
                "module_config": {
                    "module_selection": {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                },
            }
            player = {
                "key": "malody-player",
                "source": "malody",
                "sources": ["malody"],
                "replay_count": 1,
            }
            registry = ModuleRegistry(root / "modules")
            try:
                with (
                    patch.object(
                        pipeline_module,
                        "_selected_player_items",
                        return_value=stop_after_initialization(),
                    ),
                    patch.object(pipeline_module, "_DiskBackedSequence", return_value=[]),
                    patch.object(pipeline_module, "_node_source_fingerprint", return_value="node"),
                    patch.object(pipeline_module, "BakaToolkit", return_value=fake_toolkit),
                    patch.object(
                        module_runtime,
                        "_builtin_source_fingerprint",
                        wraps=module_runtime._builtin_source_fingerprint,
                    ) as parser_source_fingerprint,
                    patch.object(
                        pipeline_module,
                        "resolve_stage_module",
                        wraps=pipeline_module.resolve_stage_module,
                    ) as resolve_parser,
                    patch.object(
                        pipeline_module,
                        "_source_digest",
                        wraps=pipeline_module._source_digest,
                    ) as source_digest,
                ):
                    with self.assertRaises(InitializationReached):
                        run_player_analysis(
                            store=store,
                            node_worker=None,
                            module_registry=registry,
                            trusted_modules={},
                            scan=scan,
                            player=player,
                            configuration={},
                        )

                    self.assertEqual(
                        [call.args[3] for call in resolve_parser.call_args_list],
                        ["replay_parser", "chart_parser"],
                    )
                    self.assertEqual(parser_source_fingerprint.call_count, 2)
                    self.assertEqual(matcher_fingerprint_calls, 0)
                    digested_sources = [call.args[0][0].name for call in source_digest.call_args_list]
                    self.assertEqual(digested_sources.count("alignment.py"), 1)
                    self.assertEqual(digested_sources.count("algorithms.py"), 1)
                    self.assertEqual(scoring_fingerprint_calls, [False])

                player["sources"] = ["malody", "osu"]
                with (
                    patch.object(
                        pipeline_module,
                        "_selected_player_items",
                        return_value=stop_after_initialization(),
                    ),
                    patch.object(pipeline_module, "_DiskBackedSequence", return_value=[]),
                    patch.object(pipeline_module, "_node_source_fingerprint", return_value="node"),
                    patch.object(pipeline_module, "BakaToolkit", return_value=fake_toolkit),
                ):
                    with self.assertRaises(InitializationReached):
                        run_player_analysis(
                            store=store,
                            node_worker=None,
                            module_registry=registry,
                            trusted_modules={},
                            scan=scan,
                            player=player,
                            configuration={},
                        )
                self.assertEqual(scoring_fingerprint_calls, [False, True])
                player["sources"] = ["malody"]

                scan["module_config"]["modules"] = {
                    "replay_parser": {"fingerprint": "stale-parser-source"},
                }
                with patch.object(
                    pipeline_module,
                    "resolve_stage_module",
                    wraps=pipeline_module.resolve_stage_module,
                ) as resolve_parser, patch.object(
                    pipeline_module,
                    "_selected_player_items",
                    return_value=stop_after_initialization(),
                ), patch.object(
                    pipeline_module,
                    "_DiskBackedSequence",
                    return_value=[],
                ), patch.object(
                    pipeline_module,
                    "_node_source_fingerprint",
                    return_value="node",
                ), patch.object(
                    pipeline_module,
                    "BakaToolkit",
                    return_value=fake_toolkit,
                ):
                    with self.assertRaises(InitializationReached):
                        run_player_analysis(
                            store=store,
                            node_worker=None,
                            module_registry=registry,
                            trusted_modules={},
                            scan=scan,
                            player=player,
                            configuration={},
                        )
                    self.assertEqual(resolve_parser.call_count, 2)
            finally:
                store.close()

    def test_selection_checkpoint_reuses_scored_trace_without_rebuilding_layout(self) -> None:
        import backend.app.pipeline as pipeline_module

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "metrics.sqlite3")
            job_id = "selection-resume-job"
            replay_path = str((root / "replay.mrv").resolve())
            chart_path = str((root / "chart.mc").resolve())
            replay_hash = "a" * 64
            chart_ref = "chart-reference"
            replay_key = f"00000000:{_digest([replay_path.casefold(), replay_hash])[:16]}"
            alignment_module = {"id": "replay-alignment", "version": "2.3.0", "source_sha256": "alignment"}
            store.put_analysis_trace_record(job_id, "chart", chart_ref, {
                "chart_ref": chart_ref,
                "stages": {"labels": {"dimensions": [{
                    "dimension_id": "rc-total",
                    "label": "RC 总值",
                    "level": "total",
                    "scope": "RC",
                }] }},
            })
            store.put_analysis_trace_record(job_id, "replay", replay_key, {
                "trace_key": replay_key,
                "replay_sha256": replay_hash,
                "file_name": Path(replay_path).name,
                "replay_path": replay_path,
                "chart_path": chart_path,
                "source": "malody",
                "format": "mrv",
                "chart_hash": "chart-md5",
                "chart_ref": chart_ref,
                "status": "completed",
                "fragment_refs": ["saved-fragment"],
                "stages": {
                    "chart_parse": {"available": True, "cache_key": "chart-parse-key"},
                    "replay_parse": {
                        "available": True,
                        "cache_key": "replay-parse-key",
                        "source": "malody",
                        "format": "mrv",
                        "mods": [],
                    },
                    "alignment": {
                        "available": True,
                        "cache_key": "alignment-key",
                        "module": alignment_module,
                        "playback_rate": 1.0,
                    },
                },
            })
            scan = {
                "scan_id": "scan-id",
                "items": [{
                    "replay_path": replay_path,
                    "replay_hash": replay_hash,
                    "chart_path": chart_path,
                    "chart_hash": "chart-md5",
                    "player_key": "player-key",
                    "player_name": "Player",
                    "source": "malody",
                    "format": "mrv",
                    "eligible": True,
                }],
                "exclusions": {},
                "exclusion_units": {},
            }
            player = {
                "key": "player-key",
                "name": "Player",
                "source": "malody",
                "sources": ["malody"],
                "replay_count": 1,
                "chart_count": 1,
            }
            resume_workflow = {
                "schema_version": 1,
                "status": "running",
                "resume_checkpoint_stage": "selection",
                "resume_progress": 78.0,
                "stages": [{
                    "stage": stage,
                    "status": "completed" if stage in {"input_filter", "chart_parse", "replay_parse", "alignment", "classification", "labels", "segmentation", "accuracy", "difficulty"} else "pending",
                    "processed": 1 if stage in {"input_filter", "chart_parse", "replay_parse", "alignment", "classification", "labels", "segmentation"} else 0,
                    "total": 1 if stage in {"input_filter", "chart_parse", "replay_parse", "alignment", "classification", "labels", "segmentation"} else None,
                    "rejected": 0,
                    "rejection_reasons": {},
                } for stage in (
                    "input_filter", "chart_parse", "replay_parse", "alignment", "classification",
                    "labels", "segmentation", "accuracy", "difficulty", "selection", "fusion",
                )],
            }
            node_worker = NodeAlgorithmWorker()
            try:
                with patch.object(
                    pipeline_module,
                    "_load_scoring_layout",
                    side_effect=AssertionError("selection resume must reuse saved dimensions"),
                ):
                    result = run_player_analysis(
                        store=store,
                        node_worker=node_worker,
                        module_registry=ModuleRegistry(root / "modules"),
                        trusted_modules={},
                        scan=scan,
                        player=player,
                        configuration={"scan_id": "scan-id"},
                        resume_workflow=resume_workflow,
                        trace_storage_id=job_id,
                    )
                self.assertEqual(result["workflow"]["current_stage"], "complete")
                self.assertEqual(result["summary"]["aligned_replay_count"], 1)
            finally:
                node_worker.stop()
                store.close()

    def test_pipeline_reuses_expensive_stages_when_fusion_or_accuracy_changes(self) -> None:
        import backend.app.module_runtime as module_runtime
        import backend.app.pipeline as pipeline_module

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "sample.mc"
            replay_path = root / "sample.mrv"
            chart_data = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 150}],
                "note": [
                    {"beat": [index // 2, index % 2, 2], "column": index % 4}
                    for index in range(60)
                ],
            }
            chart_bytes = json.dumps(chart_data, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path.write_bytes(_custom_test_replay(chart_hash, 60))
            replay_hash = hashlib.sha256(replay_path.read_bytes()).hexdigest()
            second_replay_path = root / "sample-second.mrv"
            second_replay_path.write_bytes(_custom_test_replay(chart_hash, 59))
            second_replay_hash = hashlib.sha256(second_replay_path.read_bytes()).hexdigest()
            scan = {
                "module_config": {
                    "module_selection": {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                },
                "items": [
                    {
                        "eligible": True,
                        "source": "malody",
                        "player_key": "malody:id:42:name:pipeline player",
                        "replay_hash": replay_hash if path == replay_path else second_replay_hash,
                        "replay_path": str(path),
                        "chart_path": str(chart_path),
                    }
                    for path in (replay_path, second_replay_path)
                ],
            }
            player = {"key": "malody:id:42:name:pipeline player", "name": "Pipeline Player"}
            runner_calls = {
                "default_accuracy": 0,
                "custom_accuracy": 0,
                "custom_classifier": 0,
                "fusion": 0,
            }

            def custom_classifier(_: dict[str, Any]) -> list[dict[str, Any]]:
                runner_calls["custom_classifier"] += 1
                return [{
                    "family": "Stream",
                    "subtype": "Trill",
                    "start_ms": 0.0,
                    "end_ms": 12000.0,
                }]

            def custom_accuracy(_: dict[str, Any]) -> float:
                runner_calls["custom_accuracy"] += 1
                return 0.96

            def custom_fusion(_: dict[str, Any]) -> float:
                runner_calls["fusion"] += 1
                return 7.5

            class TestRegistry:
                @staticmethod
                def list_modules(trusted: dict[str, Any]) -> list[dict[str, Any]]:
                    return ModuleRegistry().list_modules(trusted) + [
                        {
                            "id": "cache-test-classifier",
                            "stage": "classifier",
                            "language": "Python",
                            "version": "1",
                            "parameters": {},
                        },
                        {
                            "id": "cache-test-fusion",
                            "stage": "fusion",
                            "language": "Python",
                            "version": "1",
                            "parameters": {},
                        },
                        {
                            "id": "cache-test-accuracy",
                            "stage": "rc_accuracy",
                            "language": "Python",
                            "version": "1",
                            "parameters": {},
                        },
                    ]

                @staticmethod
                def load_module(module_id: str, _: dict[str, Any]) -> SimpleNamespace:
                    runners = {
                        "cache-test-classifier": custom_classifier,
                        "cache-test-fusion": custom_fusion,
                        "cache-test-accuracy": custom_accuracy,
                    }
                    return SimpleNamespace(run=runners[module_id])

            trusted_modules = {
                "cache-test-classifier": {
                    "source_sha256": "classifier-source",
                    "manifest_sha256": "classifier-manifest",
                },
                "cache-test-fusion": {
                    "source_sha256": "fusion-source",
                    "manifest_sha256": "fusion-manifest",
                },
                "cache-test-accuracy": {
                    "source_sha256": "accuracy-source",
                    "manifest_sha256": "accuracy-manifest",
                },
            }
            node_worker = NodeAlgorithmWorker()
            store = Store(root / "metrics.sqlite3")
            original_chart_parser = module_runtime.parse_mc_chart
            original_replay_parser = module_runtime.parse_replay_dict
            original_alignment = pipeline_module.align_malody_key_replay
            original_difficulty_contract = pipeline_module._difficulty_cache_contract
            original_score = BakaToolkit.score_observations

            def counted_score(
                toolkit: BakaToolkit,
                observations: list[dict[str, Any]],
                miss_window_ms: float,
                include_ln_tails: bool,
            ) -> dict[str, Any]:
                runner_calls["default_accuracy"] += 1
                return original_score(toolkit, observations, miss_window_ms, include_ln_tails)

            try:
                difficulty_key_counts: list[int] = []

                def record_replay_progress(_: float, message: str) -> None:
                    if message.startswith("计算片段难度与 ACC "):
                        difficulty_key_counts.append(difficulty_contract.call_count)

                with (
                    patch.object(
                        module_runtime,
                        "parse_mc_chart",
                        wraps=original_chart_parser,
                    ) as chart_parser,
                    patch.object(
                        module_runtime,
                        "parse_replay_dict",
                        wraps=original_replay_parser,
                    ) as replay_parser,
                    patch.object(
                        pipeline_module,
                        "align_malody_key_replay",
                        wraps=original_alignment,
                    ) as alignment_runner,
                    patch.object(BakaToolkit, "score_observations", counted_score),
                    patch.object(node_worker, "request", wraps=node_worker.request) as node_requests,
                    patch.object(
                        pipeline_module,
                        "_difficulty_cache_contract",
                        wraps=original_difficulty_contract,
                    ) as difficulty_contract,
                    patch.object(store, "get_cache", wraps=store.get_cache) as cache_reads,
                    patch.object(
                        pipeline_module,
                        "content_fingerprint_with_revision",
                        wraps=pipeline_module.content_fingerprint_with_revision,
                    ) as fingerprint_checks,
                ):
                    run_player_analysis(
                        store=store,
                        node_worker=node_worker,
                        module_registry=TestRegistry(),
                        trusted_modules=trusted_modules,
                        scan=scan,
                        player=player,
                        configuration={
                            "module_selection": {"classifier": "cache-test-classifier"},
                            "parameters": {"miss_windows_ms": [100]},
                        },
                        progress=record_replay_progress,
                    )
                    chart_parse_cache_reads = [
                        call
                        for call in cache_reads.call_args_list
                        if call.args[0] == "chart_parse"
                    ]
                    chart_fingerprint_checks = [
                        call
                        for call in fingerprint_checks.call_args_list
                        if Path(call.args[1]).resolve() == chart_path.resolve()
                    ]
                    self.assertEqual(len(chart_parse_cache_reads), 1)
                    self.assertEqual(len(chart_fingerprint_checks), 2)
                    self.assertEqual(len(difficulty_key_counts), 2)
                    self.assertGreater(difficulty_key_counts[0], 0)
                    self.assertEqual(difficulty_key_counts[1], difficulty_key_counts[0])
                    initial_expensive_calls = {
                        "chart_parse": chart_parser.call_count,
                        "replay_parse": replay_parser.call_count,
                        "alignment": alignment_runner.call_count,
                        "node": [
                            call.args[0]
                            for call in node_requests.call_args_list
                        ],
                        "default_accuracy": runner_calls["default_accuracy"],
                    }

                    run_player_analysis(
                        store=store,
                        node_worker=node_worker,
                        module_registry=TestRegistry(),
                        trusted_modules=trusted_modules,
                        scan=scan,
                        player=player,
                        configuration={
                            "module_selection": {
                                "classifier": "cache-test-classifier",
                                "fusion": "cache-test-fusion",
                            },
                            "parameters": {"miss_windows_ms": [100]},
                        },
                    )
                    self.assertEqual(chart_parser.call_count, initial_expensive_calls["chart_parse"])
                    self.assertEqual(replay_parser.call_count, initial_expensive_calls["replay_parse"])
                    self.assertEqual(alignment_runner.call_count, initial_expensive_calls["alignment"])
                    self.assertEqual(
                        [call.args[0] for call in node_requests.call_args_list],
                        initial_expensive_calls["node"],
                    )
                    self.assertEqual(
                        runner_calls["default_accuracy"],
                        initial_expensive_calls["default_accuracy"],
                    )
                    self.assertGreater(runner_calls["fusion"], 0)

                    cached_node_calls = [
                        call.args[0]
                        for call in node_requests.call_args_list
                    ]
                    cached_chart_parse_calls = chart_parser.call_count
                    cached_replay_parse_calls = replay_parser.call_count
                    cached_alignment_calls = alignment_runner.call_count
                    run_player_analysis(
                        store=store,
                        node_worker=node_worker,
                        module_registry=TestRegistry(),
                        trusted_modules=trusted_modules,
                        scan=scan,
                        player=player,
                        configuration={
                            "module_selection": {
                                "classifier": "cache-test-classifier",
                                "fusion": "cache-test-fusion",
                                "rc_accuracy": "cache-test-accuracy",
                            },
                            "parameters": {"miss_windows_ms": [100]},
                        },
                    )
                    self.assertEqual(chart_parser.call_count, cached_chart_parse_calls)
                    self.assertEqual(replay_parser.call_count, cached_replay_parse_calls)
                    self.assertEqual(alignment_runner.call_count, cached_alignment_calls)
                    self.assertEqual(
                        [call.args[0] for call in node_requests.call_args_list],
                        cached_node_calls,
                    )
                    self.assertEqual(runner_calls["default_accuracy"], initial_expensive_calls["default_accuracy"])
                    self.assertGreater(runner_calls["custom_accuracy"], 0)

                    resume_stages = (
                        "chart_parse", "replay_parse", "alignment",
                        "classification", "labels", "segmentation", "accuracy", "difficulty",
                    )
                    resumed_scan = {**scan, "items": scan["items"] * 3}
                    resumed_progress: list[tuple[int, str]] = []
                    replay_count_before_resume = {
                        "chart_parse": chart_parser.call_count,
                        "replay_parse": replay_parser.call_count,
                        "alignment": alignment_runner.call_count,
                        "node": [call.args[0] for call in node_requests.call_args_list],
                        "default_accuracy": runner_calls["default_accuracy"],
                        "custom_accuracy": runner_calls["custom_accuracy"],
                        "custom_classifier": runner_calls["custom_classifier"],
                    }
                    resumed_result = run_player_analysis(
                        store=store,
                        node_worker=node_worker,
                        module_registry=TestRegistry(),
                        trusted_modules=trusted_modules,
                        scan=resumed_scan,
                        player=player,
                        configuration={
                            "module_selection": {
                                "classifier": "cache-test-classifier",
                                "rc_accuracy": "cache-test-accuracy",
                            },
                            "parameters": {"miss_windows_ms": [100]},
                        },
                        progress=lambda value, message: resumed_progress.append((value, message)),
                        resume_workflow={
                            "status": "failed",
                            "stages": [
                                {"stage": stage, "status": "completed"}
                                for stage in resume_stages
                            ],
                        },
                    )
                    self.assertEqual(chart_parser.call_count, replay_count_before_resume["chart_parse"])
                    self.assertEqual(replay_parser.call_count, replay_count_before_resume["replay_parse"])
                    self.assertEqual(alignment_runner.call_count, replay_count_before_resume["alignment"])
                    self.assertEqual(
                        [call.args[0] for call in node_requests.call_args_list],
                        replay_count_before_resume["node"],
                    )
                    self.assertEqual(
                        runner_calls["default_accuracy"],
                        replay_count_before_resume["default_accuracy"],
                    )
                    self.assertEqual(
                        runner_calls["custom_accuracy"],
                        replay_count_before_resume["custom_accuracy"],
                    )
                    self.assertEqual(
                        runner_calls["custom_classifier"],
                        replay_count_before_resume["custom_classifier"],
                    )
                    resumed_percentages = [value for value, _ in resumed_progress]
                    self.assertGreater(len(resumed_progress), 1)
                    self.assertEqual(resumed_percentages, sorted(resumed_percentages))
                    self.assertTrue(all(78 <= value <= 99 for value in resumed_percentages))
                    self.assertTrue(any(
                        message.startswith("计算片段难度与 ACC")
                        for _, message in resumed_progress
                    ))
                    self.assertTrue(any(
                        message.startswith(("排序截断", "分值融合"))
                        for _, message in resumed_progress
                    ))
                    resumed_statuses = {
                        stage["stage"]: stage["status"]
                        for stage in resumed_result["workflow"]["stages"]
                    }
                    self.assertTrue(all(
                        resumed_statuses[stage] == "reused"
                        for stage in resume_stages
                    ))
                    self.assertEqual(resumed_statuses["input_filter"], "completed")
                    self.assertEqual(resumed_statuses["selection"], "completed")
                    self.assertEqual(resumed_statuses["fusion"], "completed")

                    with store._connection:
                        store._connection.execute(
                            "DELETE FROM stage_cache WHERE stage = 'classifier'"
                        )
                    cache_miss_result = run_player_analysis(
                        store=store,
                        node_worker=node_worker,
                        module_registry=TestRegistry(),
                        trusted_modules=trusted_modules,
                        scan=scan,
                        player=player,
                        configuration={
                            "module_selection": {
                                "classifier": "cache-test-classifier",
                                "rc_accuracy": "cache-test-accuracy",
                            },
                            "parameters": {"miss_windows_ms": [100]},
                        },
                        resume_workflow={
                            "status": "failed",
                            "stages": [
                                {"stage": stage, "status": "completed"}
                                for stage in resume_stages
                            ],
                        },
                    )
                    cache_miss_statuses = {
                        stage["stage"]: stage["status"]
                        for stage in cache_miss_result["workflow"]["stages"]
                    }
                    self.assertEqual(runner_calls["custom_classifier"], 2)
                    self.assertEqual(cache_miss_statuses["classification"], "completed")
            finally:
                node_worker.stop()
                store.close()


class BakaScoringFingerprintTests(unittest.TestCase):
    def test_mrv_taps_holds_suppress_custom_alignment_ln_tails_but_keep_rc_heads(self) -> None:
        hold_note = {
            "id": "hold-1",
            "lane": 0,
            "start_ms": 100.0,
            "end_ms": 500.0,
            "kind": "hold",
        }
        custom_alignment = {
            "observations": [{
                "note_id": "hold-1",
                "kind": "hold_head",
                "time_ms": 100.0,
                "delta_ms": 0.0,
                "matched": True,
            }],
            "hold_tails": [{
                "note_id": "hold-1",
                "kind": "hold_tail",
                "time_ms": 500.0,
                "delta_ms": 0.0,
                "matched": True,
                "scorable": True,
            }],
        }

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            try:
                for mod in ("Taps", "Holds"):
                    with self.subTest(mod=mod):
                        alignment, applied = _apply_malody_transformed_hold_tail_rule(
                            custom_alignment,
                            {"source": "malody", "format": "mrv", "mods": [mod]},
                        )
                        self.assertTrue(applied)
                        self.assertFalse(alignment["hold_tails"][0]["scorable"])

                        rc_observations = _fragment_observations([hold_note], alignment, "RC")
                        rc_score = _accuracy_for_fragment(
                            store,
                            rc_observations,
                            f"alignment-{mod}",
                            ["hold-1"],
                            "RC",
                            100,
                            "test-accuracy",
                            scorer=lambda payload: 0.97 if len(payload["observations"]) == 1 else 0.0,
                            module_identity={"id": "custom-baka", "version": "1"},
                        )
                        self.assertEqual(rc_score, 0.97)
                        self.assertEqual([item["kind"] for item in rc_observations], ["hold_head"])

                        ln_score = _accuracy_for_fragment(
                            store,
                            _fragment_observations([hold_note], alignment, "LN"),
                            f"alignment-{mod}",
                            ["hold-1"],
                            "LN",
                            100,
                            "test-accuracy",
                            scorer=lambda _: self.fail("unreliable LN tails must not be scored"),
                            module_identity={"id": "custom-baka-e", "version": "1"},
                        )
                        self.assertIsNone(ln_score)

            finally:
                store.close()

        for replay in (
            {"source": "malody", "format": "mrv", "mods": ["Flip"]},
            {"source": "malody", "format": "mr", "mods": ["Taps"]},
        ):
            unchanged, applied = _apply_malody_transformed_hold_tail_rule(custom_alignment, replay)
            self.assertFalse(applied)
            self.assertEqual(unchanged, custom_alignment)

    def test_ln_accuracy_is_unavailable_when_a_hold_tail_cannot_be_reconstructed(self) -> None:
        observations = [
            {
                "note_id": "hold",
                "kind": "hold_head",
                "time_ms": 100.0,
                "delta_ms": 0.0,
                "matched": True,
            },
            {
                "note_id": "hold",
                "kind": "hold_tail",
                "time_ms": 500.0,
                "delta_ms": None,
                "matched": False,
                "scorable": False,
                "missing_reason": "no_unique_indexed_up",
            },
        ]
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            scorer_calls = 0

            def scorer(_: dict[str, Any]) -> float:
                nonlocal scorer_calls
                scorer_calls += 1
                return 0.99

            unavailable = _accuracy_for_fragment(
                store,
                observations,
                "alignment",
                ["hold"],
                "LN",
                100,
                "authorized-baka",
                scorer=scorer,
                module_identity={"id": "test-baka-e", "version": "1"},
            )
            self.assertIsNone(unavailable)
            self.assertEqual(scorer_calls, 0)
            store.close()

    def test_missed_hold_head_scores_its_known_missed_tail(self) -> None:
        from backend.app.pipeline import _prepare_accuracy_observations

        observations = [
            {
                "note_id": "hold",
                "kind": "hold_head",
                "time_ms": 100.0,
                "event_time_ms": None,
                "delta_ms": None,
                "matched": False,
            },
            {
                "note_id": "hold",
                "kind": "hold_tail",
                "time_ms": 500.0,
                "event_time_ms": None,
                "delta_ms": None,
                "matched": False,
                "scorable": False,
                "missing_reason": "hold_head_missed",
            },
        ]

        prepared, cache_key = _prepare_accuracy_observations(
            observations,
            "alignment",
            "LN",
        )

        self.assertTrue(prepared[1]["scorable"])
        self.assertFalse(prepared[1]["matched"])
        self.assertIsNone(prepared[1]["delta_ms"])
        self.assertNotEqual(cache_key, "alignment")

    def test_accuracy_cache_rekeys_when_local_scoring_adapter_changes(self) -> None:
        from backend.app import pipeline

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "metrics.sqlite3")
            calls = 0

            def scorer(_: dict[str, Any]) -> float:
                nonlocal calls
                calls += 1
                return 0.96

            arguments = {
                "store": store,
                "observations": [{
                    "note_id": "tap",
                    "kind": "tap",
                    "time_ms": 100.0,
                    "delta_ms": 0.0,
                    "matched": True,
                }],
                "alignment_key": "alignment",
                "note_ids": ["tap"],
                "scope": "RC",
                "miss_window_ms": 100,
                "accuracy_module_fingerprint": "plugin-source",
                "scorer": scorer,
                "module_identity": {
                    "id": "custom-accuracy",
                    "version": "1.0.0",
                    "source_sha256": "plugin-source",
                },
            }
            with patch.object(pipeline, "_accuracy_adapter_fingerprint", return_value="adapter-v1"):
                self.assertEqual(_accuracy_for_fragment(**arguments), 0.96)
                self.assertEqual(_accuracy_for_fragment(**arguments), 0.96)
            self.assertEqual(calls, 1)

            with patch.object(pipeline, "_accuracy_adapter_fingerprint", return_value="adapter-v2"):
                self.assertEqual(_accuracy_for_fragment(**arguments), 0.96)
            self.assertEqual(calls, 2)
            store.close()

    def test_accuracy_uses_prefetched_cache_without_single_key_read(self) -> None:
        class NoReadStore:
            def get_cache(self, stage: str, cache_key: str) -> Any:
                raise AssertionError("prefetched ACC cache should avoid individual reads")

        observations = [{
            "note_id": "tap",
            "kind": "tap",
            "time_ms": 100.0,
            "delta_ms": 0.0,
            "matched": True,
        }]
        module_identity = {
            "id": "test-accuracy",
            "version": "1.0.0",
            "source_sha256": "test-source",
        }
        with patch("backend.app.pipeline._accuracy_adapter_fingerprint", return_value="adapter"):
            cache_key = _accuracy_cache_key(
                "alignment",
                ["tap"],
                "RC",
                100,
                "test-source",
                module_identity,
            )
            value = _accuracy_for_fragment(
                NoReadStore(),
                observations,
                "alignment",
                ["tap"],
                "RC",
                100,
                "test-source",
                module_identity=module_identity,
                prefetched_cache={cache_key: 0.975},
            )
        self.assertEqual(value, 0.975)

    def test_accuracy_prefetched_miss_scores_and_writes_cache(self) -> None:
        class PrefetchedMissStore:
            def __init__(self) -> None:
                self.writes: list[tuple[str, str, Any]] = []

            def get_cache(self, stage: str, cache_key: str) -> Any:
                raise AssertionError("prefetched ACC cache should avoid individual reads")

            def put_cache(self, stage: str, cache_key: str, value: Any) -> None:
                self.writes.append((stage, cache_key, value))

        store = PrefetchedMissStore()
        scorer_calls = 0

        def scorer(_: dict[str, Any]) -> float:
            nonlocal scorer_calls
            scorer_calls += 1
            return 0.94

        observations = [{
            "note_id": "tap",
            "kind": "tap",
            "time_ms": 100.0,
            "delta_ms": 6.0,
            "matched": True,
        }]
        module_identity = {"id": "test-accuracy", "version": "1.0.0"}
        with patch("backend.app.pipeline._accuracy_adapter_fingerprint", return_value="adapter"):
            cache_key = _accuracy_cache_key(
                "alignment", ["tap"], "RC", 100, "test-source", module_identity,
            )
            value = _accuracy_for_fragment(
                store, observations, "alignment", ["tap"], "RC", 100,
                "test-source", scorer=scorer, module_identity=module_identity,
                prefetched_cache={cache_key: CACHE_MISS},
            )

        self.assertEqual(value, 0.94)
        self.assertEqual(scorer_calls, 1)
        self.assertEqual(store.writes, [("accuracy", cache_key, 0.94)])

    def test_precomputed_accuracy_cache_miss_persists_value_and_unavailable_result(self) -> None:
        class PrefetchedMissStore:
            def __init__(self) -> None:
                self.writes: list[tuple[str, str, Any]] = []

            def put_cache(self, stage: str, cache_key: str, value: Any) -> None:
                self.writes.append((stage, cache_key, value))

        observations = [{
            "note_id": "hold",
            "kind": "hold_head",
            "time_ms": 100.0,
            "delta_ms": 5.0,
            "matched": True,
        }]
        module_identity = {"id": "test-accuracy", "version": "1.0.0"}
        for value in (0.94, None):
            with self.subTest(value=value):
                store = PrefetchedMissStore()
                prefetched = {"accuracy-key": CACHE_MISS}
                result = _accuracy_for_fragment(
                    store,
                    observations,
                    "alignment",
                    ["hold"],
                    "LN",
                    100,
                    "test-source",
                    module_identity=module_identity,
                    prefetched_cache=prefetched,
                    cache_key_override="accuracy-key",
                    precomputed_value=value,
                    precomputed_cache_miss=True,
                )

                self.assertEqual(result, value)
                self.assertEqual(store.writes, [("accuracy", "accuracy-key", value)])
                self.assertEqual(prefetched["accuracy-key"], value)

    def test_scoring_fingerprint_tracks_scoring_adapter_dependencies_only(self) -> None:
        scoring_files = (
            "algorithm/scoring/convert.py",
            "algorithm/scoring/ruleset.py",
            "algorithm/scoring/score.py",
            "parser/osu_file_parser.py",
            "rulesets/templates/osu.ruleset",
        )
        alignment_only_files = (
            "algorithm/matching/matching.py",
            "algorithm/matching/helpers.py",
            "parser/osr_file_parser.py",
            "parser/ruleset_file_parser.py",
        )

        with tempfile.TemporaryDirectory() as temporary:
            source_root = Path(temporary)
            for relative_path in scoring_files + alignment_only_files:
                path = source_root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"initial:{relative_path}", encoding="utf-8")

            toolkit = BakaToolkit()
            toolkit.source_root = source_root

            def alignment_fingerprint(
                loader_source: str,
                alignment_source: str,
                md5_source: str,
            ) -> str:
                fresh_toolkit = BakaToolkit()
                fresh_toolkit.source_root = source_root
                with patch(
                    "backend.app.baka_toolkit.inspect.getsource",
                    side_effect=[loader_source, alignment_source, md5_source],
                ):
                    return fresh_toolkit.fingerprint()

            def score_fingerprint(
                loader_source: str,
                scorer_source: str,
                fast_scorer_source: str,
                multi_window_source: str,
                include_osu_parser: bool = True,
            ) -> str:
                with patch(
                    "backend.app.baka_toolkit.inspect.getsource",
                    side_effect=[loader_source, scorer_source, fast_scorer_source, multi_window_source],
                ):
                    return toolkit.scoring_fingerprint(include_osu_parser=include_osu_parser)

            parser_source = source_root / "parser" / "osu_file_parser.py"
            source_reads: list[Path] = []
            original_read_bytes = Path.read_bytes

            def track_source_read(path: Path) -> bytes:
                source_reads.append(path.resolve())
                return original_read_bytes(path)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=track_source_read):
                initial_scoring = score_fingerprint(
                    "loader-v1", "scorer-v1", "fast-v1", "multi-v1",
                    include_osu_parser=False,
                )
            self.assertNotIn(parser_source.resolve(), source_reads)
            initial_osu_scoring = score_fingerprint("loader-v1", "scorer-v1", "fast-v1", "multi-v1")
            initial_alignment = alignment_fingerprint("loader-v1", "align-v1", "md5-v1")
            changed_adapter = score_fingerprint(
                "loader-v2", "scorer-v1", "fast-v1", "multi-v1",
                include_osu_parser=False,
            )
            self.assertNotEqual(initial_scoring, changed_adapter)
            self.assertNotEqual(
                initial_scoring,
                score_fingerprint(
                    "loader-v1", "scorer-v1", "fast-v2", "multi-v1",
                    include_osu_parser=False,
                ),
            )
            self.assertNotEqual(
                initial_scoring,
                score_fingerprint(
                    "loader-v1", "scorer-v1", "fast-v1", "multi-v2",
                    include_osu_parser=False,
                ),
            )
            self.assertEqual(
                alignment_fingerprint("loader-v1", "align-v1", "md5-v1"),
                initial_alignment,
            )
            self.assertNotEqual(
                alignment_fingerprint("loader-v1", "align-v2", "md5-v1"),
                initial_alignment,
            )
            self.assertEqual(
                score_fingerprint(
                    "loader-v1", "scorer-v1", "fast-v1", "multi-v1",
                    include_osu_parser=False,
                ),
                initial_scoring,
            )

            matching_source = source_root / alignment_only_files[0]
            matching_source.write_text("changed alignment-only dependency", encoding="utf-8")
            unchanged_scoring = score_fingerprint(
                "loader-v1", "scorer-v1", "fast-v1", "multi-v1",
                include_osu_parser=False,
            )
            changed_alignment_toolkit = BakaToolkit()
            changed_alignment_toolkit.source_root = source_root
            self.assertEqual(initial_scoring, unchanged_scoring)
            self.assertNotEqual(initial_alignment, changed_alignment_toolkit.fingerprint())

            parser_source.write_text("changed note-kind constants", encoding="utf-8")
            unchanged_malody = score_fingerprint(
                "loader-v1", "scorer-v1", "fast-v1", "multi-v1",
                include_osu_parser=False,
            )
            source_reads.clear()
            with patch.object(Path, "read_bytes", autospec=True, side_effect=track_source_read):
                changed_osu_scoring = score_fingerprint(
                    "loader-v1", "scorer-v1", "fast-v1", "multi-v1",
                )
            self.assertIn(parser_source.resolve(), source_reads)
            self.assertEqual(initial_scoring, unchanged_malody)
            self.assertNotEqual(initial_osu_scoring, changed_osu_scoring)


class AuthorizedBakaSourceTests(unittest.TestCase):
    @unittest.skipUnless(
        _BAKA_SOURCE_ROOT.is_dir(),
        "authorized Baka source checkout is unavailable",
    )
    def test_lowercase_baka_100_and_baka_e_tail_use_authorized_curve(self) -> None:
        toolkit = BakaToolkit()
        head = toolkit.score_observations(
            [{
                "note_id": "tap",
                "kind": "tap",
                "matched": True,
                "delta_ms": 50,
                "time_ms": 100,
            }],
            100,
            include_ln_tails=False,
        )
        ln = toolkit.score_observations(
            [
                {
                    "note_id": "hold",
                    "kind": "hold_head",
                    "matched": True,
                    "delta_ms": 0,
                    "time_ms": 100,
                },
                {
                    "note_id": "hold",
                    "kind": "hold_tail",
                    "matched": True,
                    "delta_ms": 75,
                    "time_ms": 1000,
                },
            ],
            100,
            include_ln_tails=True,
        )
        self.assertAlmostEqual(head["accuracy_fraction"], 0.75)
        self.assertAlmostEqual(ln["accuracy_fraction"], 0.875)
        self.assertEqual(ln["algorithm_version"], "baka_quadratic_v1")

        zero_delta = toolkit.score_observations(
            [{
                "note_id": "tap-zero",
                "kind": "tap",
                "matched": True,
                "delta_ms": 0,
                "time_ms": 100,
            }],
            100,
            include_ln_tails=False,
        )
        head_miss_boundary = toolkit.score_observations(
            [{
                "note_id": "tap-boundary",
                "kind": "tap",
                "matched": True,
                "delta_ms": 100,
                "time_ms": 100,
            }],
            100,
            include_ln_tails=False,
        )
        tail_miss_boundary = toolkit.score_observations(
            [
                {
                    "note_id": "hold",
                    "kind": "hold_head",
                    "matched": True,
                    "delta_ms": 0,
                    "time_ms": 100,
                },
                {
                    "note_id": "hold",
                    "kind": "hold_tail",
                    "matched": True,
                    "delta_ms": 150,
                    "time_ms": 1000,
                },
            ],
            100,
            include_ln_tails=True,
        )
        self.assertEqual(zero_delta["accuracy_fraction"], 1.0)
        self.assertEqual(head_miss_boundary["accuracy_fraction"], 0.0)
        self.assertEqual(tail_miss_boundary["scorable_notes"], 2)
        self.assertEqual(tail_miss_boundary["accuracy_fraction"], 0.5)
        self.assertEqual(tail_miss_boundary["algorithm_version"], "baka_quadratic_v1")

@unittest.skipUnless(
    shutil.which("node")
    and _REWORK_SOURCE_ROOT.is_dir()
    and _BAKA_SOURCE_ROOT.is_dir(),
    "authorized algorithm sources or Node.js are unavailable",
)
class AuthorizedPipelineIntegrationTests(unittest.TestCase):
    def test_authorized_classifier_and_fixed_density_match_golden_chart(self) -> None:
        origin_ms = 5000.0
        notes = [
            {
                "id": f"golden-stream-{index}",
                "lane": lane,
                "start_ms": origin_ms + index * 150,
                "end_ms": origin_ms + index * 150,
                "kind": "tap",
            }
            for index, lane in enumerate([0, 1, 0, 1, 0, 2])
        ]
        notes.extend([
            {
                "id": "golden-hold-1",
                "lane": 1,
                "start_ms": origin_ms + 3000,
                "end_ms": origin_ms + 4500,
                "kind": "hold",
            },
            {
                "id": "golden-hold-2",
                "lane": 2,
                "start_ms": origin_ms + 3600,
                "end_ms": origin_ms + 5100,
                "kind": "hold",
            },
        ])
        osu_text = _render_notes_at_origin(notes, origin_ms, 8.0)
        node_worker = NodeAlgorithmWorker()
        try:
            patterns = node_worker.request("classify", osu_text)
            difficulty = node_worker.request("difficulty", osu_text, {"rate": 1.0})
        finally:
            node_worker.stop()

        self.assertEqual(patterns, [
            {"family": "Stream", "subtype": "Trills", "start_ms": 150, "end_ms": 3000},
            {"family": "Stream", "subtype": "Minitrills", "start_ms": 300, "end_ms": 3600},
            {"family": "Stream", "subtype": None, "start_ms": 450, "end_ms": 4500},
            {"family": "Coordination", "subtype": None, "start_ms": 3000, "end_ms": 3600},
            {"family": "Density", "subtype": None, "start_ms": 3000, "end_ms": 3600},
            {"family": "Wildcard", "subtype": None, "start_ms": 3000, "end_ms": 3600},
            {"family": "Coordination", "subtype": None, "start_ms": 3600, "end_ms": 4500},
            {"family": "Density", "subtype": None, "start_ms": 3600, "end_ms": 4500},
            {"family": "Wildcard", "subtype": None, "start_ms": 3600, "end_ms": 4500},
            {"family": "Coordination", "subtype": None, "start_ms": 4500, "end_ms": 5100},
            {"family": "Coordination", "subtype": None, "start_ms": 5100, "end_ms": 5100},
        ])
        self.assertAlmostEqual(difficulty["rcValue"], -2.2970775507252146, places=9)
        self.assertAlmostEqual(difficulty["lnValue"], 1.2025586758772195, places=9)

        absolute_patterns = [
            {
                **pattern,
                "start_ms": origin_ms + pattern["start_ms"],
                "end_ms": origin_ms + pattern["end_ms"],
            }
            for pattern in patterns
        ]
        dimensions = _build_dimension_layout(absolute_patterns)
        self.assertEqual(
            dimensions["rc-stream"]["intervals"],
            [TimeInterval(origin_ms + 150, origin_ms + 4500)],
        )
        self.assertEqual(
            dimensions["ln-coordination"]["intervals"],
            [TimeInterval(origin_ms + 3000, origin_ms + 5100)],
        )
        trill_dimension = next(
            dimension
            for dimension in dimensions.values()
            if dimension.get("subtype") == "Trills"
        )
        self.assertEqual(
            trill_dimension["intervals"],
            [TimeInterval(origin_ms + 150, origin_ms + 3000)],
        )

    def test_scanned_malody_replay_runs_through_real_difficulty_and_baka(self) -> None:
        class TestRegistry:
            @staticmethod
            def list_modules(_: dict[str, object]) -> list[dict[str, object]]:
                return ModuleRegistry().list_modules() + [{
                    "id": "integration-classifier",
                    "stage": "classifier",
                    "language": "Python",
                    "version": "test-1",
                    "parameters": {},
                }, {
                    "id": "integration-alignment",
                    "stage": "alignment",
                    "language": "Python",
                    "version": "test-1",
                    "parameters": {},
                }]

            @staticmethod
            def load_module(module_id: str, _: dict[str, object]) -> SimpleNamespace:
                if module_id != "integration-classifier":
                    if module_id == "integration-alignment":
                        def align(payload: dict[str, Any]) -> dict[str, Any]:
                            chart = payload["chart"]
                            return {
                                "source": payload["source"],
                                "observations": [{
                                    "note_id": note["id"],
                                    "lane": note["lane"],
                                    "time_ms": note["start_ms"],
                                    "event_time_ms": note["start_ms"],
                                    "delta_ms": 0,
                                    "kind": "tap",
                                    "matched": True,
                                    "category": "best",
                                } for note in chart["notes"]],
                                "hold_tails": [],
                            }
                        return SimpleNamespace(run=align)
                    raise KeyError(module_id)
                return SimpleNamespace(run=lambda _: [{
                    "family": "Stream",
                    "subtype": "Trill",
                    "start_ms": 0.0,
                    "end_ms": 12000.0,
                }])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "sample.mc"
            replay_path = root / "sample.mrv"
            chart_data = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 150}],
                "note": [
                    {
                        "beat": [index // 2, index % 2, 2],
                        "column": index % 4,
                    }
                    for index in range(60)
                ],
            }
            chart_bytes = json.dumps(chart_data, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path.write_bytes(_custom_test_replay(chart_hash, 60))
            replay_hash = hashlib.sha256(replay_path.read_bytes()).hexdigest()
            sample_scan = {
                "exclusions": {"其他玩家的扫描拒绝": 3},
                "module_config": {
                    "module_selection": {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                },
                "items": [{
                    "eligible": True,
                    "source": "malody",
                    "player_key": "malody:id:42:name:pipeline player",
                    "replay_hash": replay_hash,
                    "replay_path": str(replay_path),
                    "chart_path": str(chart_path),
                }],
            }
            store = Store(root / "metrics.sqlite3")
            node_worker = NodeAlgorithmWorker()
            try:
                result = run_player_analysis(
                    store=store,
                    node_worker=node_worker,
                    module_registry=TestRegistry(),
                    trusted_modules={
                        "integration-classifier": {
                            "source_sha256": "classifier-source",
                            "manifest_sha256": "classifier-manifest",
                        },
                        "integration-alignment": {
                            "source_sha256": "alignment-source",
                            "manifest_sha256": "alignment-manifest",
                        },
                    },
                    scan=sample_scan,
                    player={"key": "malody:id:42:name:pipeline player", "name": "Pipeline Player"},
                    configuration={
                        "module_selection": {"classifier": "integration-classifier"},
                        "parameters": {
                            "miss_windows_ms": [50, 100, 200],
                            "joined_od_weight_by": "duration",
                        },
                    },
                )
                custom_alignment_result = run_player_analysis(
                    store=store,
                    node_worker=node_worker,
                    module_registry=TestRegistry(),
                    trusted_modules={
                        "integration-classifier": {
                            "source_sha256": "classifier-source",
                            "manifest_sha256": "classifier-manifest",
                        },
                        "integration-alignment": {
                            "source_sha256": "alignment-source",
                            "manifest_sha256": "alignment-manifest",
                        },
                    },
                    scan=sample_scan,
                    player={"key": "malody:id:42:name:pipeline player", "name": "Pipeline Player"},
                    configuration={
                        "module_selection": {
                            "classifier": "integration-classifier",
                            "alignment": "integration-alignment",
                        },
                        "parameters": {"miss_windows_ms": [100]},
                    },
                )
                accuracy_cache_count = store._connection.execute(
                    "SELECT COUNT(*) FROM stage_cache WHERE stage='accuracy'"
                ).fetchone()[0]
            finally:
                node_worker.stop()
                store.close()

        self.assertEqual(result["alignment"]["validated_replays"], 1)
        self.assertEqual(custom_alignment_result["alignment"]["validated_replays"], 1)
        self.assertEqual(
            custom_alignment_result["configuration_snapshot"]["modules"]["alignment"]["id"],
            "integration-alignment",
        )
        self.assertEqual(
            custom_alignment_result["configuration_snapshot"]["source_rules"]["malody"]["timing_delta_rule"],
            "custom:integration-alignment@test-1",
        )
        self.assertIn("malody", result["configuration_snapshot"]["source_types"])
        self.assertEqual(result["scan_exclusions"], {"其他玩家的扫描拒绝": 3})
        self.assertNotIn("其他玩家的扫描拒绝", result["exclusions"])
        self.assertEqual(
            result["configuration_snapshot"]["source_rules"]["malody"]["timing_delta_rule"],
            "malody-input-events-baka-200ms-v8-mod-transforms",
        )
        self.assertEqual(
            result["configuration_snapshot"]["parameters"]["joined_od_weight_by"],
            "duration",
        )
        self.assertEqual(result["configuration_snapshot"]["selected_fusion"], "weighted-mean")
        self.assertGreater(accuracy_cache_count, 0)
        cached_windows = {
            window
            for dimension in result["dimensions"]
            for duration_values in dimension.get("values", {}).values()
            if isinstance(duration_values, dict)
            for window in duration_values
            if window in {"50", "100", "200"}
        }
        self.assertEqual(cached_windows, {"50", "100", "200"})
        self.assertEqual(
            result["configuration_snapshot"]["module_selection"]["segmenter"],
            "note-gap-segmenter",
        )
        self.assertEqual(
            result["configuration_snapshot"]["module_selection"]["selector"],
            "difficulty-rank-truncate",
        )
        self.assertTrue(any(
            dimension["id"].startswith("rc-stream-sub-")
            for dimension in result["dimensions"]
        ))
        self.assertTrue(any(
            dimension["values"].get("regular", {}).get("100", {}).get("weighted") is not None
            for dimension in result["dimensions"]
            if dimension["scope"] == "RC"
        ))
        self.assertEqual(
            {segment["window_ms"] for segment in result["segments"]},
            {50, 100, 200},
        )

    def test_manual_alignment_uses_scaled_chart_and_unscaled_aligned_delta(self) -> None:
        class TestRegistry:
            @staticmethod
            def list_modules(_: dict[str, object]) -> list[dict[str, object]]:
                return ModuleRegistry().list_modules() + [{
                    "id": "speed-integration-classifier",
                    "stage": "classifier",
                    "language": "Python",
                    "version": "test-1",
                    "parameters": {},
                }, {
                    "id": "speed-integration-alignment",
                    "stage": "alignment",
                    "language": "Python",
                    "version": "test-1",
                    "parameters": {},
                }]

            @staticmethod
            def load_module(module_id: str, _: dict[str, object]) -> SimpleNamespace:
                if module_id == "speed-integration-classifier":
                    return SimpleNamespace(run=lambda _: [{
                        "family": "Stream",
                        "subtype": "Trill",
                        "start_ms": 0.0,
                        "end_ms": 6000.0,
                    }])
                if module_id == "speed-integration-alignment":
                    def align(payload: dict[str, Any]) -> dict[str, Any]:
                        chart = payload["chart"]
                        note = chart["notes"][0]
                        strike_time = int(round(note["start_ms"])) - 30
                        return {
                            "source": payload["source"],
                            "observations": [{
                                "note_id": note["id"],
                                "lane": note["lane"],
                                "time_ms": float(round(note["start_ms"])),
                                "event_time_ms": strike_time,
                                "delta_ms": 30.0,
                                "kind": "tap",
                                "matched": True,
                                "category": "hit",
                            }],
                            "hold_tails": [],
                        }
                    return SimpleNamespace(run=align)
                raise KeyError(module_id)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart_path = root / "speed.mc"
            replay_path = root / "speed.mrv"
            chart_data = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [2, 0, 1], "column": 0}],
            }
            chart_bytes = json.dumps(chart_data, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path.write_bytes(_custom_test_replay(chart_hash, 1))
            replay_hash = hashlib.sha256(replay_path.read_bytes()).hexdigest()
            sample_scan = {
                "module_config": {
                    "module_selection": {
                        "replay_parser": "auto-replay-parser",
                        "chart_parser": "auto-chart-parser",
                    },
                },
                "items": [{
                    "eligible": True,
                    "source": "malody",
                    "player_key": "malody:id:42:name:pipeline player",
                    "replay_hash": replay_hash,
                    "replay_path": str(replay_path),
                    "chart_path": str(chart_path),
                }],
            }
            store = Store(root / "metrics.sqlite3")
            node_worker = NodeAlgorithmWorker()
            try:
                result = run_player_analysis(
                    store=store,
                    node_worker=node_worker,
                    module_registry=TestRegistry(),
                    trusted_modules={
                        "speed-integration-classifier": {
                            "source_sha256": "speed-classifier-source",
                            "manifest_sha256": "speed-classifier-manifest",
                        },
                        "speed-integration-alignment": {
                            "source_sha256": "speed-alignment-source",
                            "manifest_sha256": "speed-alignment-manifest",
                        },
                    },
                    scan=sample_scan,
                    player={"key": "malody:id:42:name:pipeline player", "name": "Pipeline Player"},
                    configuration={
                        "module_selection": {
                            "classifier": "speed-integration-classifier",
                            "alignment": "speed-integration-alignment",
                        },
                        "parameters": {"miss_windows_ms": [100]},
                    },
                )
            finally:
                node_worker.stop()
                store.close()

        self.assertEqual(result["alignment"]["validated_replays"], 1)
        self.assertEqual(result["configuration_snapshot"]["modules"]["alignment"]["id"], "speed-integration-alignment")

    def test_manually_confirmed_tap_only_legacy_mr_can_be_analyzed(self) -> None:
        from backend.app.scanner import scan_directories

        class TestRegistry:
            @staticmethod
            def list_modules(_: dict[str, object]) -> list[dict[str, object]]:
                return ModuleRegistry().list_modules() + [{
                    "id": "legacy-integration-classifier",
                    "name": "Legacy integration classifier",
                    "stage": "classifier",
                    "language": "Python",
                    "version": "test-1",
                    "parameters": {},
                }]

            @staticmethod
            def load_module(module_id: str, _: dict[str, object]) -> SimpleNamespace:
                if module_id != "legacy-integration-classifier":
                    raise KeyError(module_id)
                return SimpleNamespace(run=lambda _: [{
                    "family": "Stream",
                    "subtype": "Trill",
                    "start_ms": 0.0,
                    "end_ms": 30000.0,
                }])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_dir = root / "replays"
            chart_dir = root / "charts"
            replay_dir.mkdir()
            chart_dir.mkdir()
            chart_path = chart_dir / "tap-only.mc"
            chart_data = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [
                    {"beat": [index, 0, 1], "column": index % 4}
                    for index in range(61)
                ],
            }
            chart_bytes = json.dumps(chart_data, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path = replay_dir / "legacy.mr"
            replay_path.write_bytes(
                _legacy_test_replay(chart_hash, [index % 4 for index in range(61)], [10, 20, 30, 40])
            )
            confirmation = {
                "file_sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest(),
                "player_name": "Manual Legacy Player",
                "user_id": None,
                "identity_confirmed": True,
                "judge_level_c_confirmed": True,
                "pro_judge": False,
                "no_custom_judge_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            store = Store(root / "metrics.sqlite3")
            node_worker = NodeAlgorithmWorker()
            registry = TestRegistry()
            try:
                scan = scan_directories(
                    store,
                    [str(replay_dir)],
                    [str(chart_dir)],
                    module_registry=registry,
                    legacy_confirmations={str(replay_path.resolve()): confirmation},
                )
                self.assertTrue(scan["items"] and scan["items"][0]["eligible"], scan)
                result = run_player_analysis(
                    store=store,
                    node_worker=node_worker,
                    module_registry=registry,
                    trusted_modules={
                        "legacy-integration-classifier": {
                            "source_sha256": "legacy-classifier-source",
                            "manifest_sha256": "legacy-classifier-manifest",
                        },
                    },
                    scan=scan,
                    player=scan["players"][0],
                    configuration={
                        "module_selection": {
                            **scan["module_config"]["module_selection"],
                            "classifier": "legacy-integration-classifier",
                        },
                        "parameters": {"miss_windows_ms": [100]},
                    },
                )
            finally:
                node_worker.stop()
                store.close()

        self.assertEqual(result["alignment"]["validated_replays"], 1)
        self.assertEqual(result["summary"]["manually_attributed_legacy_replay_count"], 1)
        self.assertTrue(any(
            dimension["values"].get("regular", {}).get("100", {}).get("weighted") is not None
            for dimension in result["dimensions"]
            if dimension["scope"] == "RC"
        ))
        self.assertTrue(any(
            segment["identity_source"] == "manual"
            for segment in result["segments"]
        ))

    def test_scanned_legacy_mr_file_change_invalidates_manual_confirmation(self) -> None:
        from backend.app.scanner import scan_directories

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_dir = root / "replays"
            chart_dir = root / "charts"
            replay_dir.mkdir()
            chart_dir.mkdir()
            chart_path = chart_dir / "tap-only.mc"
            chart_data = {
                "meta": {"mode": 0, "mode_ext": {"column": 4}},
                "time": [{"beat": [0, 0, 1], "bpm": 120}],
                "note": [{"beat": [2, 0, 1], "column": 0}],
            }
            chart_bytes = json.dumps(chart_data, separators=(",", ":")).encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            replay_path = replay_dir / "legacy.mr"
            replay_path.write_bytes(_legacy_test_replay(
                hashlib.md5(chart_bytes).hexdigest(),
                [0],
                [10, 20, 30, 40],
            ))
            confirmation = {
                "file_sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest(),
                "player_name": "Manual Legacy Player",
                "user_id": None,
                "identity_confirmed": True,
                "judge_level_c_confirmed": True,
                "pro_judge": False,
                "no_custom_judge_confirmed": True,
                "mods_confirmed": True,
                "key_to_lane": {"10": 0, "20": 1, "30": 2, "40": 3},
            }
            replay_path.write_bytes(_legacy_test_replay(
                hashlib.md5(chart_bytes).hexdigest(),
                [0],
                [11, 20, 30, 40],
            ))
            store = Store(root / "metrics.sqlite3")
            try:
                scan = scan_directories(
                    store,
                    [str(replay_dir)],
                    [str(chart_dir)],
                    legacy_confirmations={str(replay_path.resolve()): confirmation},
                )
            finally:
                store.close()

        self.assertFalse(scan["items"][0]["eligible"])
        self.assertIn("文件内容已变化", scan["items"][0]["exclusion_reason"])
        self.assertEqual(scan["players"], [])

    def test_osu_mania_manual_directories_run_end_to_end(self) -> None:
        from backend.app.scanner import scan_directories

        class TestRegistry:
            @staticmethod
            def list_modules(_: dict[str, object]) -> list[dict[str, object]]:
                return ModuleRegistry().list_modules() + [{
                    "id": "osu-integration-classifier",
                    "name": "osu! integration classifier",
                    "stage": "classifier",
                    "language": "Python",
                    "version": "test-1",
                    "parameters": {},
                }]

            @staticmethod
            def load_module(module_id: str, _: dict[str, object]) -> SimpleNamespace:
                if module_id != "osu-integration-classifier":
                    raise KeyError(module_id)
                return SimpleNamespace(run=lambda _: [{
                    "family": "Stream",
                    "subtype": "Trill",
                    "start_ms": 0.0,
                    "end_ms": 7000.0,
                }])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_dir = root / "replays"
            chart_dir = root / "charts"
            replay_dir.mkdir()
            chart_dir.mkdir()
            chart_path = chart_dir / "test.osu"
            note_count = 14
            chart_text = "\n".join([
                "osu file format v14",
                "[General]",
                "Mode:3",
                "[Difficulty]",
                "CircleSize:4",
                "OverallDifficulty:8",
                "[TimingPoints]",
                "0,500,4,2,0,100,1,0",
                "[HitObjects]",
                *[
                    f"{64 + 128 * (index % 2)},192,{1000 + index * 500},1,0,"
                    for index in range(note_count)
                ],
            ])
            chart_bytes = chart_text.encode("utf-8")
            chart_path.write_bytes(chart_bytes)
            chart_hash = hashlib.md5(chart_bytes).hexdigest()
            replay_path = replay_dir / "test.osr"
            replay_path.write_bytes(_osu_test_replay(chart_hash, note_count))
            store = Store(root / "metrics.sqlite3")
            node_worker = NodeAlgorithmWorker()
            registry = TestRegistry()
            try:
                scan = scan_directories(
                    store,
                    [str(replay_dir)],
                    [str(chart_dir)],
                    module_registry=registry,
                )
                self.assertEqual(scan["matched_count"], 1)
                self.assertEqual(scan["players"][0]["name"], "Pipeline Mania")
                result = run_player_analysis(
                    store=store,
                    node_worker=node_worker,
                    module_registry=registry,
                    trusted_modules={
                        "osu-integration-classifier": {
                            "source_sha256": "osu-classifier-source",
                            "manifest_sha256": "osu-classifier-manifest",
                        },
                    },
                    scan=scan,
                    player=scan["players"][0],
                    configuration={
                        "module_selection": {
                            **scan["module_config"]["module_selection"],
                            "classifier": "osu-integration-classifier",
                        },
                        "parameters": {"miss_windows_ms": [100]},
                    },
                )
            finally:
                node_worker.stop()
                store.close()

        self.assertEqual(result["alignment"]["validated_replays"], 1)
        self.assertIn("osu", result["configuration_snapshot"]["source_types"])
        self.assertEqual(
            result["configuration_snapshot"]["source_rules"]["osu"]["timing_delta_rule"],
            OSU_STABLE_ALIGNMENT_RULE_VERSION,
        )
        self.assertTrue(any(
            dimension["scope"] == "RC"
            and dimension["values"].get("burst", {}).get("100", {}).get("weighted") is not None
            for dimension in result["dimensions"]
        ))


if __name__ == "__main__":
    unittest.main()
