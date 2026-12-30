"""Telegram control bot for metadata-only indexing."""
from __future__ import annotations

import asyncio
import logging
import os

from telegram import BotCommand, Update
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from filenext.catalog import CatalogError, CatalogIndexer, GitHubCatalog
from filenext.extractors.base import ExtractionError

log = logging.getLogger(__name__)


def render(stats):
    return (
        "📚 FILE-CDN • METADATA INDEXER\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📄 Pages scanned: {stats['pages']}\n"
        f"🔍 Discovered: {stats['discovered']}\n"
        f"💾 Saved: {stats['saved']}\n"
        f"🔁 Duplicates: {stats['duplicates']}\n"
        f"🏷️ Tags updated: {stats['updated']}\n"
        f"⚠️ Failed: {stats['failed']}\n"
        f"📌 Status: {stats['status']}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Metadata only • no media downloads"
    )


def allowed(update, context):
    return bool(update.effective_user and update.effective_user.id in context.bot_data["owners"])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update, context):
        return
    await update.effective_message.reply_text(
        "📚 FILE-CDN • Metadata Indexer\n\n"
        "Send a video, model (pornstar), or category page URL. Collection URLs scan all available pages.\n"
        "/index URL [count] — index a URL, optionally limiting collection size\n"
        "/status — current job\n/cancel — stop indexing\n"
        "Only metadata and links are stored. No media downloads or uploads."
    )


async def status(update, context):
    if not allowed(update, context):
        return
    stats = context.bot_data.get("stats")
    await update.effective_message.reply_text(render(stats) if stats else "No indexing job started.")


async def cancel(update, context):
    if not allowed(update, context):
        return
    job = context.bot_data.get("job")
    if job and not job.done():
        job.cancel()
        await update.effective_message.reply_text("Cancellation requested. Previously saved chunks are retained.")
    else:
        await update.effective_message.reply_text("No active job.")


async def safe_edit(message, text):
    try:
        if message.text != text:
            await message.edit_text(text)
    except TelegramError:
        log.debug("Status message could not be edited.")


async def handle_index(update, context):
    if not allowed(update, context):
        return
    args = context.args if update.effective_message.text.startswith("/index") else update.effective_message.text.split()
    if not args or len(args) > 2 or not args[0].startswith(("https://", "http://")):
        await update.effective_message.reply_text("Send a URL, or /index URL 50.")
        return
    limit = None
    if len(args) == 2:
        try:
            limit = int(args[1])
            if limit <= 0:
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("Count must be a positive integer.")
            return
    job = context.bot_data.get("job")
    if job and not job.done():
        await update.effective_message.reply_text("An indexing job is already running. Use /status or /cancel.")
        return
    stats = dict(pages=0, discovered=0, saved=0, duplicates=0, updated=0, failed=0, status="Indexing")
    context.bot_data["stats"] = stats
    message = await update.effective_message.reply_text(render(stats))
    indexer = context.bot_data["indexer"]

    async def run():
        async def refresh():
            while True:
                await asyncio.sleep(10)
                await safe_edit(message, render(stats))
        refresh_task = asyncio.create_task(refresh())
        try:
            await indexer.index(args[0], stats, limit=limit)
            if not stats["discovered"]:
                stats["status"] = "No video posts discovered"
            elif stats["failed"]:
                stats["status"] = "Completed with skipped/failed items"
            else:
                stats["status"] = "Complete"
        except asyncio.CancelledError:
            stats["status"] = "Cancelled"
        except (CatalogError, ExtractionError) as exc:
            stats["status"] = f"Incomplete: {exc}"
        except Exception as exc:
            log.warning("Index job failed: %s", type(exc).__name__)
            stats["status"] = f"Failed ({type(exc).__name__})"
        finally:
            refresh_task.cancel()
            await asyncio.gather(refresh_task, return_exceptions=True)
            await safe_edit(message, render(stats))

    context.bot_data["job"] = asyncio.create_task(run())


async def post_init(app):
    await app.bot_data["indexer"].store.check()
    await app.bot.set_my_commands([
        BotCommand("start", "Show indexer help"),
        BotCommand("index", "Index URL and optional count"),
        BotCommand("status", "Show indexing progress"),
        BotCommand("cancel", "Cancel current job"),
    ])


async def post_shutdown(app):
    job = app.bot_data.get("job")
    if job and not job.done():
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    await app.bot_data["indexer"].store.close()


def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    # HTTP request URLs can contain Telegram credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    github_token = os.getenv("GITHUB_TOKEN", "").strip()
    try:
        owners = {int(x.strip()) for x in os.getenv("OWNER_IDS", "").split(",") if x.strip()}
    except ValueError:
        raise SystemExit("OWNER_IDS must contain numeric Telegram user IDs.") from None
    if not token or not github_token or not owners:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN, GITHUB_TOKEN and OWNER_IDS.")
    store = GitHubCatalog(github_token, os.getenv("GITHUB_REPO", "gitroff/Porndb"),
                          os.getenv("GITHUB_BRANCH", "main"))
    app = Application.builder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.bot_data.update(owners=owners, indexer=CatalogIndexer(store))
    app.add_handler(CommandHandler(["start", "help", "menu"], start))
    app.add_handler(CommandHandler("index", handle_index))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_index))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
