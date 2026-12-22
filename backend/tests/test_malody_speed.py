from __future__ import annotations

import unittest

from backend.app.malody_speed import (
    malody_playback_rate,
    scale_malody_chart_timeline,
    scale_observations_to_playback_time,
)


class MalodyPlaybackSpeedTests(unittest.TestCase):
    def test_rate_uses_replay_settings_custom_speed_and_speed_mods(self) -> None:
        self.assertEqual(malody_playback_rate({"source": "malody", "mods": ["Dash"]}), 1.2)
        self.assertEqual(malody_playback_rate({"source": "malody", "mods": ["Rush"]}), 1.5)
        self.assertEqual(malody_playback_rate({"source": "malody", "mods": ["Slow"]}), 0.8)
        self.assertEqual(
            malody_playback_rate({"source": "malody", "custom_judge": "S0.60"}),
            0.6,
        )
        self.assertEqual(
            malody_playback_rate({"source": "malody", "judge_settings": {"speed": 0.8}, "mods": ["Rush"]}),
            0.8,
        )
        self.assertEqual(malody_playback_rate({"source": "osu", "mods": 0}), 1.0)

    def test_scaled_chart_and_observations_share_playback_clock_for_osu_chart(self) -> None:
        chart = {
            "source": "osu",
            "notes": [{"id": "hold", "lane": 0, "start_ms": 1500.0, "end_ms": 3000.0, "kind": "hold"}],
            "timing_points": [{"offset_ms": 0.0, "bpm": 120.0}],
            "classifier_origin_ms": 1500.0,
            "main_bpm": 120.0,
        }

        scaled = scale_malody_chart_timeline(chart, 1.5)

        self.assertEqual(scaled["notes"][0]["start_ms"], 1000.0)
        self.assertEqual(scaled["notes"][0]["end_ms"], 2000.0)
        self.assertEqual(scaled["timing_points"][0], {"offset_ms": 0.0, "bpm": 180.0})
        self.assertEqual(scaled["classifier_origin_ms"], 1000.0)
        observations = [{"time_ms": 1500.0, "event_time_ms": 1485.0, "delta_ms": 15.0}]
        self.assertEqual(
            scale_observations_to_playback_time(observations, 1.5),
            [{"time_ms": 1000.0, "event_time_ms": 990.0, "delta_ms": 10.0}],
        )
        self.assertEqual(scale_malody_chart_timeline(chart, 1.0), chart)


if __name__ == "__main__":
    unittest.main()
