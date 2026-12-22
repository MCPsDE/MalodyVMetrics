from __future__ import annotations

import copy
import unittest

from backend.app.malody_mods import (
    MALODY_MOD_TRANSFORM_ID,
    MALODY_MOD_TRANSFORM_VERSION,
    _DotNetRandom,
    prepare_malody_mod_chart,
)


def _chart(notes: list[dict], *, main_bpm: float = 120.0) -> dict:
    return {
        "source": "malody",
        "format": "mc",
        "key_count": 4,
        "main_bpm": main_bpm,
        "overall_difficulty": 8.0,
        "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
        "classifier_origin_ms": 0.0,
        "notes": notes,
        "osu_text": "original chart text",
    }


def _note(
    note_id: str,
    lane: int,
    start_ms: float,
    end_ms: float | None = None,
    *,
    denominator: int = 1,
) -> dict:
    end = start_ms if end_ms is None else end_ms
    return {
        "id": note_id,
        "lane": lane,
        "start_ms": start_ms,
        "end_ms": end,
        "kind": "hold" if end > start_ms else "tap",
        "beat_denominator": denominator,
        "mod_start_offset_ms": int(round(start_ms)),
        "mod_end_offset_ms": int(round(end)),
    }


class MalodyModTransformTests(unittest.TestCase):
    def test_no_target_mod_returns_original_chart_unchanged(self) -> None:
        chart = _chart([_note("tap", 0, 0)])
        self.assertIs(prepare_malody_mod_chart(chart, {"mods": ["Flip"]}), chart)

    def test_less_uses_exact_denominator_and_bpm_threshold(self) -> None:
        chart = _chart([
            _note("quarter", 0, 0, denominator=4),
            _note("fifth", 1, 100, denominator=5),
            _note("third", 2, 200, denominator=3),
        ])
        transformed = prepare_malody_mod_chart(chart, {"mods": ["Less"]})
        self.assertEqual([note["id"] for note in transformed["notes"]], ["quarter", "third"])
        self.assertEqual(transformed["malody_mod_transform"]["applied_mods"], ["Less"])
        self.assertIn("[HitObjects]", transformed["osu_text"])
        self.assertEqual([note["id"] for note in chart["notes"]], ["quarter", "fifth", "third"])

    def test_less_requires_adapter_denominator_and_main_bpm(self) -> None:
        chart = _chart([{"id": "without-denominator", "lane": 0, "start_ms": 0, "end_ms": 0}])
        with self.assertRaisesRegex(ValueError, "exact reduced beat denominator"):
            prepare_malody_mod_chart(chart, {"mods": ["Less"]})
        valid_note_chart = _chart([_note("tap", 0, 0)])
        del valid_note_chart["main_bpm"]
        with self.assertRaisesRegex(ValueError, "main_bpm"):
            prepare_malody_mod_chart(valid_note_chart, {"mods": ["Less"]})

    def test_thumb_matches_client_random_vector_and_preserves_original_chart(self) -> None:
        random = _DotNetRandom(4)
        self.assertEqual([random.next(4) for _ in range(8)], [3, 3, 2, 1, 0, 0, 2, 1])
        notes = [_note(f"tap-{lane}", lane, 0) for lane in range(4)]
        chart = _chart(notes)
        original = copy.deepcopy(chart)
        transformed = prepare_malody_mod_chart(chart, {"mods": ["Thumb"]})
        self.assertEqual([note["id"] for note in transformed["notes"]], ["tap-0", "tap-1"])
        self.assertEqual(chart, original)

    def test_thumb_releases_holds_ending_at_next_offset_before_counting_line(self) -> None:
        chart = _chart([
            _note("hold-0", 0, 0, 1000),
            _note("hold-1", 1, 0, 1000),
            _note("tap-2", 2, 1000),
            _note("tap-3", 3, 1000),
        ])
        transformed = prepare_malody_mod_chart(chart, {"mods": ["Thumb"]})
        self.assertEqual(
            {note["id"] for note in transformed["notes"]},
            {"hold-0", "hold-1", "tap-2", "tap-3"},
        )

    def test_thumb_groups_by_adapter_mod_offsets_not_float_start_times(self) -> None:
        notes = [
            {**_note("tap-0", 0, 0.49), "mod_start_offset_ms": 0, "mod_end_offset_ms": 0},
            {**_note("tap-1", 1, 0.51), "mod_start_offset_ms": 0, "mod_end_offset_ms": 1},
            {**_note("tap-2", 2, 0.52), "mod_start_offset_ms": 0, "mod_end_offset_ms": 1},
            {**_note("tap-3", 3, 0.53), "mod_start_offset_ms": 0, "mod_end_offset_ms": 1},
        ]
        transformed = prepare_malody_mod_chart(_chart(notes), {"mods": ["Thumb"]})
        self.assertEqual(len(transformed["notes"]), 2)

    def test_thumb_requires_adapter_mod_offsets(self) -> None:
        note = _note("tap", 0, 0)
        del note["mod_start_offset_ms"]
        with self.assertRaisesRegex(ValueError, "Mod integer offsets"):
            prepare_malody_mod_chart(_chart([note]), {"mods": ["Thumb"]})

    def test_luck_matches_client_shuffle(self) -> None:
        chart = _chart([_note(f"lane-{lane}", lane, 100) for lane in range(4)])
        transformed = prepare_malody_mod_chart(
            chart,
            {"mods": ["Luck"], "random_seed": 1},
        )
        lanes = {note["id"]: note["lane"] for note in transformed["notes"]}
        self.assertEqual([lanes[f"lane-{lane}"] for lane in range(4)], [1, 2, 0, 3])
        mapping = transformed["malody_mod_transform"]["lane_mapping"]
        self.assertEqual(mapping["kind"], "luck")
        self.assertFalse(mapping["flip_suppressed_by_luck"])
        self.assertTrue(transformed["malody_mod_transform"]["alignment_skip_replay_flip"])
        self.assertEqual(transformed["malody_mod_transform"]["applied_mods"], ["Luck"])
        self.assertNotIn("mod_transforms", transformed)
        self.assertEqual(transformed["malody_mod_transform"]["id"], MALODY_MOD_TRANSFORM_ID)
        self.assertEqual(transformed["malody_mod_transform"]["version"], MALODY_MOD_TRANSFORM_VERSION)
        self.assertEqual([note["id"] for note in chart["notes"]], [f"lane-{lane}" for lane in range(4)])

    def test_luck_rejects_mutually_exclusive_flip_mod(self) -> None:
        chart = _chart([_note("lane-0", 0, 100)])
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            prepare_malody_mod_chart(
                chart,
                {"mods": ["Luck", "Flip"], "random_seed": 1},
            )

    def test_flip_mapping_is_applied_when_combined_with_note_transform(self) -> None:
        chart = _chart([_note("left", 0, 0, denominator=4)])
        transformed = prepare_malody_mod_chart(chart, {"mods": ["Less", "Flip"]})
        self.assertEqual(transformed["notes"][0]["lane"], 3)
        self.assertEqual(
            transformed["malody_mod_transform"]["lane_mapping"]["source_to_play_lane"],
            [3, 2, 1, 0],
        )


if __name__ == "__main__":
    unittest.main()
