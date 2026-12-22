from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.app.baka_toolkit import BakaToolkit, BakaToolkitError

_BAKA_SOURCE_ROOT = BakaToolkit().source_root


class BakaToolkitOsuAlignmentTests(unittest.TestCase):
    def _toolkit(
        self,
        *,
        chart_status: str = "OK",
        replay_status: str = "OK",
        replay_hash: str = "chart-hash",
        match_result: dict | None = None,
        score_result: dict | None = None,
    ) -> tuple[BakaToolkit, dict]:
        chart = SimpleNamespace(
            status=chart_status,
            error_message=None,
            column_count=4,
            GameMode="3",
            od=8.0,
            process=Mock(),
        )
        replay = SimpleNamespace(
            status=replay_status,
            game_mode=3,
            error_message=None,
            beatmap_hash=replay_hash,
            gekis=1,
            number_300s=2,
            katus=3,
            number_100s=4,
            number_50s=5,
            misses=6,
            process=Mock(),
        )
        ruleset = SimpleNamespace(status="OK", errors=[])
        matcher_result = match_result or {
            "status": "OK",
            "matched_events": [{"action": "HIT", "notes_map_index": 0}],
        }
        scorer_result = score_result or {
            "status": "OK",
            "judgement_counts": [6, 5, 4, 3, 2, 1],
        }
        modules = {
            "osu_file": Mock(return_value=chart),
            "osr_file": Mock(return_value=replay),
            "ruleset_file": Mock(return_value=ruleset),
            "match_notes_and_presses": Mock(return_value=matcher_result),
            "get_score_result": Mock(return_value=scorer_result),
        }
        toolkit = BakaToolkit()
        toolkit.modules = Mock(return_value=modules)
        toolkit.fingerprint = Mock(return_value="test-fingerprint")
        return toolkit, modules

    def _align(self, toolkit: BakaToolkit, **kwargs: object) -> dict:
        with patch("backend.app.baka_toolkit._md5", return_value="chart-hash"):
            return toolkit.align_osu_replay(
                Path("chart.osu"),
                Path("replay.osr"),
                **kwargs,
            )

    def test_stored_score_header_and_scorer_are_not_used_for_input_alignment(self) -> None:
        toolkit, modules = self._toolkit()
        expected_events = [{"action": "HIT", "notes_map_index": 0}]

        result = self._align(toolkit)

        self.assertEqual(result["match"]["matched_events"], expected_events)
        self.assertNotIn("score", result)
        modules["get_score_result"].assert_not_called()

    def test_still_rejects_parser_and_hash_failures(self) -> None:
        invalid_chart_toolkit, _ = self._toolkit(chart_status="ERROR")
        with self.assertRaisesRegex(BakaToolkitError, "chart parser rejected"):
            self._align(invalid_chart_toolkit)

        invalid_replay_toolkit, _ = self._toolkit(replay_status="ERROR")
        with self.assertRaisesRegex(BakaToolkitError, "replay parser rejected"):
            self._align(invalid_replay_toolkit)

        mismatched_hash_toolkit, _ = self._toolkit(replay_hash="other-hash")
        with self.assertRaisesRegex(BakaToolkitError, "beatmap MD5 does not match"):
            self._align(mismatched_hash_toolkit)

    def test_still_rejects_invalid_matcher_structure(self) -> None:
        toolkit, _ = self._toolkit(
            match_result={"status": "OK", "matched_events": [None]},
        )

        with self.assertRaisesRegex(BakaToolkitError, "invalid matched_events list"):
            self._align(toolkit)

    def test_still_rejects_matcher_failure(self) -> None:
        toolkit, _ = self._toolkit(
            match_result={"status": "Error", "error": "matcher failed"},
        )

        with self.assertRaisesRegex(BakaToolkitError, "matcher failed"):
            self._align(toolkit)

    def test_scorer_failure_is_irrelevant_to_input_alignment(self) -> None:
        toolkit, modules = self._toolkit(
            score_result={"status": "Error", "error": "scorer failed"},
        )

        result = self._align(toolkit)
        self.assertEqual(result["match"]["status"], "OK")
        modules["get_score_result"].assert_not_called()


