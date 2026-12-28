"""
Recognize avatars of banned bots on new accounts.

Farms reuse photos under new names. A fingerprint survives recompression and
resizing, so near-identical copies match while other photos do not. Only bans
confirmed by a moderator are learned; automatic ones could feed on themselves.
"""
import io
import logging

import numpy as np
from PIL import Image
from cachetools import TTLCache
from sqlalchemy.exc import IntegrityError

from config import config
from db.database import ormar_config
from db.models import KnownAvatar

logger = logging.getLogger(__name__)

_GRID = 16  # 16x16 comparisons, 256 bits
_MIN_CONTRAST = 12  # plain or near-plain pictures all look alike

_known: dict[int, int] = {}  # fingerprint -> banned user id
_by_photo: TTLCache = TTLCache(maxsize=5000, ttl=2 * 3600)  # file_unique_id -> fingerprint
_by_user: TTLCache = TTLCache(maxsize=5000, ttl=2 * 3600)  # user_id -> current fingerprint


def fingerprint(image: Image.Image) -> int | None:
    """Difference hash: one bit per neighbouring pair of cells, brighter or not."""
    small = np.asarray(image.convert("L").resize((_GRID + 1, _GRID), Image.Resampling.BOX), dtype=np.int16)
    if small.std() < _MIN_CONTRAST:
        return None
    return int.from_bytes(np.packbits(small[:, 1:] > small[:, :-1]).tobytes(), "big")


def fingerprint_bytes(data: bytes) -> int | None:
    with Image.open(io.BytesIO(data)) as image:
        return fingerprint(image)


def remember_photo(file_unique_id: str, value: int | None) -> None:
    if value is not None:
        _by_photo[file_unique_id] = value


def set_current(user_id: int, sizes) -> None:
    """Link a user to their current avatar, whichever of its sizes was downloaded."""
    for size in sizes:
        value = _by_photo.get(size.file_unique_id)
        if value is not None:
            _by_user[user_id] = value
            return
    _by_user.pop(user_id, None)


def match(user_id: int) -> int | None:
    """Return the banned account whose avatar this user shows, if any."""
    value = _by_user.get(user_id)
    if value is None or not config.spam.known_avatar_enabled:
        return None
    limit = config.spam.known_avatar_max_distance
    return next((owner for known, owner in _known.items()
                 if owner != user_id and (known ^ value).bit_count() <= limit), None)


async def start() -> None:
    async with ormar_config.engine.begin() as connection:
        await connection.run_sync(KnownAvatar.ormar_config.table.create, checkfirst=True)
    _known.clear()
    for avatar in await KnownAvatar.objects.all():
        _known[int(avatar.fingerprint, 16)] = avatar.user_id


async def learn(bot, user_id: int) -> None:
    """Remember the current avatar of a banned account. Never raises: the ban is done."""
    if not config.spam.known_avatar_enabled:
        return
    try:
        value = _by_user.get(user_id)
        if value is None:
            photos = (await bot.get_user_profile_photos(user_id=user_id, limit=1)).photos
            if not photos:
                return
            photo = min(photos[0], key=lambda size: abs(size.width - 320))
            file = await bot.get_file(photo.file_id)
            value = fingerprint_bytes((await bot.download_file(file.file_path)).getvalue())
        if value is None or value in _known:
            return
        try:
            await KnownAvatar.objects.create(fingerprint=f"{value:064x}", user_id=user_id)
        except IntegrityError:
            pass  # stored by a concurrent ban
        _known[value] = user_id
    except Exception:
        logger.exception("Failed to learn the avatar of banned user %s", user_id)


async def forget(user_id: int) -> None:
    """Drop avatars learned from an account that turned out to be fine. Never raises."""
    try:
        await KnownAvatar.objects.filter(user_id=user_id).delete()
        for value in [value for value, owner in _known.items() if owner == user_id]:
            del _known[value]
    except Exception:
        logger.exception("Failed to forget avatars of user %s", user_id)


def clear() -> None:
    """Clear in-memory state (primarily for tests)."""
    _known.clear()
    _by_photo.clear()
    _by_user.clear()
