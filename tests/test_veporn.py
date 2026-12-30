import unittest

import httpx

from filenext.extractors.veporn import (
    VePornExtractionError,
    VePornExtractor,
)


PAGE_URL = "https://veporn.com/intense-movie-night-129180"
MEDIA_URL = "https://cdn.veporn.com/videos/hqporner/intense-movie-night-129180.mp4"
HTML = """
<html><head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "VideoObject",
  "name": "intense movie night",
  "duration": "PT22M1S",
  "thumbnailUrl": "/uploads/thumbnails/sample.jpg",
  "contentUrl": "https://cdn.veporn.com/videos/hqporner/intense-movie-night-129180.mp4"
}
</script></head><body></body></html>
"""


class VePornExtractorTests(unittest.IsolatedAsyncioTestCase):
    async def test_extracts_jsonld_and_validates_with_range(self):
        seen = []

        async def handler(request):
            seen.append((request.method, request.url.host, request.headers))
            if request.url.host == "veporn.com":
                return httpx.Response(200, text=HTML, headers={"content-type": "text/html; charset=utf-8"}, request=request)
            return httpx.Response(
                206,
                headers={
                    "content-type": "video/mp4",
                    "content-range": "bytes 0-0/292838341",
                },
                content=b"x",
                request=request,
            )

        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        result = await extractor.extract(PAGE_URL)

        self.assertEqual(result.title, "intense movie night")
        self.assertEqual(result.download_url, MEDIA_URL)
        self.assertEqual(result.duration, "PT22M1S")
        self.assertEqual(
            result.thumbnail_url,
            "https://veporn.com/uploads/thumbnails/sample.jpg",
        )
        self.assertFalse(result.is_direct)
        self.assertEqual(seen[1][2]["range"], "bytes=0-0")
        self.assertEqual(seen[1][2]["referer"], PAGE_URL)

    async def test_direct_mp4_bypasses_network(self):
        async def fail_if_called(request):
            raise AssertionError("direct MP4 must not trigger a page request")

        extractor = VePornExtractor(transport=httpx.MockTransport(fail_if_called))
        result = await extractor.extract(MEDIA_URL)

        self.assertTrue(result.is_direct)
        self.assertEqual(result.download_url, MEDIA_URL)

    async def test_rejects_other_hosts(self):
        extractor = VePornExtractor()
        with self.assertRaises(VePornExtractionError):
            await extractor.extract("https://example.com/video.mp4")

    async def test_supports_graph_wrapped_video_object(self):
        html = """
        <script type="application/ld+json">
        {"@graph":[{"@type":"VideoObject","name":"Graph video",
        "contentUrl":"https://cdn.veporn.com/video.mp4"}]}
        </script>
        """
        async def handler(request):
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"}, request=request)

        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        result = await extractor.extract(PAGE_URL, validate_media=False)
        self.assertEqual(result.title, "Graph video")
        self.assertEqual(result.download_url, "https://cdn.veporn.com/video.mp4")


    async def test_collection_yields_first_page_then_discovers_later_pages(self):
        page_one = """
        <a class="video-title" href="/first-scene-101">First</a>
        <a href="/category/babe/page/2" class="next page-numbers" rel="next">Next</a>
        """
        page_two = """
        <a class="video-title" href="/second-scene-102">Second</a>
        """
        async def handler(request):
            body = page_one if request.url.path == "/category/babe" else page_two
            return httpx.Response(200, text=body, headers={"content-type": "text/html; charset=utf-8"}, request=request)

        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        pages = []
        async for page_number, urls in extractor.iter_collection_pages("https://veporn.com/category/babe"):
            pages.append((page_number, urls))

        self.assertEqual(pages, [
            (1, ["https://veporn.com/first-scene-101"]),
            (2, ["https://veporn.com/second-scene-102"]),
        ])

    async def test_cursor_pagination_preserves_collection_filters(self):
        from urllib.parse import parse_qs

        cases = [
            ("https://veporn.com/category/asian", "category", "asian"),
            ("https://veporn.com/pornstar/lucy-mochi", "pornstar", "lucy-mochi"),
        ]
        for page_url, filter_name, filter_value in cases:
            with self.subTest(page_url=page_url):
                api_url = f"https://veporn.com/api/videos?{filter_name}={filter_value}&sort=newest"
                requests = []

                async def handler(request):
                    requests.append(request.url)
                    cursor = parse_qs(request.url.query.decode()).get("cursor", [None])[0]
                    if cursor == "cursor-one":
                        return httpx.Response(
                            200,
                            json={"data": [], "nextCursor": "cursor-two", "hasMore": True},
                            request=request,
                        )
                    if cursor == "cursor-two":
                        return httpx.Response(
                            200,
                            json={"data": [{"slug": "filtered-scene-123"}],
                                  "nextCursor": None, "hasMore": False},
                            request=request,
                        )
                    raise AssertionError(f"Unexpected cursor request: {request.url}")

                extractor = VePornExtractor(transport=httpx.MockTransport(handler))

                async def fake_listing(client, url):
                    return [], [], (api_url, "cursor-one")

                extractor._fetch_listing = fake_listing
                pages = [
                    item async for item in extractor.iter_collection_pages(page_url)
                ]

                self.assertEqual(len(requests), 2)
                for request_url in requests:
                    query = parse_qs(request_url.query.decode())
                    self.assertEqual(query.get(filter_name), [filter_value])
                    self.assertEqual(query.get("sort"), ["newest"])
                self.assertEqual(
                    pages[-1][1],
                    ["https://veporn.com/filtered-scene-123"],
                )

    async def test_random_feed_ignores_category_and_non_video_links(self):
        html = """
        <a class="video-card" href="/ebony">Category</a>
        <a class="post" href="/russian">Tag</a>
        <a class="video-title" href="/young-and-fearless-129179">Real video</a>
        <a href="/category/babe">Category page</a>
        <a href="/page/2">Pagination</a>
        """

        async def handler(request):
            return httpx.Response(
                200, text=html,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )

        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        videos = await extractor.list_video_urls("https://veporn.com/videos")
        self.assertEqual(videos, ["https://veporn.com/young-and-fearless-129179"])

    async def test_page_size_is_bounded(self):
        async def handler(request):
            return httpx.Response(200, text=HTML, headers={"content-type": "text/html; charset=utf-8"}, request=request)

        extractor = VePornExtractor(
            max_page_bytes=32,
            transport=httpx.MockTransport(handler),
        )
        with self.assertRaisesRegex(VePornExtractionError, "exceeds"):
            await extractor.extract(PAGE_URL, validate_media=False)

    async def test_resolves_embedded_player_to_direct_cdn_with_referer(self):
        player = "https://player.example/video/123/"
        low = "https://cdn.example/pubs/123/480.mp4"
        high = "https://cdn.example/pubs/123/1080.mp4"
        initial = HTML.replace(MEDIA_URL, player)
        requests = []
        async def handler(request):
            requests.append(request)
            if str(request.url) == PAGE_URL:
                return httpx.Response(200, text=initial, headers={"content-type": "text/html"})
            if str(request.url) == player:
                self.assertEqual(request.headers["referer"], PAGE_URL)
                if "range" in request.headers:
                    return httpx.Response(206, content=b"<", headers={"content-type": "text/html"})
                return httpx.Response(200, text=f'<video><source src="{low}" type="video/mp4"></video><script>var sources = [{{file: "{high}"}}];</script>', headers={"content-type": "text/html"})
            if str(request.url) == high:
                self.assertEqual(request.headers["referer"], player)
                return httpx.Response(206, content=b"x", headers={"content-type": "video/mp4"})
            raise AssertionError(f"Unexpected request: {request.url}")
        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        result = await extractor.extract(PAGE_URL)
        self.assertEqual(result.download_url, high)
        self.assertEqual(result.download_referer, player)
        self.assertEqual(result.source_page, PAGE_URL)
        self.assertEqual(result.duration, "PT22M1S")
        self.assertEqual(result.thumbnail_url, "https://veporn.com/uploads/thumbnails/sample.jpg")
        self.assertEqual(result.download_user_agent, extractor.user_agent)

    async def test_embedded_player_tries_next_candidate_if_cdn_returns_html(self):
        player = "https://player.example/video/123/"
        high = "https://cdn.example/1080.mp4"
        low = "https://cdn.example/720.mp4"
        async def handler(request):
            if str(request.url) == PAGE_URL:
                return httpx.Response(200, text=HTML.replace(MEDIA_URL, player))
            if str(request.url) == player:
                return httpx.Response(200, text=f'<video><source src="{high}"><source src="{low}"></video>', headers={"content-type": "text/html"})
            if str(request.url) == high:
                return httpx.Response(200, text="Error", headers={"content-type": "text/html"})
            if str(request.url) == low:
                return httpx.Response(206, content=b"x", headers={"content-type": "application/octet-stream"})
            raise AssertionError(request.url)
        result = await VePornExtractor(transport=httpx.MockTransport(handler)).extract(PAGE_URL)
        self.assertEqual(result.download_url, low)

    async def test_embedded_player_without_source_fails_clearly(self):
        player = "https://player.example/video/123/"
        async def handler(request):
            if str(request.url) == PAGE_URL:
                return httpx.Response(200, text=HTML.replace(MEDIA_URL, player))
            return httpx.Response(200, text="<html>No video source</html>", headers={"content-type": "text/html"})
        with self.assertRaisesRegex(VePornExtractionError, "did not expose"):
            await VePornExtractor(transport=httpx.MockTransport(handler)).extract(PAGE_URL)


    async def test_resolves_escaped_player_video_markup(self):
        player = "https://player.example/video/123/"
        high = "https://cdn.example/pubs/123/1080.mp4"
        html = r'<script>$("#jw").html("<video><source src=\"//cdn.example/pubs/123/360.mp4\" type=\"video/mp4\"/><source src=\"//cdn.example/pubs/123/1080.mp4\" type=\"video/mp4\"/></video>");</script>'
        async def handler(request):
            if str(request.url) == PAGE_URL:
                return httpx.Response(200, text=HTML.replace(MEDIA_URL, player))
            if str(request.url) == player:
                return httpx.Response(200, text=html, headers={"content-type": "text/html"})
            if str(request.url) == high:
                self.assertEqual(request.headers["referer"], player)
                return httpx.Response(206, content=b"x", headers={"content-type": "video/mp4"})
            raise AssertionError(f"Unexpected request {request.url}")
        result = await VePornExtractor(transport=httpx.MockTransport(handler)).extract(PAGE_URL)
        self.assertEqual(result.download_url, high)
        self.assertEqual(result.download_referer, player)


