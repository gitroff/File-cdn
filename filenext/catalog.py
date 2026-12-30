"""Metadata-only catalog, grouped into bounded JSON chunks in GitHub."""
from __future__ import annotations

import asyncio
import base64
import json
import hashlib
import logging
import re
from collections import defaultdict
from contextlib import aclosing
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit, urljoin

import httpx

from filenext.extractors.veporn import VePornExtractor, is_direct_media_url
from filenext.extractors.base import ExtractionError


log = logging.getLogger(__name__)


class CatalogError(RuntimeError):
    pass


def identity(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"veporn.com", "www.veporn.com"}:
        raise CatalogError("Send a supported video page or collection.")
    match = re.fullmatch(r"/[a-zA-Z0-9][a-zA-Z0-9-]*-(\d+)/?", parsed.path)
    if not match:
        raise CatalogError("Not a supported video page.")
    return str(int(match.group(1)))


def api_identity(entry) -> str:
    if not isinstance(entry, dict):
        raise CatalogError("Invalid API metadata record.")
    raw = entry.get("id")
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise CatalogError("API record has no stable ID.")
    value = str(raw)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise CatalogError("API record ID has an unsupported format.")
    return str(int(value)) if value.isdecimal() else value


def chunk_path(video_id: str) -> str:
    if video_id.isdecimal():
        return f"catalog/videos/veporn/{int(video_id) // 500:06d}.json"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", video_id):
        raise CatalogError("Invalid catalog ID.")
    bucket = hashlib.sha256(video_id.encode()).hexdigest()[0]
    return f"catalog/videos/veporn/hash-{bucket}.json"


def record_sort_key(record):
    value = str(record["video_id"])
    return (0, int(value)) if value.isdecimal() else (1, value)


def labels(url: str) -> dict:
    path = urlsplit(url).path.strip("/").split("/")
    if len(path) >= 2 and path[0] in {"category", "pornstar"}:
        return {"categories" if path[0] == "category" else "models": [path[1]]}
    return {}


def _valid_url(url) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and not parsed.username and not parsed.password


