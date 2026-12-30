"""VePorn adapter. Uses schema.org VideoObject and social image metadata."""
from __future__ import annotations

import json
import logging
import asyncio
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urldefrag, unquote

import httpx

from filenext.extractors.base import BaseExtractor, ExtractionError
from filenext.models import ExtractedMedia

VePornExtractionError = ExtractionError
log = logging.getLogger(__name__)


class _PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []
        self.docs = []
        self.images = {}
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag.lower() == "script" and "ld+json" in attrs.get("type", "").lower():
            self.active = True
            self.parts = []
        elif tag.lower() == "a" and attrs.get("href"):
            self.links.append((attrs.get("href"), attrs.get("rel", ""), attrs.get("class", ""), ""))
        elif tag.lower() == "link" and attrs.get("href"):
            self.links.append((attrs.get("href"), attrs.get("rel", ""), attrs.get("class", ""), ""))
        elif tag.lower() == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            value = attrs.get("content")
            if key in {"og:image", "og:image:url", "twitter:image", "twitter:image:src"} and value:
                self.images.setdefault(key, value)

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self.active:
            self.docs.append("".join(self.parts))
            self.active = False


def _videos(value):
    if isinstance(value, list):
        for item in value:
            yield from _videos(item)
    elif isinstance(value, dict):
        types = value.get("@type", [])
        if isinstance(types, str):
            types = [types]
        if "VideoObject" in types:
            yield value
        if "@graph" in value:
            yield from _videos(value["@graph"])



class _PlayerMetadata(HTMLParser):
    """Collect explicitly declared media sources from an embedded HTML player."""
    def __init__(self):
        super().__init__()
        self.candidates = []
        self.scripts = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        tag = tag.lower()
        if tag in {"video", "source"} and attrs.get("src"):
            self.candidates.append((attrs["src"], attrs.get("type", "")))
        elif tag == "meta" and (attrs.get("property") or "").lower() in {
            "og:video", "og:video:url", "og:video:secure_url"
        } and attrs.get("content"):
            self.candidates.append((attrs["content"], ""))
        elif tag == "script":
            self.in_script = True

    def handle_endtag(self, tag):
        if tag.lower() == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts.append(data)


def is_direct_media_url(url) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and not parsed.username and not parsed.password
                and parsed.path.lower().endswith((".mp4", ".m4v", ".webm", ".mov", ".m3u8", ".mpd")))
    except ValueError:
        return False


def _direct_player_candidates(page_text: str, page_url: str) -> list[str]:
    parser = _PlayerMetadata()
    parser.feed(page_text)
    candidates = list(parser.candidates)
    # Plain, quoted player fields only; never execute player scripts.
    for script in parser.scripts:
        # Some players insert a literal <video><source> fragment using
        # JavaScript .html("...") with escaped attribute quotes.
        # Parse the declared markup without executing the script.
        if re.search(r"<(?:video|source)\b", script, re.I):
            fragment = script.replace(r'\"', '"').replace(r"\'", "'").replace(r"\/", "/")
            fragment_parser = _PlayerMetadata()
            fragment_parser.feed(fragment)
            candidates.extend(fragment_parser.candidates)
        for match in re.finditer(r"""(?:["']?(?:file|src|url|contentUrl|videoUrl|video_url)["']?)\s*[:=]\s*(["'])(.*?)\1""", script, re.I | re.S):
            raw = match.group(2)
            try:
                raw = json.loads('"' + raw + '"')
            except (ValueError, TypeError):
                raw = raw.replace(r"\/", "/")
            candidates.append((raw, ""))
    urls = []
    for candidate, mime in candidates:
        url = urljoin(page_url, unescape(candidate.strip()))
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        if parsed.path.lower().endswith((".mp4", ".m4v", ".webm", ".mov", ".m3u8", ".mpd")) or mime.lower().split(";", 1)[0] in {"video/mp4", "video/webm", "video/quicktime", "application/vnd.apple.mpegurl", "application/dash+xml"}:
            if url not in urls:
                urls.append(url)
    # Prefer the highest explicitly named common resolution, preserve original order otherwise.
    def quality(url):
        match = re.search(r"(?:^|[/_.-])(2160|1440|1080|720|480|360)(?:p)?(?:[./_-]|$)", urlparse(url).path, re.I)
        return int(match.group(1)) if match else 0
    return sorted(urls, key=quality, reverse=True)


