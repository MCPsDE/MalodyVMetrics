from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app import scanner as scanner_module
from backend.app.module_runtime import parser_cache_key
from backend.app.scanner import (
    _SCAN_CACHE_PREFETCH_BATCH_SIZE,
    _ScanCacheWriteBatch,
    _iter_cache_prefetched_paths,
    _read_replay_metadata,
)
from backend.app.store import Store


_SYNTHETIC_REPLAY_MODULE = {
    "builtin": True,
    "identity": {
        "id": "synthetic-replay-parser",
        "stage": "replay_parser",
        "version": "test",
        "source_sha256": "synthetic-source",
        "manifest_sha256": "synthetic-manifest",
        "parameters": {},
    },
}


class ScannerWarmBatchTests(unittest.TestCase):
    def test_warm_cache_reads_replay_batches_and_reparses_only_changed_replay(
        self,
    ) -> None:
        replay_count = _SCAN_CACHE_PREFETCH_BATCH_SIZE * 2 + 5
        expected_batch_sizes = [
            min(_SCAN_CACHE_PREFETCH_BATCH_SIZE, replay_count - offset)
            for offset in range(0, replay_count, _SCAN_CACHE_PREFETCH_BATCH_SIZE)
        ]

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            replay_paths = [
                root / "replays" / f"replay-{index:03}.mrv"
                for index in range(replay_count)
            ]
            fingerprints = {
                path: (
                    hashlib.sha256(path.name.encode("ascii")).hexdigest(),
                    (1, index + 1, 0, index + 1),
                    False,
                )
                for index, path in enumerate(replay_paths)
            }
            metadata_by_fingerprint = {
                details[0]: {
                    "chart_hash": "0" * 32,
                    "player_name": f"Synthetic Player {index:03}",
                    "user_id": index + 1,
                    "mode": 0,
                    "mods": [],
                }
                for index, details in enumerate(fingerprints.values())
            }

            def metadata_cache_key(path: Path, fingerprint: str) -> str:
                parser_key = parser_cache_key(
                    _SYNTHETIC_REPLAY_MODULE,
                    {
                        "path": str(path),
                        "format": "mrv",
                        "file_sha256": fingerprint,
                        "source": "malody",
                    },
                )
                return f"metadata-v1:{parser_key}"

            cache_records = [
                (
                    "replay_metadata_parse",
                    metadata_cache_key(path, details[0]),
                    metadata_by_fingerprint[details[0]],
                )
                for path, details in fingerprints.items()
            ]
            changed_replay = replay_paths[1]
            store = Store(root / "metrics.sqlite3")
            try:
                store.put_cache_records(cache_records)
                cache_store = _ScanCacheWriteBatch(store)

                def read_metadata_batch() -> list[dict[str, object]]:
                    results = []
                    for path, prepared in _iter_cache_prefetched_paths(
                        iter(replay_paths),
                        cache_store,
                        _SYNTHETIC_REPLAY_MODULE,
                        replay_metadata=True,
                    ):
                        self.assertNotIn("error", prepared)
                        results.append(
                            _read_replay_metadata(
                                path,
                                cache_store,
                                _SYNTHETIC_REPLAY_MODULE,
                                path_is_resolved=True,
                                fingerprint_details=prepared["fingerprint_details"],
                            )
                        )
                    cache_store.flush()
                    return results

                with (
                    patch.object(
                        store,
                        "get_cache_many",
                        wraps=store.get_cache_many,
                    ) as get_cache_many,
                    patch.object(
                        scanner_module,
                        "parse_replay_metadata_dict",
                        side_effect=lambda path: metadata_by_fingerprint[
                            fingerprints[path][0]
                        ],
                    ) as parse_metadata,
                    patch.object(
                        scanner_module,
                        "content_fingerprint_with_revision",
                        side_effect=lambda _store, path, **_: fingerprints[path],
                    ),
                    patch.object(
                        scanner_module,
                        "_verify_resolved_file_revision",
                    ),
                ):
                    warm_metadata = read_metadata_batch()
                    self.assertEqual(parse_metadata.call_count, 0)

                    metadata_batch_sizes = [
                        len(call.args[1])
                        for call in get_cache_many.call_args_list
                        if call.args[0] == "replay_metadata_parse"
                    ]
                    self.assertEqual(metadata_batch_sizes, expected_batch_sizes)
                    self.assertLess(len(metadata_batch_sizes), replay_count)

                    changed_fingerprint = hashlib.sha256(
                        b"changed replay contents"
                    ).hexdigest()
                    old_fingerprint = fingerprints[changed_replay][0]
                    fingerprints[changed_replay] = (
                        changed_fingerprint,
                        (2, 999, 0, 2),
                        False,
                    )
                    metadata_by_fingerprint[changed_fingerprint] = {
                        **metadata_by_fingerprint[old_fingerprint],
                        "player_name": "Updated Synthetic Player",
                    }
                    updated_metadata = read_metadata_batch()

                    self.assertEqual(parse_metadata.call_count, 1)
                    self.assertEqual(
                        Path(parse_metadata.call_args.args[0]),
                        changed_replay,
                    )
                    self.assertEqual(
                        warm_metadata[0]["player_name"],
                        "Synthetic Player 000",
                    )
                    self.assertEqual(
                        updated_metadata[1]["player_name"],
                        "Updated Synthetic Player",
                    )
                    self.assertEqual(
                        [
                            len(call.args[1])
                            for call in get_cache_many.call_args_list
                            if call.args[0] == "replay_metadata_parse"
                        ],
                        expected_batch_sizes * 2,
                    )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