def make_record(media, source_url: str, tags: dict | None = None) -> dict:
    video_id = identity(source_url)
    if identity(media.source_page) != video_id:
        raise CatalogError("Source page ID changed.")
    if not _valid_url(media.thumbnail_url):
        raise CatalogError("No valid thumbnail URL was declared.")
    if not _valid_url(media.download_url) or not urlsplit(media.download_url).path.lower().endswith((".mp4", ".m4v", ".webm", ".mov")):
        raise CatalogError("No directly declared video CDN URL; embedded/ambiguous links are skipped.")
    tags = tags or {}
    if len(media.download_url) > 4096 or len(media.thumbnail_url) > 4096:
        raise CatalogError("Declared URL exceeds catalog length limit.")
    return {
        "id": f"veporn:{video_id}", "video_id": video_id, "title": media.title,
        "source_url": media.source_page, "thumbnail_url": media.thumbnail_url,
        "cdn_url": media.download_url, "duration": media.duration,
        "categories": sorted(set(getattr(media, "categories", ()) or ()) | set(tags.get("categories", []))),
        "models": sorted(set(getattr(media, "models", ()) or ()) | set(tags.get("models", []))),
        "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def api_record(entry: dict, collection_url: str, tags: dict) -> dict:
    """Use declared catalog fields, never synthesize a CDN or probe the media."""
    video_id = api_identity(entry)
    slug = entry.get("slug")
    title = entry.get("title")
    if not isinstance(slug, str) or not slug.strip() or not isinstance(title, str) or not title.strip():
        raise CatalogError("API record is missing its slug or title.")
    # The API's slug may be nonnumeric; the stable record ID is independent.
    source = urljoin(collection_url, "/" + slug.strip("/")) if "://" not in slug else slug
    if not _valid_url(source) or urlsplit(source).hostname not in {"veporn.com", "www.veporn.com"}:
        raise CatalogError("Invalid source page URL.")
    def declared_url(name):
        value = entry.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise CatalogError(f"API record has no usable {name}.")
        value = urljoin(collection_url, value)
        if not _valid_url(value):
            raise CatalogError(f"API record has invalid {name}.")
        return value
    record = {
        "id": f"veporn:{video_id}", "video_id": video_id,
        "title": title.strip(), "slug": slug, "source_url": source,
        "thumbnail_url": declared_url("thumbnailUrl"),
        "declared_url": declared_url("cdnUrl"),
        "cdn_url": None,
        "cdn_status": "unresolved",
        "cdn_kind": None,
        "duration": entry.get("duration"),
        "categories": sorted(set(tags.get("categories", []))),
        "models": sorted(set(tags.get("models", []))),
        "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    for field, key in (
        ("externalId", "external_id"), ("categoryId", "category_id"),
        ("quality", "quality"), ("source", "source"),
        ("createdAt", "created_at"), ("updatedAt", "updated_at"),
        ("views", "views"), ("likes", "likes"), ("dislikes", "dislikes"),
        ("status", "status"),
    ):
        value = entry.get(field)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            record[key] = value
    raw_tags = entry.get("tags")
    if isinstance(raw_tags, list):
        names = [tag if isinstance(tag, str) else (tag.get("name") or tag.get("slug")) if isinstance(tag, dict) else None for tag in raw_tags]
        record["tags"] = sorted({name for name in names if isinstance(name, str) and name})
    return record


def merge_tags(record: dict, tags: dict) -> dict:
    return {**record, **{key: sorted(set(record.get(key, [])) | set(tags.get(key, [])))
                        for key in ("categories", "models")}}


def cdn_kind(url: str) -> str:
    path = urlsplit(url).path.lower()
    return "hls" if path.endswith(".m3u8") else "dash" if path.endswith(".mpd") else "file"


def merge_record(existing: dict, incoming: dict) -> dict:
    """Repair stale player URLs without overwriting a valid CDN during a race."""
    record = merge_tags(existing, incoming)
    if "cdn_status" not in incoming:
        return record
    if is_direct_media_url(existing.get("cdn_url")) and not is_direct_media_url(incoming.get("cdn_url")):
        return record
    for key in ("declared_url", "cdn_url", "cdn_status", "player_url", "cdn_kind"):
        if key in incoming:
            record[key] = incoming[key]
    return record


class GitHubCatalog:
    def __init__(self, token: str, repo: str, branch: str = "main", *, transport=None):
        if not token or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise CatalogError("Set GITHUB_TOKEN and a valid GITHUB_REPO (owner/repo).")
        self.repo = repo
        self.branch = branch
        self.client = httpx.AsyncClient(
            base_url=f"https://api.github.com/repos/{repo}/",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            timeout=httpx.Timeout(30, connect=10), transport=transport,
        )
        self.lock = asyncio.Lock()

    async def close(self):
        await self.client.aclose()

    async def _request(self, method, path, **kwargs):
        try:
            return await self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise CatalogError(f"GitHub request failed ({type(exc).__name__}).") from exc

    async def check(self):
        response = await self._request("GET", "branches/" + quote(self.branch, safe=""))
        if response.status_code != 200:
            raise CatalogError(f"Cannot access GitHub branch (HTTP {response.status_code}).")

    async def read_chunk(self, path: str):
        response = await self._request("GET", "contents/" + path, params={"ref": self.branch})
        if response.status_code == 404:
            return {}, None
        if response.status_code != 200:
            raise CatalogError(f"Cannot read GitHub catalog (HTTP {response.status_code}).")
        try:
            data = response.json()
            if data["encoding"] != "base64":
                raise ValueError("Unsupported content encoding")
            rows = json.loads(base64.b64decode(data["content"]))
            if not isinstance(rows, list) or any(not isinstance(row, dict) or row.get("id") != "veporn:" + str(row.get("video_id")) or chunk_path(str(row["video_id"])) != path for row in rows):
                raise ValueError("Invalid rows")
            indexed = {row["id"]: row for row in rows}
            if len(indexed) != len(rows):
                raise ValueError("Duplicate IDs")
            return indexed, data["sha"]
        except (ValueError, KeyError, TypeError) as exc:
            raise CatalogError("Invalid existing JSON chunk; refusing to overwrite it.") from exc

    async def save_chunk(self, path: str, records: list[dict]) -> tuple[int, int]:
        # Serialize local writes; GitHub blob SHA prevents overwriting remote edits.
        async with self.lock:
            for attempt in range(4):
                rows, sha = await self.read_chunk(path)
                added = updated = 0
                for record in records:
                    rid = record["id"]
                    if chunk_path(record["video_id"]) != path:
                        raise CatalogError("Record does not belong to this chunk.")
                    if rid in rows:
                        merged = merge_record(rows[rid], record)
                        if merged != rows[rid]:
                            rows[rid] = merged
                            updated += 1
                    else:
                        rows[rid] = record
                        added += 1
                if not added and not updated:
                    return 0, 0
                encoded = json.dumps(sorted(rows.values(), key=record_sort_key),
                                     ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
                if len(encoded) > 950_000:
                    raise CatalogError("JSON chunk exceeds the safe GitHub Contents API limit.")
                payload = {"message": f"Catalog: {added} new, {updated} updated • {path.rsplit('/', 1)[-1]}",
                           "content": base64.b64encode(encoded).decode(), "branch": self.branch}
                if sha:
                    payload["sha"] = sha
                response = await self._request("PUT", "contents/" + path, json=payload)
                if response.status_code in {200, 201}:
                    return added, updated
                if response.status_code not in {409, 422} or attempt == 3:
                    raise CatalogError(f"GitHub catalog write failed (HTTP {response.status_code}).")
                await asyncio.sleep(0.25 * (attempt + 1))
        raise CatalogError("Could not save catalog.")


class CatalogIndexer:
    def __init__(self, store: GitHubCatalog, extractor=None):
        self.store = store
        self.extractor = extractor or VePornExtractor()

    async def index_collection(self, url, stats, *, limit=None):
        tags = labels(url)
        seen = set()
        pages = self.extractor.iter_collection_metadata(url)
        async with aclosing(pages):
            async for _, batch in pages:
                stats["pages"] += 1
                groups = defaultdict(list)
                for entry in batch:
                    if limit is not None and len(seen) >= limit:
                        break
                    try:
                        vid = api_identity(entry)
                    except (CatalogError, ValueError):
                        stats["failed"] += 1
                        log.warning("Skipped API entry without a valid stable ID.")
                        continue
                    if vid in seen:
                        continue
                    seen.add(vid)
                    groups[chunk_path(vid)].append((vid, entry))
                stats["discovered"] = len(seen)
                for path, items in groups.items():
                    known, _ = await self.store.read_chunk(path)
                    records = []
                    new_count = 0
                    for vid, entry in items:
                        rid = "veporn:" + vid
                        existing = known.get(rid)
                        if existing is not None:
                            stats["duplicates"] += 1
                            if is_direct_media_url(existing.get("cdn_url")):
                                changed = merge_tags(existing, tags)
                                if changed != existing:
                                    records.append(changed)
                                continue
                        try:
                            record = api_record(entry, url, tags)
                            declared = record["declared_url"]
                            if is_direct_media_url(declared):
                                record.update(cdn_url=declared, cdn_status="direct", player_url=None, cdn_kind=cdn_kind(declared))
                            else:
                                record["player_url"] = declared
                                try:
                                    resolved = await self.extractor.resolve_catalog_cdn(declared, record["source_url"])
                                    if not is_direct_media_url(resolved):
                                        raise ExtractionError("Resolver did not return a direct video file.")
                                    record.update(cdn_url=resolved, cdn_status="resolved", cdn_kind=cdn_kind(resolved))
                                except ExtractionError as exc:
                                    stats["failed"] += 1
                                    stats["cdn_unresolved"] = stats.get("cdn_unresolved", 0) + 1
                                    log.warning("CDN unresolved for API video %s: %s", vid, exc)
                            records.append(record)
                            if existing is None:
                                new_count += 1
                        except (CatalogError, ValueError) as exc:
                            stats["failed"] += 1
                            log.warning("Skipped API video %s: %s", vid, exc)
                    if records:
                        added, updated = await self.store.save_chunk(path, records)
                        stats["saved"] += added
                        stats["updated"] += updated
                        stats["duplicates"] += max(0, new_count - added)
                if limit is not None and len(seen) >= limit:
                    break

    async def index(self, url: str, stats: dict, *, limit: int | None = None):
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"veporn.com", "www.veporn.com"}:
            raise CatalogError("Unsupported source URL.")
        tags = labels(url)
        if self.extractor.is_collection_url(url):
            await self.index_collection(url, stats, limit=limit)
            return
        else:
            identity(url)
            async def one():
                yield 1, [url]
            pages = one()
        seen = set()
        async with aclosing(pages):
            async for _, page in pages:
                stats["pages"] += 1
                groups = defaultdict(list)
                for post in page:
                    try:
                        vid = identity(post)
                    except CatalogError:
                        continue
                    if vid in seen:
                        continue
                    if limit is not None and len(seen) >= limit:
                        break
                    seen.add(vid)
                    groups[chunk_path(vid)].append((vid, post))
                stats["discovered"] = len(seen)
                for path, posts in groups.items():
                    known, _ = await self.store.read_chunk(path)
                    records = []
                    for vid, post in posts:
                        rid = "veporn:" + vid
                        if rid in known:
                            stats["duplicates"] += 1
                            changed = merge_tags(known[rid], tags)
                            if changed != known[rid]:
                                records.append(changed)
                            continue
                        try:
                            # Never request the CDN URL or thumbnail bytes.
                            media = await self.extractor.extract(post, validate_media=False)
                            records.append(make_record(media, post, tags))
                        except (CatalogError, ExtractionError, ValueError, httpx.HTTPError) as exc:
                            stats["failed"] += 1
                            stats["last_error"] = type(exc).__name__
                            reason = re.sub(r"https?://[^\s]+", "[URL]", str(exc))[:180]
                            log.warning("Skipped video ID %s: %s (%s)", vid, reason, type(exc).__name__)
                    if records:
                        added, updated = await self.store.save_chunk(path, records)
                        stats["saved"] += added
                        stats["updated"] += updated
                        # A different process may have saved records since the read.
                        stats["duplicates"] += max(0, sum(r["id"] not in known for r in records) - added)
                if limit is not None and len(seen) >= limit:
                    break