def _is_video_path(path: str) -> bool:
    """VePorn video pages use a single slug ending in a numeric post ID."""
    normalized = (path or "").lower().rstrip("/")
    if not normalized or normalized.count("/") != 1:
        return False
    return bool(re.fullmatch(r"/[a-z0-9][a-z0-9-]*-\d+", normalized))


def _entry_video_path(entry, _depth=0):
    """Normalize supported card schemas without accepting external or media URLs."""
    if _depth > 4:
        return None
    if isinstance(entry, str):
        entry = {"url": entry}
    if not isinstance(entry, dict):
        return None
    for key in ("video", "post", "node", "attributes"):
        nested = entry.get(key)
        if isinstance(nested, dict):
            path = _entry_video_path({**entry, **nested, key: None}, _depth + 1)
            if path:
                return path
    for key in ("url", "href", "path", "permalink", "link", "slug"):
        value = entry.get(key)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not value:
            continue
        parsed = urlparse(value)
        if parsed.netloc and parsed.hostname not in {"veporn.com", "www.veporn.com"}:
            continue
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            continue
        path = "/" + parsed.path.strip("/")
        if _is_video_path(path):
            return path
        if key == "slug" and re.fullmatch(r"/[a-zA-Z0-9][a-zA-Z0-9-]*", path):
            raw_id = entry.get("id", entry.get("videoId", entry.get("video_id", entry.get("post_id"))))
            if isinstance(raw_id, (int, str)) and str(raw_id).isdecimal():
                candidate = f"{path}-{raw_id}"
                if _is_video_path(candidate):
                    return candidate
    return None


def _metadata_names(value):
    if not isinstance(value, list):
        value = [value]
    result = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("name")
        if isinstance(item, str) and item.strip():
            result.append(item.strip())
    return tuple(dict.fromkeys(result))


