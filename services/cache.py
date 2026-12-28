"""
Cache service for member data, TG members, gender detection, and NSFW results.

Features:
- TTL-based caching (auto-expiry)
- Proper multi-group support (chat_id, user_id) keys
- Batch database updates for performance
- NSFW result caching
- Lightweight data storage (dicts instead of ORM objects)
- Configurable cache sizes via config.toml
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Optional

import ormar
from sqlalchemy.exc import IntegrityError
from cachetools import TTLCache, LRUCache

from config import config
from db.database import db_retry, on_own_connection
from db.models import Member
from services.gender import detect_gender as _detect_gender, Gender

logger = logging.getLogger(__name__)


### LIGHTWEIGHT MEMBER DATA ###

@dataclass
class MemberData:
    """Lightweight member data for caching (no ORM references)."""
    id: int
    user_id: int
    messages_count: int
    reputation_points: int
    violations_count_profanity: int
    violations_count_spam: int
    halloween_sweets: int
    halloween_golden_tickets: int
    
    @classmethod
    def from_orm(cls, member: Member) -> "MemberData":
        """Create from ORM object."""
        return cls(
            id=member.id,
            user_id=member.user_id,
            messages_count=member.messages_count,
            reputation_points=member.reputation_points,
            violations_count_profanity=member.violations_count_profanity,
            violations_count_spam=member.violations_count_spam,
            halloween_sweets=member.halloween_sweets,
            halloween_golden_tickets=member.halloween_golden_tickets,
        )


### CACHE INSTANCES (sizes from config) ###

# member DB records
members_cache: TTLCache = TTLCache(
    maxsize=config.cache.members_maxsize, 
    ttl=config.cache.members_ttl
)

# telegram member objects
# key: (chat_id, user_id) tuple for multi-group support
tgmembers_cache: TTLCache = TTLCache(
    maxsize=config.cache.tgmembers_maxsize, 
    ttl=config.cache.tgmembers_ttl
)

# gender detection (LRU, no TTL - names don't change)
gender_detections_cache: LRUCache = LRUCache(
    maxsize=config.cache.gender_maxsize
)

# nsfw detection results
# key: (user_id, photo_file_unique_id) tuple
nsfw_results_cache: TTLCache = TTLCache(
    maxsize=config.cache.nsfw_maxsize, 
    ttl=config.cache.nsfw_ttl
)

# per-user cooldown for profile photo nsfw checks
nsfw_profile_cooldown: TTLCache = TTLCache(
    maxsize=config.cache.nsfw_maxsize,
    ttl=config.nsfw.profile_check_cooldown
)


### BATCH UPDATE SYSTEM ###

# pending updates: {user_id: {"field": delta_value}}
_pending_updates: dict[int, dict[str, int]] = {}
_batch_lock = asyncio.Lock()
_flush_lock = asyncio.Lock()
_flush_task: Optional[asyncio.Task] = None


async def queue_member_update(user_id: int, **changes: int) -> None:
    """
    Queue member field updates for batch processing.
    
    Args:
        user_id: User ID to update
        **changes: Field deltas, e.g. messages_count=1, reputation_points=5
    """
    async with _batch_lock:
        if user_id not in _pending_updates:
            _pending_updates[user_id] = {}
        
        for field, delta in changes.items():
            current = _pending_updates[user_id].get(field, 0)
            _pending_updates[user_id][field] = current + delta

        # Keep policy decisions consistent with updates that have not reached the database yet
        cached = members_cache.get(user_id)
        if cached is not None:
            for field, delta in changes.items():
                if hasattr(cached, field):
                    setattr(cached, field, getattr(cached, field) + delta)

    if "reputation_points" in changes:
        from services.reactions import notify_reputation_change
        notify_reputation_change(user_id)


@db_retry()
async def _apply_member_update(user_id: int, changes: dict[str, int]) -> None:
    """Apply queued deltas to one member row. Retries on transient DB drops."""
    await _write_member_deltas(user_id, changes)


async def _write_member_deltas(user_id: int, changes: dict[str, int]) -> None:
    table = Member.ormar_config.table
    await Member.ormar_config.database.execute(
        table.update().where(table.c.user_id == user_id).values(
            {field: table.c[field] + delta for field, delta in changes.items()}
        )
    )


async def _apply_in_one_transaction(updates: dict[int, dict[str, int]]) -> bool:
    """One commit for everyone; False means nothing was written."""
    async def write() -> None:
        async with Member.ormar_config.database.transaction():
            for user_id, changes in updates.items():
                await _write_member_deltas(user_id, changes)

    try:
        await on_own_connection(write)
        return True
    except Exception:
        logger.warning("Batch member update failed, applying one by one", exc_info=True)
        return False


async def flush_member_updates() -> int:
    """
    Flush all pending member updates to database.
    
    Returns:
        Number of users updated
    """
    async with _flush_lock:
        return await _flush_member_updates_locked()


async def _flush_member_updates_locked(target_user_id: int | None = None) -> int:
    """Flush implementation; caller must hold ``_flush_lock``."""
    async with _batch_lock:
        if not _pending_updates:
            return 0

        if target_user_id is None:
            updates_copy = {uid: dict(changes) for uid, changes in _pending_updates.items()}
            _pending_updates.clear()
        else:
            changes = _pending_updates.pop(target_user_id, {})
            updates_copy = {target_user_id: changes} if changes else {}
    
    # Cached members already include these deltas, so the cache stays valid
    if len(updates_copy) > 1 and await _apply_in_one_transaction(updates_copy):
        return len(updates_copy)

    count = 0
    failed_updates: dict[int, dict[str, int]] = {}
    
    for user_id, changes in updates_copy.items():
        try:
            await _apply_member_update(user_id, changes)
            count += 1
        except Exception:
            logger.exception("Failed to flush updates for user %s", user_id)
            failed_updates[user_id] = changes
    
    # re-queue failed updates so they aren't lost
    if failed_updates:
        async with _batch_lock:
            for user_id, changes in failed_updates.items():
                if user_id not in _pending_updates:
                    _pending_updates[user_id] = {}
                for field, delta in changes.items():
                    current = _pending_updates[user_id].get(field, 0)
                    _pending_updates[user_id][field] = current + delta
        logger.warning(f"Re-queued {len(failed_updates)} failed member updates")
        if target_user_id is not None:
            raise RuntimeError(f"Cannot edit member {target_user_id}: pending updates failed to flush")
    
    return count


async def _periodic_flush(interval: int) -> None:
    """Background task to flush updates periodically."""
    while True:
        await asyncio.sleep(interval)
        # Let an in-progress flush finish even when shutdown cancels this loop.
        await asyncio.shield(flush_member_updates())


def start_batch_flush_task(interval: Optional[int] = None) -> asyncio.Task:
    """Start the background batch flush task."""
    global _flush_task
    if interval is None:
        interval = config.cache.batch_flush_interval
    if _flush_task is None or _flush_task.done():
        _flush_task = asyncio.create_task(_periodic_flush(interval))
    return _flush_task


async def stop_batch_flush_task() -> None:
    """Stop the background batch flush task."""
    global _flush_task
    if _flush_task and not _flush_task.done():
        _flush_task.cancel()
        try:
            await _flush_task
        except asyncio.CancelledError:
            pass
    _flush_task = None


### GENDER DETECTION CACHE ###

def cache_gender_detection(func):
    """Decorator for caching gender detection results."""
    @wraps(func)
    def wrapper(name: str) -> Gender:
        if name in gender_detections_cache:
            return gender_detections_cache[name]

        result = func(name)
        gender_detections_cache[name] = result
        return result

    return wrapper


@cache_gender_detection
def detect_gender(name: str) -> Gender:
    """Detect gender with caching."""
    return _detect_gender(name)


### TELEGRAM MEMBER CACHE (multi-group aware) ###

# reverse index: user_id -> set of (chat_id, user_id) cache keys
_tgmember_user_keys: dict[int, set[tuple]] = {}


async def retrieve_tgmember(bot, chat_id: int, user_id: int):
    """
    Retrieve Telegram member with caching.
    
    Uses (chat_id, user_id) tuple as key to properly support
    multi-group scenarios where user may have different roles.
    """
    cache_key = (chat_id, user_id)
    
    if cache_key in tgmembers_cache:
        return tgmembers_cache[cache_key]
    
    result = await bot.get_chat_member(chat_id, user_id)
    tgmembers_cache[cache_key] = result
    
    # track in reverse index
    if user_id not in _tgmember_user_keys:
        _tgmember_user_keys[user_id] = set()
    else:
        _tgmember_user_keys[user_id].intersection_update(tgmembers_cache.keys())
    _tgmember_user_keys[user_id].add(cache_key)
    _periodically_prune_reverse_indexes()
    
    return result


def invalidate_tgmember_cache(chat_id: int, user_id: int) -> None:
    """Invalidate TG member cache for specific user in specific chat."""
    cache_key = (chat_id, user_id)
    if cache_key in tgmembers_cache:
        del tgmembers_cache[cache_key]
    if user_id in _tgmember_user_keys:
        _tgmember_user_keys[user_id].discard(cache_key)


def invalidate_tgmember_cache_all(user_id: int) -> None:
    """Invalidate TG member cache for user across all chats."""
    if user_id not in _tgmember_user_keys:
        return
    for key in list(_tgmember_user_keys[user_id]):
        if key in tgmembers_cache:
            del tgmembers_cache[key]
    del _tgmember_user_keys[user_id]


### DATABASE MEMBER CACHE (lightweight dataclass, not ORM) ###

@db_retry()
async def retrieve_or_create_member(user_id: int) -> MemberData:
    """
    Retrieve or create member record with caching.
    
    Returns lightweight MemberData instead of ORM object to prevent
    memory leaks from cached ORM session references.
    
    Handles race conditions when multiple requests try to create
    the same user simultaneously.
    """
    if user_id in members_cache:
        return members_cache[user_id]

    # A flush removes deltas from the queue while writing them
    async with _flush_lock:
        return await _retrieve_or_create_member_locked(user_id)


async def _retrieve_or_create_member_locked(user_id: int) -> MemberData:
    if user_id in members_cache:
        return members_cache[user_id]
    
    try:
        member = await Member.objects.get(user_id=user_id)
    except ormar.NoMatch:
        try:
            member = await Member.objects.create(user_id=user_id, messages_count=0)
        except IntegrityError:
            # Race condition: another request created the user first
            # Just fetch it
            member = await Member.objects.get(user_id=user_id)
    
    # cache lightweight dataclass, not ORM object
    member_data = MemberData.from_orm(member)
    # A TTL expiry can expose an older DB row while deltas are still queued
    # Merge those deltas before publishing the refreshed cache entry
    async with _batch_lock:
        for field, delta in _pending_updates.get(user_id, {}).items():
            if hasattr(member_data, field):
                setattr(member_data, field, getattr(member_data, field) + delta)
        members_cache[user_id] = member_data
    return member_data


@db_retry()
async def get_member_orm(user_id: int) -> Member:
    """
    Get actual ORM Member object for direct updates.
    
    For absolute changes use edit_member(), which coordinates with flushing.
    For deltas use queue_member_update().
    
    Note: Does not use cache - always fetches fresh from DB.
    """
    try:
        return await Member.objects.get(user_id=user_id)
    except ormar.NoMatch:
        try:
            return await Member.objects.create(user_id=user_id, messages_count=0)
        except IntegrityError:
            # race condition: another request created the user first
            return await Member.objects.get(user_id=user_id)


@asynccontextmanager
async def edit_member(user_id: int):
    """Flush prior deltas and serialize an absolute edit with batch writes."""
    async with _flush_lock:
        await _flush_member_updates_locked(user_id)
        invalidate_member_cache(user_id)
        member = await get_member_orm(user_id)
        try:
            yield member
            await member.update()
        finally:
            invalidate_member_cache(user_id)
    from services.reactions import notify_reputation_change
    notify_reputation_change(user_id)


def invalidate_member_cache(user_id: int) -> None:
    """Invalidate member cache for specific user."""
    if user_id in members_cache:
        del members_cache[user_id]


def update_member_cache(user_id: int, member: Member) -> None:
    """Update member in cache with fresh data."""
    members_cache[user_id] = MemberData.from_orm(member)


### NSFW DETECTION CACHE ###

# reverse index: user_id -> set of (user_id, photo_id) cache keys
_nsfw_user_keys: dict[int, set[tuple]] = {}
_reverse_index_insertions = 0


def _periodically_prune_reverse_indexes() -> None:
    """Remove reverse-index keys whose TTL cache entries have expired."""
    global _reverse_index_insertions
    _reverse_index_insertions += 1
    if _reverse_index_insertions % 500:
        return
    live_tg_keys = set(tgmembers_cache.keys())
    live_nsfw_keys = set(nsfw_results_cache.keys())
    for user_id, keys in list(_tgmember_user_keys.items()):
        keys.intersection_update(live_tg_keys)
        if not keys:
            del _tgmember_user_keys[user_id]
    for user_id, keys in list(_nsfw_user_keys.items()):
        keys.intersection_update(live_nsfw_keys)
        if not keys:
            del _nsfw_user_keys[user_id]


def get_cached_nsfw_result(user_id: int, photo_file_unique_id: str) -> Optional[str]:
    """
    Get cached NSFW detection result.

    Returns:
        The cached severity level ("none"/"soft"/"hard"), or None if not cached
    """
    cache_key = (user_id, photo_file_unique_id)
    return nsfw_results_cache.get(cache_key)


def cache_nsfw_result(user_id: int, photo_file_unique_id: str, level: str) -> None:
    """Cache NSFW detection result (severity level)."""
    cache_key = (user_id, photo_file_unique_id)
    nsfw_results_cache[cache_key] = level
    
    # track in reverse index
    if user_id not in _nsfw_user_keys:
        _nsfw_user_keys[user_id] = set()
    else:
        _nsfw_user_keys[user_id].intersection_update(nsfw_results_cache.keys())
    _nsfw_user_keys[user_id].add(cache_key)
    _periodically_prune_reverse_indexes()


def invalidate_nsfw_cache(user_id: int) -> None:
    """Invalidate all NSFW cache entries for a user."""
    nsfw_profile_cooldown.pop(user_id, None)
    if user_id not in _nsfw_user_keys:
        return
    for key in list(_nsfw_user_keys[user_id]):
        if key in nsfw_results_cache:
            del nsfw_results_cache[key]
    del _nsfw_user_keys[user_id]


def is_nsfw_profile_on_cooldown(user_id: int) -> bool:
    """Check if user's profile was checked recently."""
    return user_id in nsfw_profile_cooldown


def get_cached_nsfw_profile_result(user_id: int) -> Optional[str]:
    """Return the profile severity during cooldown, including unsafe results."""
    return nsfw_profile_cooldown.get(user_id)


def mark_nsfw_profile_checked(user_id: int, level: str = "none") -> None:
    """Cache the verdict so cooldown skips inference, not enforcement."""
    nsfw_profile_cooldown[user_id] = level


### UTILITY FUNCTIONS ###

def is_trusted_user(member: MemberData) -> bool:
    """Check if user is trusted (has many messages)."""
    return member.messages_count >= config.cache.trusted_user_messages


def clear_all_caches() -> None:
    """Clear all caches (useful for testing)."""
    members_cache.clear()
    tgmembers_cache.clear()
    gender_detections_cache.clear()
    nsfw_results_cache.clear()
    nsfw_profile_cooldown.clear()
    _tgmember_user_keys.clear()
    _nsfw_user_keys.clear()
