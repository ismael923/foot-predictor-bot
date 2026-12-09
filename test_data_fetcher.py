import tempfile
import unittest
from pathlib import Path

from src.data_fetcher import CacheDatabase, DataFetcher


class CacheDatabaseTests(unittest.TestCase):
    def test_upsert_and_expired_entry_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheDatabase(str(Path(directory) / "cache.db"))

            cache.set("match:1", {"version": 1})
            cache.set("match:1", {"version": 2})
            cache.set("expired", {"stale": True}, ttl_seconds=0)

            fetcher = DataFetcher.__new__(DataFetcher)
            fetcher.cache = cache

            self.assertEqual(cache.get("match:1"), {"version": 2})
            self.assertEqual(fetcher.clear_expired(), 1)
            self.assertIsNone(cache.get("expired"))


if __name__ == "__main__":
    unittest.main()