class VePornExtractor(BaseExtractor):
    hosts = ("veporn.com",)

    def __init__(self, *, timeout: float = 25, max_page_bytes: int = 2 * 1024 * 1024,
                 transport: httpx.AsyncBaseTransport | None = None, user_agent: str | None = None):
        self.timeout = timeout
        self.max_page_bytes = max_page_bytes
        self.transport = transport
        self.user_agent = user_agent or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"

    @staticmethod
    def is_collection_url(url: str) -> bool:
        path = urlparse(url).path.lower().rstrip("/")
        return path.startswith("/category/") or path.startswith("/pornstar/")

    async def _fetch_listing(self, client: httpx.AsyncClient, url: str):
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            page = bytearray()
            async for block in response.aiter_bytes():
                if len(page) + len(block) > self.max_page_bytes:
                    raise ExtractionError("VePorn listing page exceeds the configured size limit.")
                page.extend(block)
            final_url = str(response.url)
            encoding = response.encoding or "utf-8"
        page_text = bytes(page).decode(encoding, errors="replace")
        parser = _PageMetadata()
        parser.feed(page_text)
        videos, next_pages = [], []
        for href, rel, css, _ in parser.links:
            absolute, _ = urldefrag(urljoin(final_url, href))
            parsed = urlparse(absolute)
            if parsed.hostname not in {"veporn.com", "www.veporn.com"}:
                continue
            path = parsed.path.rstrip("/")
            looks_like_post = _is_video_path(path)
            if looks_like_post and not path.lower().endswith((".mp4", ".m4v", ".webm", ".mov")):
                videos.append(absolute)
            elif ("next" in rel.lower().split() or "next" in css.lower()
                  or re.search(r"/page/\d+/?$", parsed.path)
                  or "page=" in parsed.query.lower()):
                next_pages.append(absolute)
        # Preserve order while removing duplicate cards and pagination links.
        # VePorn's category and pornstar pages use cursor-based infinite scroll.
        # Their first batch is embedded in the Next.js RSC payload; subsequent
        # batches come from the fetchUrl endpoint with ?cursor=<nextCursor>.
        cursor_info = None
        cursor_match = re.search(r'initialCursor\\":\\"(.*?)\\"', page_text, re.S)
        fetch_match = re.search(r'fetchUrl\\":\\"(.*?)\\"', page_text, re.S)
        if cursor_match and fetch_match:
            cursor, fetch_url = cursor_match.group(1), fetch_match.group(1)
            try:
                fetch_url = json.loads('"' + fetch_url + '"')
                api_url = urljoin(final_url, fetch_url)
                if urlparse(api_url).hostname in {"veporn.com", "www.veporn.com"}:
                    cursor_info = (api_url, cursor)
            except (ValueError, TypeError):
                cursor_info = None
        # Server-rendered cards may appear in plain or escaped RSC JSON.
        decoded = re.sub(r'\\+"', '"', page_text)
        for match in re.finditer(r'"slug"\s*:\s*"([^"]+)"', decoded):
            path = _entry_video_path({"slug": match.group(1)})
            if path:
                videos.append(urljoin(final_url, path))
        videos = list(dict.fromkeys(videos))
        next_pages = list(dict.fromkeys(next_pages))
        return videos, next_pages, cursor_info

    async def list_video_urls(self, url: str) -> list[str]:
        """Read only the supplied feed page; /videos has no pagination."""
        if url.rstrip("/") != "https://veporn.com/videos":
            raise ExtractionError("Unsupported random-video feed URL.")
        headers = {"User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml"}
        async with httpx.AsyncClient(headers=headers, follow_redirects=True,
            timeout=httpx.Timeout(self.timeout, connect=8), transport=self.transport) as client:
            videos, _next_pages, _cursor_info = await self._fetch_listing(client, url)
        return videos

    async def resolve_catalog_cdn(self, declared_url: str, source_page: str) -> str:
        """Resolve explicitly declared player sources without reading any media body."""
        if is_direct_media_url(declared_url):
            return declared_url
        # This provider is a player document, never a CDN file by itself.
        player_hosts = {"mydaddy.cc", "www.mydaddy.cc", "veporn.com", "www.veporn.com"}
        current = declared_url
        seen = set()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=8),
                follow_redirects=False, transport=self.transport, trust_env=False,
                headers={"User-Agent": self.user_agent}) as client:
                for _ in range(4):
                    if is_direct_media_url(current):
                        return current
                    parsed = urlparse(current)
                    if (parsed.scheme != "https" or parsed.hostname not in player_hosts
                        or parsed.username or parsed.password or parsed.port not in {None, 443}):
                        raise ExtractionError("Unsupported embedded player host or URL.")
                    if current in seen:
                        raise ExtractionError("Embedded player redirect loop.")
                    seen.add(current)
                    # Fetch only the public player HTML; never request a media candidate.
                    async with client.stream("GET", current, headers={
                        "Accept": "text/html,application/xhtml+xml", "Referer": source_page,
                    }) as response:
                        if response.is_redirect:
                            location = response.headers.get("location")
                            if not location:
                                raise ExtractionError("Player redirect has no destination.")
                            current = urljoin(current, location)
                            continue
                        response.raise_for_status()
                        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if content_type not in {"text/html", "application/xhtml+xml"}:
                            raise ExtractionError("Player response is not HTML; body was not read.")
                        body = bytearray()
                        async for block in response.aiter_bytes():
                            if len(body) + len(block) > self.max_page_bytes:
                                raise ExtractionError("Player HTML exceeds the configured size limit.")
                            body.extend(block)
                        html = bytes(body).decode(response.encoding or "utf-8", errors="replace")
                    candidates = _direct_player_candidates(html, current)
                    direct = next((candidate for candidate in candidates if is_direct_media_url(candidate)), None)
                    if direct:
                        return direct
                    raise ExtractionError("Player HTML does not declare a direct media URL.")
                raise ExtractionError("Player redirect limit exceeded.")
        except (httpx.HTTPError, ValueError) as exc:
            raise ExtractionError(f"Embedded player request failed ({type(exc).__name__}).") from exc

    async def iter_collection_metadata(self, url: str):
        """Read the collection API from its first batch; yield raw metadata only."""
        parsed = urlparse(url)
        parts = parsed.path.strip("/").split("/")
        if parsed.hostname not in {"veporn.com", "www.veporn.com"} or len(parts) != 2 or parts[0] not in {"pornstar", "category"}:
            raise ExtractionError("Invalid model or category URL.")
        headers = {"User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml"}
        async with httpx.AsyncClient(headers=headers, follow_redirects=True,
            timeout=httpx.Timeout(self.timeout, connect=8), transport=self.transport) as client:
            try:
                _, _, cursor_info = await self._fetch_listing(client, url)
            except httpx.HTTPError as exc:
                raise ExtractionError("Could not read collection listing.") from exc
            # The cursor in HTML points to the batch AFTER the initial cards.
            # Restart the API without a cursor to include the initial batch.
            if cursor_info:
                endpoint = httpx.URL(cursor_info[0]).copy_remove_param("cursor")
            else:
                endpoint = httpx.URL(urljoin(url, "/api/videos")).copy_merge_params({parts[0]: unquote(parts[1])})
            if endpoint.host not in {"veporn.com", "www.veporn.com"}:
                raise ExtractionError("Unexpected collection API host.")
            cursor = None
            seen = set()
            batch_number = 0
            while True:
                request_url = endpoint if cursor is None else endpoint.copy_merge_params({"cursor": cursor})
                if str(request_url) in seen:
                    raise ExtractionError("Collection API repeated a cursor; scan incomplete.")
                seen.add(str(request_url))
                try:
                    async with client.stream("GET", request_url, headers={
                        "Referer": url, "Accept": "application/json",
                    }) as response:
                        response.raise_for_status()
                        body = bytearray()
                        async for block in response.aiter_bytes():
                            if len(body) + len(block) > self.max_page_bytes:
                                raise ExtractionError("Collection API response exceeds size limit.")
                            body.extend(block)
                    payload = json.loads(body)
                    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                        raise ValueError("Invalid API response")
                    batch = payload["data"]
                    if not isinstance(payload.get("hasMore"), bool):
                        raise ValueError("Missing hasMore indicator")
                except (httpx.HTTPError, ValueError) as exc:
                    raise ExtractionError(f"Collection API failed after {batch_number} batches ({type(exc).__name__}).") from exc
                batch_number += 1
                log.info("Collection API batch %s: %s metadata records", batch_number, len(batch))
                yield batch_number, batch
                if not payload["hasMore"]:
                    return
                cursor = payload.get("nextCursor")
                if not isinstance(cursor, str) or not cursor:
                    raise ExtractionError("Collection API reports more results without a valid cursor.")

    async def iter_collection_pages(self, url: str):
        """Yield listing pages while a bounded producer scans later pages in background."""
        if not self.is_collection_url(url) or not self.matches(url):
            raise ExtractionError("URL is not a supported VePorn category or pornstar page.")
        headers = {"User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml"}
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        sentinel = object()

        async def produce():
            seen_pages, seen_videos, seen_cursors = set(), set(), set()
            pending = [url]
            page_number = 0
            try:
                async with httpx.AsyncClient(headers=headers, follow_redirects=True,
                    timeout=httpx.Timeout(self.timeout, connect=8), transport=self.transport) as client:
                    while pending:
                        page_url = pending.pop(0)
                        if page_url in seen_pages:
                            continue
                        seen_pages.add(page_url)
                        try:
                            videos, next_pages, cursor_info = await self._fetch_listing(client, page_url)
                        except httpx.HTTPError as exc:
                            raise ExtractionError(f"Collection listing failed after {page_number} pages.") from exc
                        fresh = [item for item in videos if item not in seen_videos]
                        seen_videos.update(fresh)
                        page_number += 1
                        log.info("Collection batch %s: %s listing links, %s new", page_number, len(videos), len(fresh))
                        await queue.put((page_number, fresh))
                        if cursor_info:
                            api_url, cursor = cursor_info
                            while cursor:
                                if not isinstance(cursor, str):
                                    raise ExtractionError("Collection returned an invalid pagination cursor.")
                                request_url = httpx.URL(api_url).copy_merge_params({"cursor": cursor})
                                if str(request_url) in seen_cursors:
                                    raise ExtractionError("Collection pagination repeated a cursor; scan incomplete.")
                                seen_cursors.add(str(request_url))
                                try:
                                    async with client.stream("GET", request_url, headers={
                                        "Referer": page_url, "Accept": "application/json",
                                    }) as response:
                                        response.raise_for_status()
                                        body = bytearray()
                                        async for block in response.aiter_bytes():
                                            if len(body) + len(block) > self.max_page_bytes:
                                                raise ExtractionError("Collection API page exceeds the configured size limit.")
                                            body.extend(block)
                                    payload = json.loads(body)
                                    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                                        raise ValueError("Invalid collection payload")
                                    batch = payload["data"]
                                except (httpx.HTTPError, ValueError) as exc:
                                    raise ExtractionError(f"Collection API failed after {page_number} pages.") from exc
                                fresh_api = []
                                recognized = 0
                                unknown_keys = set()
                                for entry in batch:
                                    path = _entry_video_path(entry)
                                    if not path:
                                        if isinstance(entry, dict):
                                            unknown_keys.update(str(key)[:40] for key in entry)
                                        continue
                                    recognized += 1
                                    video_url = urljoin(page_url, path)
                                    if video_url not in seen_videos:
                                        fresh_api.append(video_url)
                                fresh_api = list(dict.fromkeys(fresh_api))
                                seen_videos.update(fresh_api)
                                page_number += 1
                                log.info("Collection batch %s: %s API entries, %s recognized, %s new",
                                         page_number, len(batch), recognized, len(fresh_api))
                                if recognized < len(batch):
                                    log.warning("Unrecognized entries: %s; field names: %s",
                                                len(batch) - recognized, ", ".join(sorted(unknown_keys)[:20]))
                                await queue.put((page_number, fresh_api))
                                if not payload.get("hasMore"):
                                    break
                                cursor = payload.get("nextCursor")
                                if not cursor:
                                    raise ExtractionError("Collection reports more pages but provides no next cursor.")
                        for next_url in next_pages:
                            if next_url not in seen_pages and next_url not in pending:
                                pending.append(next_url)
            except Exception as exc:
                await queue.put(exc)
            finally:
                if not asyncio.current_task().cancelling():
                    await queue.put(sentinel)

        task = asyncio.create_task(produce())
        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _resolve_media(self, client: httpx.AsyncClient, media_url: str, page_url: str):
        """Resolve a contentUrl that may point to an ordinary embedded player."""
        try:
            async with client.stream("GET", media_url, headers={
                "Range": "bytes=0-0", "Referer": page_url, "Accept": "video/*, application/octet-stream, */*"
            }) as probe:
                if probe.status_code not in {200, 206}:
                    raise ExtractionError(f"Media validation failed: HTTP {probe.status_code}.")
                content_type = probe.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                final_url = str(probe.url)
            if content_type not in {"text/html", "application/xhtml+xml"}:
                return final_url, page_url
            if urlparse(final_url).path.lower().endswith((".mp4", ".m4v", ".webm", ".mov")):
                raise ExtractionError("The direct media URL returned an HTML error page.")
            # A Range request may only return one byte of HTML. Fetch the complete
            # bounded player document, retaining the original page as referer.
            async with client.stream("GET", final_url, headers={
                "Referer": page_url, "Accept": "text/html,application/xhtml+xml"
            }) as player:
                player.raise_for_status()
                player_url = str(player.url)
                body = bytearray()
                async for block in player.aiter_bytes():
                    if len(body) + len(block) > self.max_page_bytes:
                        raise ExtractionError("Embedded player page exceeds the configured size limit.")
                    body.extend(block)
                html = bytes(body).decode(player.encoding or "utf-8", errors="replace")
            candidates = _direct_player_candidates(html, player_url)
            if not candidates:
                raise ExtractionError("Embedded player did not expose a direct MP4/WebM video URL in its HTML.")
            for candidate in candidates[:8]:
                try:
                    async with client.stream("GET", candidate, headers={
                        "Range": "bytes=0-0", "Referer": player_url, "Accept": "video/*, application/octet-stream, */*"
                    }) as probe:
                        mime = probe.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if probe.status_code in {200, 206} and (not mime or mime.startswith("video/") or mime in {"application/octet-stream", "binary/octet-stream"}):
                            return str(probe.url), player_url
                except httpx.HTTPError:
                    continue
            raise ExtractionError("Embedded player exposed video links, but none returned a valid media response.")
        except httpx.HTTPError as exc:
            raise ExtractionError(f"Could not resolve media URL: {exc}") from exc

    async def extract(self, url: str, *, validate_media: bool = True) -> ExtractedMedia:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or not self.matches(url):
            raise ExtractionError("URL is not a valid VePorn URL.")
        if parsed.path.lower().endswith(".mp4"):
            return ExtractedMedia(parsed.path.rsplit("/", 1)[-1], url, url, is_direct=True)

        headers = {"User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml"}
        async with httpx.AsyncClient(headers=headers, follow_redirects=True,
            timeout=httpx.Timeout(self.timeout, connect=8), transport=self.transport) as client:
            try:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    if not validate_media:
                        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                        if content_type and content_type not in {"text/html", "application/xhtml+xml"}:
                            raise ExtractionError("Expected an HTML metadata page.")
                    page = bytearray()
                    async for block in response.aiter_bytes():
                        if len(page) + len(block) > self.max_page_bytes:
                            raise ExtractionError("VePorn page exceeds the configured size limit.")
                        page.extend(block)
                    page_url = str(response.url)
                    encoding = response.encoding or "utf-8"
            except ExtractionError:
                raise
            except httpx.HTTPError as exc:
                raise ExtractionError(f"Could not fetch VePorn page: {exc}") from exc

            html = bytes(page).decode(encoding, errors="replace")
            parser = _PageMetadata()
            parser.feed(html)
            video = None
            fallback_video = None
            for doc in parser.docs:
                try:
                    data = json.loads(doc)
                except (ValueError, TypeError):
                    continue
                for candidate in _videos(data):
                    if fallback_video is None:
                        fallback_video = candidate
                    if candidate.get("contentUrl"):
                        video = candidate
                        break
                if video:
                    break
            if not validate_media:
                video = video or fallback_video
                candidates = _direct_player_candidates(html, page_url)
                if video and video.get("contentUrl"):
                    declared = urljoin(page_url, str(video["contentUrl"]))
                    if urlparse(declared).path.lower().endswith((".mp4", ".m4v", ".webm", ".mov")):
                        candidates.insert(0, declared)
                if not candidates:
                    raise ExtractionError("No direct media URL declared in the metadata page.")
                media_url = candidates[0]
                video = video or {}
            else:
                if not video:
                    raise ExtractionError("No VideoObject with contentUrl found.")
                media_url = urljoin(page_url, str(video["contentUrl"]))
            if urlparse(media_url).scheme not in {"http", "https"}:
                raise ExtractionError("Extracted media URL is not HTTP(S).")
            download_referer = page_url
            if validate_media:
                media_url, download_referer = await self._resolve_media(client, media_url, page_url)

            thumb = video.get("thumbnailUrl")
            # VideoObject may expose multiple thumbnail sizes or ImageObject entries.
            # Prefer the largest declared dimensions instead of blindly taking item 0.
            candidates = thumb if isinstance(thumb, list) else ([thumb] if thumb else [])
            normalized = []
            for candidate in candidates:
                if isinstance(candidate, dict):
                    candidate_url = candidate.get("url") or candidate.get("contentUrl")
                    width = candidate.get("width") or 0
                    height = candidate.get("height") or 0
                    try:
                        resolution = int(width) * int(height)
                    except (TypeError, ValueError):
                        resolution = 0
                else:
                    candidate_url, resolution = candidate, 0
                if candidate_url:
                    normalized.append((resolution, str(candidate_url)))
            normalized.sort(key=lambda item: item[0], reverse=True)
            thumb = normalized[0][1] if normalized else None
            if not thumb:
                thumb = (parser.images.get("og:image") or parser.images.get("og:image:url")
                         or parser.images.get("twitter:image") or parser.images.get("twitter:image:src"))
            thumbnail_url = urljoin(page_url, str(thumb)) if thumb else None
            return ExtractedMedia(
                str(video.get("name") or parsed.path.rsplit("/", 1)[-1]),
                media_url,
                page_url,
                video.get("duration"),
                thumbnail_url,
                False,
                download_referer=download_referer,
                download_user_agent=self.user_agent,
                categories=_metadata_names(video.get("genre")) + _metadata_names(video.get("category")),
                models=_metadata_names(video.get("actor")),
            )
