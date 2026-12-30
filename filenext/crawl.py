"""Run the metadata catalog indexer without Telegram (CLI / GitHub Actions)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path

from filenext.catalog import CatalogError, CatalogIndexer, GitHubCatalog
from filenext.extractors.base import ExtractionError


def nonnegative(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Limit must be a nonnegative integer.") from exc
    if count < 0:
        raise argparse.ArgumentTypeError("Limit must be a nonnegative integer.")
    return count


def parser():
    p = argparse.ArgumentParser(description="Index metadata and save JSON chunks to GitHub.")
    p.add_argument("url", help="Supported video, model, or category URL")
    p.add_argument("--limit", type=nonnegative, default=0, help="Max unique videos (0 = all)")
    return p


def counters():
    return dict(pages=0, discovered=0, saved=0, duplicates=0, updated=0, failed=0)


def progress(stats: dict) -> str:
    return (
        f"Batches: {stats['pages']} | Discovered: {stats['discovered']} | "
        f"Saved: {stats['saved']} | Duplicates: {stats['duplicates']} | "
        f"Tags updated: {stats['updated']} | Failed: {stats['failed']}"
    )


def summary(stats: dict, status: str):
    print(f"{status}: {progress(stats)}", flush=True)
    target = os.getenv("GITHUB_STEP_SUMMARY")
    if target:
        with Path(target).open("a", encoding="utf-8") as out:
            out.write(f"## Metadata crawl — {status}\n\n")
            out.write("| Metric | Count |\n|---|---:|\n")
            for label, key in [
                ("Batches scanned", "pages"), ("Unique videos discovered", "discovered"),
                ("New records saved", "saved"), ("Duplicates skipped", "duplicates"),
                ("Existing tags updated", "updated"), ("Skipped / failed", "failed"),
            ]:
                out.write(f"| {label} | {stats[key]} |\n")
            out.write("\nMedia files were not downloaded. Committed chunks remain saved.\n")


async def run_index(url: str, limit: int, store: GitHubCatalog, *, indexer=None) -> int:
    stats = counters()
    indexer = indexer or CatalogIndexer(store)
    status = "Incomplete"
    code = 1

    async def report():
        while True:
            await asyncio.sleep(10)
            print(progress(stats), flush=True)

    task = asyncio.create_task(report())
    try:
        await store.check()
        print("GitHub catalog connected. Starting metadata-only crawl.", flush=True)
        await indexer.index(url, stats, limit=limit or None)
        if not stats["discovered"]:
            status = "No videos discovered"
        elif stats["failed"]:
            status = "Completed with skipped or failed records"
        else:
            status, code = "Complete", 0
    except (CatalogError, ExtractionError) as exc:
        print(f"Indexing error: {exc}", flush=True)
    except Exception as exc:
        print(f"Unexpected indexing error: {type(exc).__name__}", flush=True)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await store.close()
        summary(stats, status)
    return code


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    args = parser().parse_args(argv)
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        print("Missing GITHUB_TOKEN. In GitHub Actions, add the DB_TOKEN repository secret.")
        return 2
    try:
        store = GitHubCatalog(token, os.getenv("GITHUB_REPO", "gitroff/Porndb"),
                              os.getenv("GITHUB_BRANCH", "main"))
    except CatalogError as exc:
        print(str(exc))
        return 2
    return asyncio.run(run_index(args.url, args.limit, store))


if __name__ == "__main__":
    raise SystemExit(main())
