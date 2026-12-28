"""
Daily backup of the bot's tables and learned names.

Rows go through the bot's own connection into a zip of JSON lines, so it works
the same for MySQL and SQLite without extra tools. tools/restore_backup.py
loads such a file back.
"""
import asyncio
import json
import logging
import os
import time
import zipfile
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from aiogram.types import FSInputFile

from config import config
from db.database import on_own_connection, ormar_config
from db.models import KnownAvatar, KnownUsername, Member, ModerationStat, ReactionRestriction, Spam

logger = logging.getLogger(__name__)

BACKUP_DIR = Path("data/backups")
MODELS = (Member, Spam, ReactionRestriction, KnownUsername, KnownAvatar, ModerationStat)
_LEARNED_NAMES = Path("data/learned_bot_names.json")
_PAGE = 1000
_CHECK_SECONDS = 600
_task: asyncio.Task | None = None


def _encode(value):
    return value.isoformat() if isinstance(value, datetime) else value


async def _write_table(archive: zipfile.ZipFile, model) -> int:
    table = model.ormar_config.table
    cursor = total = 0
    with archive.open(f"{table.name}.jsonl", "w") as file:
        while True:
            rows = await model.ormar_config.database.fetch_all(
                table.select().where(table.c.id > cursor).order_by(table.c.id).limit(_PAGE))
            if not rows:
                return total
            lines = "".join(
                json.dumps({column.name: _encode(row[column.name]) for column in table.columns},
                           ensure_ascii=False) + "\n"
                for row in rows)
            await asyncio.to_thread(file.write, lines.encode("utf-8"))
            cursor = rows[-1]["id"]
            total += len(rows)


async def _write_tables(archive: zipfile.ZipFile) -> dict[str, int]:
    # One transaction, so the tables match each other
    async with ormar_config.database.transaction():
        return {model.ormar_config.table.name: await _write_table(archive, model) for model in MODELS}


async def create_backup() -> Path:
    """Write one backup and drop the oldest ones above the limit."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"samurai-{datetime.now():%Y%m%d-%H%M%S}.zip"
    temporary = path.with_suffix(".tmp")
    try:
        # Holds user data, so other system users must not read it
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(descriptor, "wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
            counts = await on_own_connection(_write_tables, archive)
            if _LEARNED_NAMES.exists():
                archive.write(_LEARNED_NAMES, _LEARNED_NAMES.name)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    for old in sorted(BACKUP_DIR.glob("samurai-*.zip"))[:-config.backup.keep]:
        old.unlink()
    logger.info("Backup %s written: %s", path, counts)
    return path


def _is_due() -> bool:
    newest = max((file.stat().st_mtime for file in BACKUP_DIR.glob("samurai-*.zip")), default=0.0)
    return time.time() - newest >= config.backup.interval_hours * 3600


async def _run(bot) -> None:
    while True:
        try:
            if _is_due():
                path = await create_backup()
                if config.backup.send_to_owner and config.bot.owner:
                    await bot.send_document(config.bot.owner, FSInputFile(path), caption="💾 Бэкап базы",
                                            disable_notification=True)
        except Exception:
            logger.exception("Backup failed; retrying later")
        await asyncio.sleep(_CHECK_SECONDS)


def start(bot) -> None:
    global _task
    if config.backup.enabled and (_task is None or _task.done()):
        _task = asyncio.create_task(_run(bot))


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
        _task = None
