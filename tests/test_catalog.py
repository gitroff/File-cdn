import base64
import json
import unittest

import httpx

from filenext.catalog import CatalogIndexer, GitHubCatalog, CatalogError, chunk_path, identity
from filenext.extractors.veporn import VePornExtractor

POST = "https://veporn.com/example-video-1234"
CDN = "https://cdn.example.test/sample.mp4"
THUMB = "https://cdn.example.test/sample.jpg"
HTML = '<script type="application/ld+json">' + json.dumps({
    "@type": "VideoObject", "name": "Sample video", "duration": "PT1M",
    "contentUrl": CDN, "thumbnailUrl": THUMB, "genre": ["Demo"],
    "actor": [{"name": "Example"}],
}) + "</script>"


class FakeGitHub:
    def __init__(self):
        self.files = {}
        self.writes = 0
        self.conflict = False

    def __call__(self, request):
        path = request.url.path.split("/contents/", 1)[-1]
        if request.method == "GET":
            if path not in self.files:
                return httpx.Response(404)
            return httpx.Response(200, json=self.files[path])
        if self.conflict:
            self.conflict = False
            return httpx.Response(409)
        payload = json.loads(request.content)
        if path in self.files:
            assert payload["sha"] == self.files[path]["sha"]
        self.writes += 1
        self.files[path] = dict(encoding="base64", content=payload["content"], sha=str(self.writes))
        return httpx.Response(201)


def counters():
    return dict(pages=0, discovered=0, saved=0, duplicates=0, updated=0, failed=0)


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.github = FakeGitHub()
        self.store = GitHubCatalog("test-token", "owner/catalog", transport=httpx.MockTransport(self.github))
        self.calls = []
        def html_handler(request):
            self.calls.append(str(request.url))
            if str(request.url) != POST:
                raise AssertionError("Unexpected media or thumbnail request")
            return httpx.Response(200, text=HTML, headers={"content-type": "text/html"})
        self.extractor = VePornExtractor(transport=httpx.MockTransport(html_handler))
        self.indexer = CatalogIndexer(self.store, self.extractor)

    async def asyncTearDown(self):
        await self.store.close()

    async def test_only_metadata_and_repeat_skip(self):
        stats = counters()
        await self.indexer.index(POST, stats)
        self.assertEqual(stats["saved"], 1)
        self.assertEqual(self.calls, [POST])
        path = chunk_path("1234")
        rows, _ = await self.store.read_chunk(path)
        record = rows["veporn:1234"]
        self.assertEqual(record["cdn_url"], CDN)
        self.assertEqual(record["thumbnail_url"], THUMB)
        self.assertEqual(record["categories"], ["Demo"])
        self.assertEqual(record["models"], ["Example"])
        stats = counters()
        await self.indexer.index(POST + "?tracking=1", stats)
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(self.github.writes, 1)
        self.assertEqual(self.calls, [POST])

    async def test_conflict_retry_and_category_merge(self):
        self.github.conflict = True
        await self.indexer.index(POST, counters())
        async def pages(url):
            yield 1, [POST, POST]
            yield 2, [POST]
        self.extractor.iter_collection_pages = pages
        stats = counters()
        await self.indexer.index("https://veporn.com/category/example", stats, limit=1)
        self.assertEqual(stats["pages"], 1)
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(stats["updated"], 1)
        rows, _ = await self.store.read_chunk(chunk_path("1234"))
        self.assertEqual(rows["veporn:1234"]["categories"], ["Demo", "example"])
        self.assertEqual(self.calls, [POST])

    async def test_invalid_existing_chunk_refuses_overwrite(self):
        self.github.files[chunk_path("1234")] = dict(encoding="base64", content=base64.b64encode(b"{}").decode(), sha="bad")
        with self.assertRaises(CatalogError):
            await self.indexer.index(POST, counters())
        self.assertEqual(self.github.writes, 0)

    async def test_batch_two_records_same_chunk(self):
        other = "https://veporn.com/example-video-1235"
        async def pages(url):
            yield 1, [POST, other]
        self.extractor.iter_collection_pages = pages
        self.extractor.transport = httpx.MockTransport(lambda req: httpx.Response(200, text=HTML, headers={"content-type":"text/html"}))
        stats = counters()
        await self.indexer.index("https://veporn.com/category/example", stats)
        self.assertEqual(stats["saved"], 2)
        self.assertEqual(self.github.writes, 1)

    async def test_missing_thumbnail_and_player_url_skipped(self):
        self.extractor.transport = httpx.MockTransport(lambda req: httpx.Response(200,
            text=HTML.replace(CDN, "https://example.test/player").replace(THUMB, ""),
            headers={"content-type":"text/html"}))
        stats = counters()
        await self.indexer.index(POST, stats)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(self.github.writes, 0)

    def test_chunk_identity(self):
        self.assertEqual(identity(POST), identity("https://www.veporn.com/renamed-1234?x=1"))
        self.assertEqual(chunk_path("1234"), chunk_path("1499"))
        self.assertNotEqual(chunk_path("1234"), chunk_path("1500"))
        with self.assertRaises(CatalogError):
            identity("https://example.test/example-video-1234")

    async def test_model_collection_all_pages_and_tags(self):
        other = "https://veporn.com/second-video-1235"
        async def pages(url):
            self.assertEqual(url, "https://veporn.com/pornstar/example-model")
            yield 1, [POST]
            yield 2, [POST, other]
        self.extractor.iter_collection_pages = pages
        self.extractor.transport = httpx.MockTransport(lambda req: httpx.Response(200, text=HTML, headers={"content-type": "text/html"}))
        stats = counters()
        await self.indexer.index("https://veporn.com/pornstar/example-model", stats)
        self.assertEqual((stats["pages"], stats["discovered"], stats["saved"]), (2, 2, 2))
        rows, _ = await self.store.read_chunk(chunk_path("1234"))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("example-model" in row["models"] for row in rows.values()))
