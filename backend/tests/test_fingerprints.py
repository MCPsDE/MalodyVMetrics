from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from backend.app import fingerprints
from backend.app.fingerprints import (
    FileChangedDuringReadError,
    content_fingerprint,
)
from backend.app.store import Store


class IncrementalFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        trust_override = patch.dict(
            os.environ,
            {
                fingerprints._TRUSTED_FILE_INDEX_ENV: "0",
                fingerprints._TRUST_FILE_CONTENT_ENV: "0",
            },
        )
        trust_override.start()
        self.addCleanup(trust_override.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(self.root / "metrics.sqlite3")
        self.addCleanup(self.store.close)
        self.sample = self.root / "input.osu"
        self.sample.write_bytes(b"original chart data")

    def _cache_key(self) -> str:
        return os.path.normcase(str(self.sample.resolve()))

    def test_legacy_hashed_file_index_key_is_migrated_on_read(self) -> None:
        expected = hashlib.sha256(self.sample.read_bytes()).hexdigest()
        path_key = self._cache_key()
        legacy_key = fingerprints._legacy_file_index_cache_key(path_key)
        revision, metadata_kind, cacheable = fingerprints._file_revision_details(self.sample)
        self.assertTrue(cacheable)
        self.store.put_cache("file_index", legacy_key, {
            "format_version": fingerprints._FILE_INDEX_FORMAT,
            "path_key": path_key,
            "revision": list(revision),
            "metadata_kind": metadata_kind,
            "sha256": expected,
        })

        with patch.dict(os.environ, {
            fingerprints._TRUSTED_FILE_INDEX_ENV: "1",
            fingerprints._TRUST_FILE_CONTENT_ENV: "0",
        }):
            actual = content_fingerprint(self.store, self.sample)

        self.assertEqual(actual, expected)
        self.assertEqual(self.store.get_cache("file_index", path_key)["sha256"], expected)
        with (
            patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}),
            patch.object(
                fingerprints,
                "_legacy_file_index_cache_key",
                side_effect=AssertionError("migrated path key should not be hashed again"),
            ),
            patch.object(self.store, "get_cache", wraps=self.store.get_cache) as get_cache,
        ):
            self.assertEqual(content_fingerprint(self.store, self.sample), expected)
        get_cache.assert_called_once_with("file_index", path_key)

    def test_unchanged_supported_file_skips_payload_hash(self) -> None:
        _, metadata_kind, cacheable = fingerprints._file_revision_details(self.sample)
        if not cacheable:
            self.skipTest("The current filesystem does not provide trusted change metadata.")

        initial = content_fingerprint(self.store, self.sample)
        with (
            patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file,
            patch.object(self.store, "get_cache", wraps=self.store.get_cache) as get_cache,
            patch.object(
                fingerprints,
                "verify_file_revision",
                wraps=fingerprints.verify_file_revision,
            ) as verify_revision,
        ):
            repeated = content_fingerprint(self.store, self.sample)

        self.assertEqual(initial, hashlib.sha256(b"original chart data").hexdigest())
        self.assertEqual(repeated, initial)
        hash_file.assert_not_called()
        get_cache.assert_called_once_with("file_index", self._cache_key())
        verify_revision.assert_not_called()
        self.assertEqual(
            self.store.get_cache("file_index", self._cache_key())["metadata_kind"],
            metadata_kind,
        )

    def test_trusted_file_index_hit_checks_lightweight_revision_without_content_hash(self) -> None:
        with patch.dict(os.environ, {
            fingerprints._TRUSTED_FILE_INDEX_ENV: "1",
            fingerprints._TRUST_FILE_CONTENT_ENV: "0",
        }):
            expected = content_fingerprint(self.store, self.sample)
        _, metadata_kind, cacheable = fingerprints._file_revision_details(self.sample)
        self.assertTrue(cacheable)
        trusted_path_revision = patch.object(
            fingerprints,
            "_trusted_path_revision",
            wraps=fingerprints._trusted_path_revision,
        )
        with (
            patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}),
            patch.object(
                fingerprints,
                "_revision_for_open_file",
                side_effect=AssertionError("warm hit should not reopen the file"),
            ),
            trusted_path_revision as revision_check,
            patch.object(
                fingerprints,
                "_fast_file_revision",
                side_effect=AssertionError("warm hit should use a path stat"),
            ),
            patch.object(
                fingerprints,
                "_hash_file",
                side_effect=AssertionError("trusted cache hit should skip content hashing"),
            ),
            patch.object(self.store, "get_cache", wraps=self.store.get_cache) as get_cache,
        ):
            actual = content_fingerprint(self.store, self.sample)

        self.assertEqual(actual, expected)
        get_cache.assert_called_once_with("file_index", self._cache_key())
        revision_check.assert_called_once_with(self.sample.resolve(),)

    def test_trusted_cold_file_uses_revision_fingerprint_without_content_hash(self) -> None:
        with patch.dict(
            os.environ,
            {
                fingerprints._TRUSTED_FILE_INDEX_ENV: "1",
                fingerprints._TRUST_FILE_CONTENT_ENV: "1",
            },
        ):
            with patch.object(
                fingerprints,
                "_hash_file",
                side_effect=AssertionError("trusted cold path must skip content hashing"),
            ):
                fingerprint, revision, trusted_hit = fingerprints.content_fingerprint_with_revision(
                    self.store,
                    self.sample,
                )

        self.assertFalse(trusted_hit)
        self.assertEqual(len(fingerprint), 64)
        self.assertNotEqual(fingerprint, hashlib.sha256(self.sample.read_bytes()).hexdigest())
        self.assertEqual(
            self.store.get_cache("file_index", self._cache_key())["fingerprint_mode"],
            "revision",
        )

    def test_trusted_file_revision_cache_skips_repeated_sqlite_lookup(self) -> None:
        with patch.dict(
            os.environ,
            {
                fingerprints._TRUSTED_FILE_INDEX_ENV: "1",
                fingerprints._TRUST_FILE_CONTENT_ENV: "1",
            },
        ):
            expected, expected_revision, _ = fingerprints.content_fingerprint_with_revision(
                self.store,
                self.sample,
            )
            with patch.object(
                self.store,
                "get_cache",
                side_effect=AssertionError("warm trusted fingerprint must not query SQLite"),
            ):
                actual, actual_revision, trusted_hit = fingerprints.content_fingerprint_with_revision(
                    self.store,
                    self.sample,
                )

        self.assertEqual(actual, expected)
        self.assertEqual(actual_revision, expected_revision)
        self.assertTrue(trusted_hit)

    def test_strict_mode_replaces_revision_fingerprint_with_content_sha(self) -> None:
        with patch.dict(
            os.environ,
            {
                fingerprints._TRUSTED_FILE_INDEX_ENV: "1",
                fingerprints._TRUST_FILE_CONTENT_ENV: "1",
            },
        ):
            revision_fingerprint = content_fingerprint(self.store, self.sample)
        expected = hashlib.sha256(self.sample.read_bytes()).hexdigest()
        self.assertNotEqual(revision_fingerprint, expected)

        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "0"}):
            strict_fingerprint = content_fingerprint(self.store, self.sample)

        self.assertEqual(strict_fingerprint, expected)
        self.assertIsNone(self.store.get_cache("file_index", self._cache_key()).get("fingerprint_mode"))

    def test_trusted_file_index_rehashes_after_file_revision_changes(self) -> None:
        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}):
            original = content_fingerprint(self.store, self.sample)
            self.sample.write_bytes(b"changed file bytes with different size")

            with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
                updated = content_fingerprint(self.store, self.sample)

        self.assertEqual(updated, hashlib.sha256(b"changed file bytes with different size").hexdigest())
        self.assertNotEqual(updated, original)
        hash_file.assert_called_once()

    def test_parse_cache_miss_refreshes_a_trusted_fingerprint(self) -> None:
        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}):
            original = content_fingerprint(self.store, self.sample)
            stale, revision, trusted_cache_hit = fingerprints.content_fingerprint_with_revision(
                self.store,
                self.sample,
            )
            with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
                unchanged, _ = fingerprints.refresh_trusted_fingerprint_after_parse_miss(
                    self.store,
                    self.sample,
                    stale,
                    revision,
                    trusted_cache_hit,
                )
            self.assertEqual(unchanged, original)
            hash_file.assert_not_called()

            self.sample.write_bytes(b"changed before parser cache miss")
            refreshed, _ = fingerprints.refresh_trusted_fingerprint_after_parse_miss(
                self.store,
                self.sample,
                stale,
                revision,
                trusted_cache_hit,
            )

        expected = hashlib.sha256(b"changed before parser cache miss").hexdigest()
        self.assertEqual(stale, original)
        self.assertTrue(trusted_cache_hit)
        self.assertEqual(refreshed, expected)
        self.assertEqual(self.store.get_cache("file_index", self._cache_key())["sha256"], expected)

    def test_trusted_file_index_rehashes_same_size_replacement(self) -> None:
        original_content = b"first"
        replacement_content = b"other"
        self.sample.write_bytes(original_content)
        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}):
            original = content_fingerprint(self.store, self.sample)
            time.sleep(0.02)
            self.sample.write_bytes(replacement_content)
            with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
                updated = content_fingerprint(self.store, self.sample)

        self.assertEqual(self.sample.stat().st_size, len(original_content))
        self.assertEqual(updated, hashlib.sha256(replacement_content).hexdigest())
        self.assertNotEqual(updated, original)
        hash_file.assert_called_once()

    def test_trusted_file_index_uses_strictly_refreshed_store_entry(self) -> None:
        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}):
            original = content_fingerprint(self.store, self.sample)
        self.sample.write_bytes(b"updated after strict refresh")

        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "0"}):
            updated = content_fingerprint(self.store, self.sample)
        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}):
            trusted_updated = content_fingerprint(self.store, self.sample)

        expected = hashlib.sha256(b"updated after strict refresh").hexdigest()
        self.assertNotEqual(original, updated)
        self.assertEqual(updated, expected)
        self.assertEqual(trusted_updated, expected)

    def test_trusted_file_index_deletion_rehashes_even_after_prior_hit(self) -> None:
        with patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}):
            original = content_fingerprint(self.store, self.sample)
            cache_key = self._cache_key()
            self.sample.write_bytes(b"changed after index deletion")
            with self.store._lock, self.store._connection:
                self.store._connection.execute(
                    "DELETE FROM stage_cache WHERE stage=? AND cache_key=?",
                    ("file_index", cache_key),
                )

            with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
                updated = content_fingerprint(self.store, self.sample)

        expected = hashlib.sha256(b"changed after index deletion").hexdigest()
        self.assertNotEqual(original, updated)
        self.assertEqual(updated, expected)
        hash_file.assert_called_once()

    def test_trusted_mode_skips_post_read_revision_validation(self) -> None:
        with (
            patch.dict(os.environ, {fingerprints._TRUSTED_FILE_INDEX_ENV: "1"}),
            patch.object(
                fingerprints,
                "file_revision",
                side_effect=AssertionError("trusted mode must skip post-read revision validation"),
            ),
        ):
            fingerprints.verify_file_revision(self.sample, (0, 0, 0, 0))

    def test_concurrent_same_file_misses_hash_once(self) -> None:
        original_hash = fingerprints._hash_file

        def slow_hash(source: BinaryIO) -> str:
            time.sleep(0.03)
            return original_hash(source)

        with patch.object(fingerprints, "_hash_file", side_effect=slow_hash) as hash_file:
            with ThreadPoolExecutor(max_workers=8) as executor:
                values = list(executor.map(
                    lambda _: content_fingerprint(self.store, self.sample),
                    range(8),
                ))

        self.assertEqual(values, [hashlib.sha256(b"original chart data").hexdigest()] * 8)
        hash_file.assert_called_once()

    def test_each_store_maintains_its_own_file_index(self) -> None:
        initial = content_fingerprint(self.store, self.sample)
        other_store = Store(self.root / "other.sqlite3")
        self.addCleanup(other_store.close)

        with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
            repeated = content_fingerprint(other_store, self.sample)

        self.assertEqual(repeated, initial)
        hash_file.assert_called_once()
        self.assertEqual(
            other_store.get_cache("file_index", self._cache_key())["sha256"],
            initial,
        )

    def test_uncacheable_revision_skips_sqlite_file_index(self) -> None:
        revision = (self.sample.stat().st_size, 1, 1, 1)
        with (
            patch.object(
                fingerprints,
                "_revision_for_open_file",
                return_value=(revision, "untrusted-change-metadata", False),
            ),
            patch.object(self.store, "get_cache", wraps=self.store.get_cache) as get_cache,
            patch.object(self.store, "put_cache", wraps=self.store.put_cache) as put_cache,
            patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file,
        ):
            fingerprint, returned_revision, trusted_cache_hit = fingerprints.content_fingerprint_with_revision(
                self.store,
                self.sample,
            )

        self.assertEqual(fingerprint, hashlib.sha256(b"original chart data").hexdigest())
        self.assertEqual(returned_revision, revision)
        self.assertFalse(trusted_cache_hit)
        hash_file.assert_called_once()
        get_cache.assert_not_called()
        put_cache.assert_not_called()

    def test_changed_file_is_rehashed(self) -> None:
        original = content_fingerprint(self.store, self.sample)
        self.sample.write_bytes(b"changed chart data")

        with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
            changed = content_fingerprint(self.store, self.sample)

        self.assertEqual(changed, hashlib.sha256(b"changed chart data").hexdigest())
        self.assertNotEqual(changed, original)
        hash_file.assert_called_once()

    def test_same_size_replacement_with_restored_mtime_is_rehashed(self) -> None:
        original_content = b"first"
        replacement_content = b"other"
        self.sample.write_bytes(original_content)
        original_stat = self.sample.stat()
        original_fingerprint = content_fingerprint(self.store, self.sample)

        time.sleep(0.02)
        self.sample.write_bytes(replacement_content)
        os.utime(
            self.sample,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )

        changed = content_fingerprint(self.store, self.sample)

        self.assertEqual(self.sample.stat().st_size, original_stat.st_size)
        self.assertEqual(self.sample.stat().st_mtime_ns, original_stat.st_mtime_ns)
        self.assertEqual(changed, hashlib.sha256(replacement_content).hexdigest())
        self.assertNotEqual(changed, original_fingerprint)

    def test_deleted_and_recreated_file_is_rehashed(self) -> None:
        original_content = b"before"
        replacement_content = b"after!"
        self.sample.write_bytes(original_content)
        original_stat = self.sample.stat()
        original_fingerprint = content_fingerprint(self.store, self.sample)

        self.sample.unlink()
        self.sample.write_bytes(replacement_content)
        os.utime(
            self.sample,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )

        changed = content_fingerprint(self.store, self.sample)

        self.assertEqual(changed, hashlib.sha256(replacement_content).hexdigest())
        self.assertNotEqual(changed, original_fingerprint)

    def test_old_cache_format_is_ignored_and_refreshed(self) -> None:
        content_fingerprint(self.store, self.sample)
        cached = self.store.get_cache("file_index", self._cache_key())
        cached["format_version"] = 1
        self.store.put_cache("file_index", self._cache_key(), cached)
        with patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file:
            fingerprint = content_fingerprint(self.store, self.sample)

        hash_file.assert_called_once()
        self.assertEqual(
            fingerprint,
            hashlib.sha256(b"original chart data").hexdigest(),
        )
        self.assertEqual(
            self.store.get_cache("file_index", self._cache_key())["format_version"],
            2,
        )

    def test_file_change_during_hash_is_rejected(self) -> None:
        original_hash = fingerprints._hash_file

        def mutate_then_hash(source: BinaryIO) -> str:
            source.read(1)
            self.sample.write_bytes(b"replacement data written mid-read")
            return original_hash(source)

        with patch.object(fingerprints, "_hash_file", side_effect=mutate_then_hash):
            with self.assertRaises(FileChangedDuringReadError):
                content_fingerprint(self.store, self.sample)

    @unittest.skipUnless(os.name == "nt", "Windows-specific fallback verification.")
    def test_windows_without_ntfs_metadata_hashes_on_each_call(self) -> None:
        with (
            patch.object(fingerprints, "_windows_ntfs_revision", return_value=None),
            patch.object(fingerprints, "_hash_file", wraps=fingerprints._hash_file) as hash_file,
        ):
            content_fingerprint(self.store, self.sample)
            content_fingerprint(self.store, self.sample)

        self.assertEqual(hash_file.call_count, 2)


if __name__ == "__main__":
    unittest.main()