if __name__ == "__main__":
    unittest.main()

class UnlimitedCollectionTests(unittest.IsolatedAsyncioTestCase):
    def extractor(self, handler):
        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        async def fake_listing(client, url):
            return [], [], ("https://veporn.com/api/videos?pornstar=example", "1")
        extractor._fetch_listing = fake_listing
        return extractor

    async def test_model_scan_exceeds_old_page_limit(self):
        async def handler(request):
            cursor = int(request.url.params["cursor"])
            return httpx.Response(200, json={
                "data": [{"slug": f"example-video-{1000 + cursor}"}],
                "hasMore": cursor < 105,
                "nextCursor": str(cursor + 1) if cursor < 105 else None,
            })
        extractor = self.extractor(handler)
        pages = [page async for page in extractor.iter_collection_pages("https://veporn.com/pornstar/example")]
        self.assertEqual(len(pages), 106)
        self.assertEqual(pages[-1][1], ["https://veporn.com/example-video-1105"])

    async def test_repeated_cursor_is_reported_as_incomplete(self):
        async def handler(request):
            return httpx.Response(200, json={"data": [], "hasMore": True, "nextCursor": "1"})
        extractor = self.extractor(handler)
        with self.assertRaisesRegex(VePornExtractionError, "repeated"):
            async for _ in extractor.iter_collection_pages("https://veporn.com/pornstar/example"):
                pass

    async def test_later_api_failure_is_not_success(self):
        async def handler(request):
            return httpx.Response(503)
        extractor = self.extractor(handler)
        with self.assertRaisesRegex(VePornExtractionError, "failed after 1 pages"):
            async for _ in extractor.iter_collection_pages("https://veporn.com/pornstar/example"):
                pass

    async def test_cursor_cards_use_multiple_schema_shapes(self):
        async def handler(request):
            return httpx.Response(200, json={"data": [
                {"slug": "first-example", "id": 1201},
                {"href": "/second-example-1202"},
                {"video": {"slug": "third-example-1203"}},
                {"url": "https://external.example/fourth-example-1204"},
            ], "hasMore": False})
        extractor = self.extractor(handler)
        pages = [p async for p in extractor.iter_collection_pages("https://veporn.com/pornstar/example")]
        self.assertEqual(pages[-1][1], [
            "https://veporn.com/first-example-1201",
            "https://veporn.com/second-example-1202",
            "https://veporn.com/third-example-1203",
        ])

    async def test_same_page_source_fallback_no_media_probe(self):
        html = HTML.replace(MEDIA_URL, "https://example.test/player")
        html += '<video><source src="https://cdn.example.test/sample.mp4" type="video/mp4"></video>'
        calls = []
        async def handler(request):
            calls.append(str(request.url))
            self.assertEqual(str(request.url), PAGE_URL)
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        media = await extractor.extract(PAGE_URL, validate_media=False)
        self.assertEqual(media.download_url, "https://cdn.example.test/sample.mp4")
        self.assertEqual(calls, [PAGE_URL])

    async def test_initial_escaped_slug_is_discovered(self):
        html = r'<script>self.__next_f.push([1,"{\"slug\":\"sample-12345\"}"])</script>'
        async def handler(request):
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        pages = [p async for p in extractor.iter_collection_pages("https://veporn.com/pornstar/example")]
        self.assertEqual(pages[0][1], ["https://veporn.com/sample-12345"])

    async def test_resolver_never_reads_non_html_response_body(self):
        class ForbiddenBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise AssertionError("A media body must never be consumed.")
                yield b""
        async def handler(request):
            self.assertEqual(str(request.url), "https://mydaddy.cc/video/demo/")
            return httpx.Response(200, stream=ForbiddenBody(), headers={"content-type": "video/mp4"})
        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        with self.assertRaisesRegex(VePornExtractionError, "body was not read"):
            await extractor.resolve_catalog_cdn("https://mydaddy.cc/video/demo/", PAGE_URL)

    async def test_resolver_does_not_follow_redirect_to_media(self):
        target = "https://cdn.example.test/sample.mp4"
        calls = []
        async def handler(request):
            calls.append(str(request.url))
            self.assertEqual(str(request.url), "https://mydaddy.cc/video/demo/")
            return httpx.Response(302, headers={"location": target})
        extractor = VePornExtractor(transport=httpx.MockTransport(handler))
        self.assertEqual(await extractor.resolve_catalog_cdn("https://mydaddy.cc/video/demo/", PAGE_URL), target)
        self.assertEqual(len(calls), 1)