class BakaToolkitScoringAdapterTests(unittest.TestCase):
    @unittest.skipUnless(
        _BAKA_SOURCE_ROOT.is_dir(),
        "authorized Baka source checkout is unavailable",
    )
    def test_fast_adapter_matches_authorized_quadratic_scorer(self) -> None:
        toolkit = BakaToolkit()
        scoring_fingerprint = toolkit.scoring_fingerprint()
        modules = toolkit.modules()
        self.assertEqual(toolkit.scoring_fingerprint(), scoring_fingerprint)
        reference = modules["compute_baka_score_reference"]
        observations = [
            {"note_id": "tap-a", "kind": "tap", "matched": True, "delta_ms": 25.0, "time_ms": 100.0},
            {"note_id": "hold-a", "kind": "hold_head", "matched": True, "delta_ms": -18.0, "time_ms": 100.0},
            {"note_id": "tap-b", "kind": "tap", "matched": False, "delta_ms": None, "time_ms": 200.0},
            {"note_id": "hold-a", "kind": "hold_tail", "matched": True, "delta_ms": 75.0, "time_ms": 300.0},
            {"note_id": "tap-c", "kind": "tap", "matched": False, "delta_ms": None, "time_ms": 400.0},
            {"note_id": "tap-c", "kind": "tap", "matched": True, "delta_ms": 12.0, "time_ms": 400.0},
        ]

        for window in (50.0, 100.0, 200.0):
            for include_tails in (False, True):
                with self.subTest(window=window, include_tails=include_tails):
                    note_ids = list(dict.fromkeys(str(item.get("note_id")) for item in observations))
                    note_indexes = {note_id: index for index, note_id in enumerate(note_ids)}
                    tail_indexes = {
                        note_id: len(note_indexes) + index
                        for index, note_id in enumerate(dict.fromkeys(
                            str(item.get("note_id"))
                            for item in observations
                            if item.get("kind") == "hold_tail"
                        ))
                    }
                    matched_events = []
                    for item in observations:
                        note_id = str(item.get("note_id"))
                        kind = item.get("kind")
                        if kind == "hold_tail":
                            if not include_tails:
                                continue
                            note_index = tail_indexes[note_id]
                            note_kind = modules["NOTE_HOLD_TAIL"]
                            action = "RELEASE" if item.get("matched") else "DROP_HOLD"
                        elif kind == "hold_head":
                            note_index = note_indexes[note_id]
                            note_kind = modules["NOTE_HOLD_HEAD"]
                            action = "HOLD_HEAD" if item.get("matched") else "MISS"
                        else:
                            note_index = note_indexes[note_id]
                            note_kind = modules["NOTE_NORMAL"]
                            action = "HIT" if item.get("matched") else "MISS"
                        matched_events.append({
                            "notes_map_index": note_index,
                            "note_kind": note_kind,
                            "action": action,
                            "time": float(item.get("time_ms", 0.0)),
                            "delta": item.get("delta_ms"),
                        })

                    spec = modules["BakaScoreSpec"](
                        include_tail=include_tails,
                        miss_window_ms=window,
                        curve="quadratic",
                    )
                    expected = reference({
                        "status": "OK",
                        "matched_events": matched_events,
                        "note_count": len(note_indexes) + (len(tail_indexes) if include_tails else 0),
                    }, spec)
                    actual = modules["compute_baka_score"]({
                        "status": "OK",
                        "matched_events": matched_events,
                        "note_count": len(note_indexes) + (len(tail_indexes) if include_tails else 0),
                    }, spec)
                    self.assertEqual(actual["note_count"], expected["note_count"])
                    self.assertAlmostEqual(
                        actual["accuracy_fraction"],
                        expected["accuracy_fraction"],
                        delta=1e-12,
                    )

    @unittest.skipUnless(
        _BAKA_SOURCE_ROOT.is_dir(),
        "authorized Baka source checkout is unavailable",
    )
    def test_multi_window_observation_scoring_matches_single_window_path(self) -> None:
        toolkit = BakaToolkit()
        observations = [
            {"note_id": "tap-a", "kind": "tap", "matched": True, "delta_ms": 25.0, "time_ms": 100.0},
            {"note_id": "hold-a", "kind": "hold_head", "matched": True, "delta_ms": -18.0, "time_ms": 100.0},
            {"note_id": "tap-b", "kind": "tap", "matched": False, "delta_ms": None, "time_ms": 200.0},
            {"note_id": "hold-a", "kind": "hold_tail", "matched": True, "delta_ms": 75.0, "time_ms": 300.0},
            {"note_id": "tap-c", "kind": "tap", "matched": False, "delta_ms": None, "time_ms": 400.0},
            {"note_id": "tap-c", "kind": "tap", "matched": True, "delta_ms": 12.0, "time_ms": 400.0},
        ]

        for include_tails in (False, True):
            with self.subTest(include_tails=include_tails):
                expected = {
                    float(window): toolkit.score_observations(
                        observations,
                        float(window),
                        include_tails,
                    )["accuracy_fraction"]
                    for window in (50, 100, 200)
                }
                actual = toolkit.score_observations_many(
                    observations,
                    (50.0, 100.0, 200.0),
                    include_tails,
                )

                self.assertEqual(actual, expected)

    @unittest.skipUnless(
        _BAKA_SOURCE_ROOT.is_dir(),
        "authorized Baka source checkout is unavailable",
    )
    def test_adapter_falls_back_for_capitalized_student_t(self) -> None:
        toolkit = BakaToolkit()
        modules = toolkit.modules()
        events = [{
            "notes_map_index": 0,
            "note_kind": modules["NOTE_NORMAL"],
            "action": "HIT",
            "time": 0.0,
            "delta": 25.0,
        }]
        spec = modules["BakaScoreSpec"](
            include_tail=False,
            miss_window_ms=100.0,
            curve="student_t",
        )
        payload = {"status": "OK", "matched_events": events, "note_count": 1}
        self.assertEqual(
            modules["compute_baka_score"](payload, spec),
            modules["compute_baka_score_reference"](payload, spec),
        )


if __name__ == "__main__":
    unittest.main()
