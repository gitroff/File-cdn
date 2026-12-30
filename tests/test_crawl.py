import argparse
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from filenext.catalog import CatalogError
from filenext.crawl import main, nonnegative, run_index


class CrawlTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_and_summary(self):
        store = AsyncMock()
        indexer = AsyncMock()
        async def index(url, stats, *, limit):
            self.assertIsNone(limit)
            stats.update(pages=2, discovered=3, saved=2, duplicates=1)
        indexer.index.side_effect = index
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.md"
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(path)}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(await run_index("https://example.test/model", 0, store, indexer=indexer), 0)
            self.assertIn("| New records saved | 2 |", path.read_text())
            self.assertIn("Complete", path.read_text())
        store.close.assert_awaited_once()

    async def test_partial_failure_exits_nonzero_and_closes(self):
        store = AsyncMock()
        indexer = AsyncMock()
        async def index(url, stats, *, limit):
            self.assertEqual(limit, 10)
            stats.update(pages=1, discovered=2, saved=1)
            raise CatalogError("Later batch failed")
        indexer.index.side_effect = index
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(await run_index("https://example.test/model", 10, store, indexer=indexer), 1)
        self.assertIn("Saved: 1", log.getvalue())
        store.close.assert_awaited_once()

    def test_missing_token_and_invalid_limit(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": ""}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["https://example.test/model"]), 2)
        self.assertEqual(nonnegative("0"), 0)
        with self.assertRaises(argparse.ArgumentTypeError):
            nonnegative("-1")
