"""Count moderation actions per day for the !stats command."""
import asyncio
import logging
import re
from collections import Counter
from contextlib import suppress
from datetime import date, timedelta

from db.database import ormar_config
from db.models import ModerationStat

logger = logging.getLogger(__name__)

BANS = "Баны"
MUTES = "Муты"
NOT_BOT = "Кнопка «Это не бот»"
NOT_NSFW = "Кнопка «Это НЕ NSFW»"
_ACTIONS = (BANS, MUTES, NOT_BOT, NOT_NSFW)
FLUSH_SECONDS = 60

_counts: Counter = Counter()  # (day, kind) -> not yet stored
_flush_lock = asyncio.Lock()
_task: asyncio.Task | None = None


def record(kind: str) -> None:
    """Count one action. Log labels are accepted: their leading emoji is dropped."""
    kind = re.sub(r"^\W+", "", kind)[:64]
    _counts[date.today().isoformat(), kind] += 1


async def flush() -> None:
    async with _flush_lock:
        for key in list(_counts):
            day, kind = key
            count = _counts.pop(key)
            try:
                stat = await ModerationStat.objects.get_or_none(day=day, kind=kind)
                if stat is None:
                    await ModerationStat.objects.create(day=day, kind=kind, count=count)
                else:
                    await stat.update(count=stat.count + count)
            except BaseException:
                _counts[key] += count
                raise


async def summary(days: int) -> tuple[list[tuple[str, int]], dict[str, int]]:
    """Return (removals by rule, most frequent first; other actions) for the last days."""
    await flush()
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    totals: Counter = Counter()
    for stat in await ModerationStat.objects.filter(day__gte=since).all():
        totals[stat.kind] += stat.count
    actions = {kind: totals.pop(kind, 0) for kind in _ACTIONS}
    return totals.most_common(), actions


async def _run() -> None:
    while True:
        await asyncio.sleep(FLUSH_SECONDS)
        try:
            await flush()
        except Exception:
            logger.exception("Failed to store moderation statistics; retrying later")


async def start() -> None:
    global _task
    async with ormar_config.engine.begin() as connection:
        await connection.run_sync(ModerationStat.ormar_config.table.create, checkfirst=True)
    if _task is None or _task.done():
        _task = asyncio.create_task(_run())


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
        _task = None
    try:
        await flush()
    except Exception:
        logger.exception("Failed to store moderation statistics on shutdown")
