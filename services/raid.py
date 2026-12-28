"""Raid mode: for a while only members with enough reputation may write."""
import time

_until: dict[int, float] = {}  # chat_id -> monotonic deadline


def start(chat_id: int, seconds: int) -> None:
    _until[chat_id] = time.monotonic() + seconds


def stop(chat_id: int) -> bool:
    """Return False if raid mode was not on."""
    was_active = is_active(chat_id)
    _until.pop(chat_id, None)
    return was_active


def seconds_left(chat_id: int) -> int:
    return max(0, round(_until.get(chat_id, 0.0) - time.monotonic()))


def is_active(chat_id: int) -> bool:
    return _until.get(chat_id, 0.0) > time.monotonic()
