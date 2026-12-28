"""Remember which account last used a username, so owner commands accept @names."""
import logging

from cachetools import LRUCache
from sqlalchemy.exc import IntegrityError

from db.database import ormar_config
from db.models import KnownUsername

logger = logging.getLogger(__name__)

# username -> user_id already stored, so ordinary messages cost no query
_stored: LRUCache = LRUCache(maxsize=10000)


async def start() -> None:
    """Create the table on databases made before it existed."""
    async with ormar_config.engine.begin() as connection:
        await connection.run_sync(KnownUsername.ormar_config.table.create, checkfirst=True)


async def remember(user) -> None:
    """Store the user's current username. Never raises: moderation must go on."""
    if not user.username or user.is_bot:
        return
    username = user.username.lower()
    if _stored.get(username) == user.id:
        return
    try:
        known = await KnownUsername.objects.get_or_none(username=username)
        if known is None:
            try:
                await KnownUsername.objects.create(username=username, user_id=user.id)
            except IntegrityError:  # a concurrent update stored it first
                known = await KnownUsername.objects.get(username=username)
        if known is not None and known.user_id != user.id:
            await known.update(user_id=user.id)
        _stored[username] = user.id
    except Exception:
        logger.exception("Failed to remember the username of user %s", user.id)


async def resolve(username: str) -> int | None:
    known = await KnownUsername.objects.get_or_none(username=username.lstrip("@").lower())
    return known.user_id if known is not None else None
