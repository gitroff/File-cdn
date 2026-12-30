# File-CDN — metadata indexer

Telegram-controlled metadata extraction and GitHub JSON storage. Send a supported
video page or collection URL. The bot reads page metadata and stores the title,
duration, thumbnail URL, direct video CDN URL, source URL, ID, category/model tags
(where declared or discovered from a collection), and extraction date.
No videos or thumbnail images are downloaded, uploaded, or stored.

## Run

Python 3.11+. Install with `pip install -r requirements.txt`.

Configure environment variables in your host's secret manager:
- `TELEGRAM_BOT_TOKEN`: Telegram bot token.
- `GITHUB_TOKEN`: fine-grained GitHub personal access token with **Contents:
  Read and write** on the destination repository.
- `OWNER_IDS`: your Telegram numeric user ID (comma-separated for multiple owners).
- `GITHUB_REPO`: defaults to `gitroff/Porndb` (private database repository). Grant the token Contents read/write on this repository, not the bot source repository.
- `GITHUB_BRANCH`: defaults to `main`.
- `LOG_LEVEL`: defaults to INFO.

Run `python -u bot.py` or `python -m filenext.bot.app`.
No FFmpeg, PyAV, WZGram, FileNext key, or database is required.

## Commands

- Paste a video URL, model page (`/pornstar/<model-slug>`), or category page (`/category/<category-slug>`). Collections scan every available page by default.
- `/index URL 50` — index at most 50 unique video pages.
- `/status` — current/last job counters.
- `/cancel` — stop indexing; already committed JSON chunks remain.
- `/start` — help.

## GitHub Actions (no Telegram)

1. In the File-cdn repository, add an Actions repository secret named `DB_TOKEN` with Contents read/write permission on `gitroff/Porndb`. The built-in GitHub Actions token cannot write to a different private repository.
2. Open Actions → Crawl video metadata → Run workflow. Enter the supported URL and optional limit (`0` = all batches).
3. Inspect the run logs and summary. Records are committed to the private `Porndb` repository as they are discovered. A failed or canceled run retains completed commits; rerun to skip known records.

The workflow uses the existing catalog indexer and never downloads videos or thumbnails. The workflow is in a public source repository; do not include credentials or private access tokens in input URLs.

For local CLI use, set `GITHUB_TOKEN` and run `python -m filenext.crawl URL --limit 0`.

## JSON storage

`catalog/videos/veporn/000258.json` contains an array of records.
Each numeric-ID chunk covers 500 source IDs. Nonnumeric API IDs use one of 16 stable hash buckets (not one file per video). Chunks have a safe 950 KB size limit.
Model and category crawls use the API's explicit stable ID, not the slug suffix. Duplicate API records are skipped; new category/model tags are merged without creating another record. Single-page extraction uses the legacy numeric page ID and may differ from an API ID if the source uses different identifiers. New records are saved in batches per listing page/chunk.
GitHub blob SHA conflict checks protect concurrent writes. An invalid
existing chunk is never overwritten.

Files contain URLs, not media. Collection crawling reads the API's declared cdnUrl and thumbnailUrl fields. If cdnUrl is an embedded player link, the indexer reads bounded public player HTML (currently mydaddy.cc and VePorn) and extracts an explicitly declared MP4/WebM or streaming manifest link. No media response body is consumed. Player URLs are stored separately as player_url; unresolved records have cdn_url: null and cdn_status: unresolved. Resend the collection to repair previously stored player links. Resolved links are not playback-tested and may expire. Single-page indexing still requires a directly declared media URL with a recognized extension. Missing or invalid URLs are skipped instead of being invented. Links are not tested for availability and may expire. The default storage repository is private and separate from the bot source repository.

Collections request the API's first batch without a cursor, then follow nextCursor until the source reports the end, with no fixed page limit. Repeated cursors, missing cursors, and later-page failures are reported as incomplete. Previously committed chunks are retained; resend the URL to retry and skip known video IDs.
The job is sequential to keep request volume and memory bounded. Existing
source code history contains the previous downloader implementation.

## Tests

`python -m unittest discover -s tests -v`
