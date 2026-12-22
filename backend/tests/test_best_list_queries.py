from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

from backend.app.store import Store


@contextmanager
def isolated_store() -> Iterator[Store]:
    with tempfile.TemporaryDirectory() as directory, patch.dict(
        os.environ, {"MALODY_METRICS_DATA": directory}
    ):
        store = Store(Path(directory) / "metrics.sqlite3")
        try:
            yield store
        finally:
            store.close()


def segment(
    segment_id: str,
    *,
    level: str = "sub",
    scope: str = "RC",
    dimension_id: str = "rc-stream-trill",
    parent_id: str = "rc-stream",
    duration_class: str = "regular",
    window_ms: int = 100,
    accuracy: float = 96.0,
    score: float = 8.0,
    difficulty: float = 8.0,
) -> dict[str, object]:
    return {
        "id": segment_id,
        "scope": scope,
        "dimension_id": dimension_id,
        "parent_id": parent_id,
        "dimension_level": level,
        "duration_class": duration_class,
        "window_ms": window_ms,
        "accuracy": accuracy,
        "score": score,
        "difficulty": difficulty,
    }


class BestListQueryTests(unittest.TestCase):
    def test_filtered_regular_sorting_includes_endurance_and_pages_stably(self) -> None:
        with isolated_store() as store:
            store.put_analysis_segments("analysis", [
                segment("a-endurance", duration_class="endurance", score=9.0, difficulty=5.0),
                segment("b-regular", score=9.0, difficulty=7.0),
                segment("c-regular", dimension_id="rc-stream-jacks", score=8.0, difficulty=3.0),
                segment("wrong-scope", scope="LN", score=99.0),
                segment("wrong-parent", parent_id="rc-jacks", score=99.0),
                segment("wrong-window", window_ms=200, score=99.0),
                segment("below-accuracy", accuracy=89.0, score=99.0),
                segment("burst", duration_class="burst", score=99.0),
            ])

            filters = {
                "scope": "RC",
                "dimension_id": "rc-stream",
                "duration_class": "regular",
                "window_ms": 100,
                "min_accuracy": 90.0,
                "sort_by": "score",
                "sort_direction": "desc",
            }
            first_page, total = store.list_analysis_segments(
                "analysis", offset=0, limit=2, **filters,
            )
            second_page, second_total = store.list_analysis_segments(
                "analysis", offset=2, limit=2, **filters,
            )

            self.assertEqual(total, 3)
            self.assertEqual(second_total, 3)
            self.assertEqual(
                [item["id"] for item in first_page + second_page],
                ["a-endurance", "b-regular", "c-regular"],
            )

            difficulty_page, difficulty_total = store.list_analysis_segments(
                "analysis",
                offset=1,
                limit=1,
                **{**filters, "sort_by": "difficulty", "sort_direction": "asc"},
            )
            self.assertEqual(difficulty_total, 3)
            self.assertEqual([item["id"] for item in difficulty_page], ["a-endurance"])

    def test_total_overall_major_parent_and_sub_minor_aliases(self) -> None:
        levels = {
            "total": ("total-entry", "total"),
            "overall": ("overall-entry", "overall"),
            "major": ("major-entry", "major"),
            "parent": ("parent-entry", "parent"),
            "sub": ("sub-entry", "sub"),
            "minor": ("minor-entry", "minor"),
            "other": ("other-entry", "detail"),
        }
        with isolated_store() as store:
            store.put_analysis_segments("analysis", [
                segment(segment_id, level=level, score=float(index))
                for index, (segment_id, level) in enumerate(levels.values())
            ])

            for first_alias, second_alias, expected_ids in (
                ("total", "overall", {"total-entry", "overall-entry"}),
                ("major", "parent", {"major-entry", "parent-entry"}),
                ("sub", "minor", {"sub-entry", "minor-entry"}),
            ):
                with self.subTest(alias=first_alias):
                    first, first_total = store.list_analysis_segments(
                        "analysis", dimension_level=first_alias,
                    )
                    second, second_total = store.list_analysis_segments(
                        "analysis", dimension_level=second_alias,
                    )
                    self.assertEqual(first_total, 2)
                    self.assertEqual(second_total, 2)
                    self.assertEqual(
                        [item["id"] for item in first],
                        [item["id"] for item in second],
                    )
                    self.assertEqual(
                        {item["id"] for item in first}, expected_ids,
                    )

            alias_page, alias_total = store.list_analysis_segments(
                "analysis", dimension_level="overall", offset=1, limit=1,
            )
            self.assertEqual(alias_total, 2)
            self.assertEqual([item["id"] for item in alias_page], ["total-entry"])


if __name__ == "__main__":
    unittest.main()
