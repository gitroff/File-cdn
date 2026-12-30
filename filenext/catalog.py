"""Metadata-only catalog, grouped into bounded JSON chunks in GitHub."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections import defaultdict
from contextlib import aclosing
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import httpx

from filenext.extractors.veporn import VePornExtractor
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


def chunk_path(video_id: str) -> str:
    return f"catalog/videos/veporn/{int(video_id) // 500:06d}.json"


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


def merge_tags(record: dict, tags: dict) -> dict:
    return {**record, **{key: sorted(set(record.get(key, [])) | set(tags.get(key, [])))
                        for key in ("categories", "models")}}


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
                        merged = merge_tags(rows[rid], record)
                        if merged != rows[rid]:
                            rows[rid] = merged
                            updated += 1
                    else:
                        rows[rid] = record
                        added += 1
                if not added and not updated:
                    return 0, 0
                encoded = json.dumps(sorted(rows.values(), key=lambda r: int(r["video_id"])),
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

    async def index(self, url: str, stats: dict, *, limit: int | None = None):
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"veporn.com", "www.veporn.com"}:
            raise CatalogError("Unsupported source URL.")
        tags = labels(url)
        if self.extractor.is_collection_url(url):
            pages = self.extractor.iter_collection_pages(url)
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
