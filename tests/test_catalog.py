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


def api_entry(vid, slug=None):
    return {"id": vid, "slug": slug or f"example-video-{vid}",
            "title": "Sample video", "cdnUrl": CDN, "thumbnailUrl": THUMB,
            "duration": 60, "tags": ["example"]}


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
            yield 1, [api_entry(1234), api_entry(1234)]
            yield 2, [api_entry(1234)]
        self.extractor.iter_collection_metadata = pages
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
            yield 1, [api_entry(1234), api_entry(1235)]
        self.extractor.iter_collection_metadata = pages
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
            yield 1, [api_entry(1234)]
            yield 2, [api_entry(1234), api_entry(1235)]
        self.extractor.iter_collection_metadata = pages
        self.extractor.transport = httpx.MockTransport(lambda req: httpx.Response(200, text=HTML, headers={"content-type": "text/html"}))
        stats = counters()
        await self.indexer.index("https://veporn.com/pornstar/example-model", stats)
        self.assertEqual((stats["pages"], stats["discovered"], stats["saved"]), (2, 2, 2))
        rows, _ = await self.store.read_chunk(chunk_path("1234"))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("example-model" in row["models"] for row in rows.values()))

    async def test_api_records_with_nonnumeric_ids_and_slugs_first_batch(self):
        entries = []
        for idx in range(85):
            entry = api_entry(f"uuid-example-{idx}", f"sample-without-numeric-suffix-{chr(97 + idx % 26)}")
            entry["cdnUrl"] = f"https://cdn.example.test/media/{idx}.mp4"
            entry["externalId"] = str(idx)
            entries.append(entry)
        calls = []
        async def handler(request):
            calls.append(str(request.url))
            if request.url.path == "/pornstar/example-model":
                return httpx.Response(200, text='<html></html>', headers={"content-type": "text/html"})
            self.assertEqual(request.url.path, "/api/videos")
            self.assertEqual(request.url.params["pornstar"], "example-model")
            start = int(request.url.params.get("cursor", "0"))
            end = min(start + 24, len(entries))
            return httpx.Response(200, json={
                "data": entries[start:end], "hasMore": end < len(entries),
                "nextCursor": str(end) if end < len(entries) else None,
            })
        self.extractor.transport = httpx.MockTransport(handler)
        stats = counters()
        await self.indexer.index("https://veporn.com/pornstar/example-model", stats)
        self.assertEqual((stats["pages"], stats["discovered"], stats["saved"], stats["failed"]), (4, 85, 85, 0))
        self.assertEqual(len(calls), 5)
        self.assertNotIn("cursor=", calls[1])
        self.assertLess(len(self.github.files), 85)
        row, _ = await self.store.read_chunk(chunk_path("uuid-example-0"))
        self.assertEqual(row["veporn:uuid-example-0"]["cdn_url"], "https://cdn.example.test/media/0.mp4")
        self.assertIn("example-model", row["veporn:uuid-example-0"]["models"])
        stats = counters()
        await self.indexer.index("https://veporn.com/pornstar/example-model", stats)
        self.assertEqual((stats["saved"], stats["duplicates"]), (0, 85))

    async def test_invalid_api_record_does_not_fabricate_cdn(self):
        async def pages(url):
            yield 1, [{**api_entry("uuid-1", "no-numeric-slug"), "cdnUrl": None}]
        self.extractor.iter_collection_metadata = pages
        stats = counters()
        await self.indexer.index("https://veporn.com/category/example", stats)
        self.assertEqual((stats["discovered"], stats["saved"], stats["failed"]), (1, 0, 1))
        self.assertEqual(self.github.writes, 0)

    async def test_repair_existing_player_link_without_video_requests(self):
        vid = "uuid-player-sample"
        player = "https://mydaddy.cc/video/demo/"
        source = "https://cdn.example.test/sample-1080.mp4"
        path = chunk_path(vid)
        stale = {"id": "veporn:" + vid, "video_id": vid, "cdn_url": player,
                 "title": "Sample", "models": ["before"], "categories": []}
        await self.store.save_chunk(path, [stale])
        async def pages(url):
            yield 1, [{**api_entry(vid, "sample-player"), "cdnUrl": player}]
        self.extractor.iter_collection_metadata = pages
        requests = []
        async def handle(request):
            requests.append(str(request.url))
            self.assertEqual(str(request.url), player)
            self.assertNotIn("Range", request.headers)
            return httpx.Response(200, text=f'<video><source src="{source}" type="video/mp4"></video>',
                                  headers={"content-type": "text/html"})
        self.extractor.transport = httpx.MockTransport(handle)
        stats = counters()
        await self.indexer.index("https://veporn.com/pornstar/example", stats)
        self.assertEqual((stats["discovered"], stats["saved"], stats["updated"], stats["failed"]), (1, 0, 1, 0))
        rows, _ = await self.store.read_chunk(path)
        record = rows["veporn:" + vid]
        self.assertEqual(record["cdn_url"], source)
        self.assertEqual(record["player_url"], player)
        self.assertEqual(record["cdn_status"], "resolved")
        self.assertEqual(requests, [player])

    async def test_unresolved_player_no_longer_mislabeled_as_cdn(self):
        vid = "uuid-unresolved"
        player = "https://mydaddy.cc/video/demo/"
        path = chunk_path(vid)
        stale = {"id": "veporn:" + vid, "video_id": vid, "cdn_url": player,
                 "title": "Sample", "models": [], "categories": []}
        await self.store.save_chunk(path, [stale])
        async def pages(url):
            yield 1, [{**api_entry(vid, "sample-player"), "cdnUrl": player}]
        self.extractor.iter_collection_metadata = pages
        self.extractor.transport = httpx.MockTransport(lambda req: httpx.Response(
            200, text="<html>Player placeholder</html>", headers={"content-type": "text/html"}))
        stats = counters()
        await self.indexer.index("https://veporn.com/pornstar/example", stats)
        rows, _ = await self.store.read_chunk(path)
        self.assertIsNone(rows["veporn:" + vid]["cdn_url"])
        self.assertEqual(rows["veporn:" + vid]["player_url"], player)
        self.assertEqual(rows["veporn:" + vid]["cdn_status"], "unresolved")
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["updated"], 1)
