"""
One-off check: does Telegram show users' stories to a bot over MTProto?

Read-only. Logs in with BOT_TOKEN from .env, keeps the session in memory only,
and sends nothing to the user or the group.

    pip install telethon
    python tools/check_stories_access.py <user_id or @username> [more users]

.env must also contain TELEGRAM_API_ID and TELEGRAM_API_HASH (my.telegram.org).
"""
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, functions, types
from telethon.errors import FloodWaitError, RPCError
from telethon.sessions import MemorySession


def describe_story(story) -> str:
    if not isinstance(story, types.StoryItem):
        return f"    #{getattr(story, 'id', '?')}: {type(story).__name__} (no content)"
    links = [area.url for area in story.media_areas or [] if isinstance(area, types.MediaAreaUrl)]
    links += [entity.url for entity in story.entities or [] if isinstance(entity, types.MessageEntityTextUrl)]
    return (f"    #{story.id}: media={type(story.media).__name__} pinned={bool(story.pinned)} "
            f"caption={story.caption!r} links={links}")


async def attempt(label: str, client, request):
    try:
        return await client(request)
    except FloodWaitError:
        raise
    except RPCError as error:
        print(f"  {label}: REFUSED ({error})")
        return None


async def check(client, target: str) -> None:
    print(f"\n=== {target} ===")
    if target.lstrip("-").isdigit():
        # Bots may pass a zero access hash for users they have already met
        user = types.InputUser(int(target), 0)
    else:
        try:
            user = types.InputUser(*_id_and_hash(await client.get_input_entity(target)))
        except (ValueError, TypeError) as error:
            print(f"  cannot resolve: {error}")
            return
    peer = types.InputPeerUser(user.user_id, user.access_hash)

    result = await attempt("users.getFullUser", client, functions.users.GetFullUserRequest(user))
    if result is not None:
        full = result.full_user
        print(f"  stories_pinned_available: {full.stories_pinned_available}")
        for found in result.users:
            if found.id == full.id:
                print(f"  stories_max_id: {found.stories_max_id}, "
                      f"stories_unavailable: {found.stories_unavailable}, premium: {found.premium}")
        if full.stories is None:
            print("  active stories: none returned")
        else:
            print(f"  active stories: {len(full.stories.stories)}")
            for story in full.stories.stories:
                print(describe_story(story))
                await try_download(client, story)

    active = await attempt("stories.getPeerStories", client, functions.stories.GetPeerStoriesRequest(peer))
    if active is not None:
        print(f"  stories.getPeerStories: {len(active.stories.stories)} returned")
        for story in active.stories.stories:
            print(describe_story(story))

    pinned = await attempt("stories.getPinnedStories", client,
                           functions.stories.GetPinnedStoriesRequest(peer, offset_id=0, limit=5))
    if pinned is not None:
        print(f"  stories.getPinnedStories: {len(pinned.stories)} of {pinned.count} returned")
        for story in pinned.stories:
            print(describe_story(story))


def _id_and_hash(entity) -> tuple[int, int]:
    if not isinstance(entity, types.InputPeerUser):
        raise TypeError("not a user")
    return entity.user_id, entity.access_hash


async def try_download(client, story) -> None:
    if not isinstance(getattr(story, "media", None), types.MessageMediaPhoto):
        return
    try:
        data = await client.download_media(story.media, file=bytes)
        print(f"      photo download: {len(data) if data else 0} bytes")
    except RPCError as error:
        print(f"      photo download: REFUSED ({error})")


async def main() -> int:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    missing = [key for key in ("BOT_TOKEN", "TELEGRAM_API_ID", "TELEGRAM_API_HASH") if not os.environ.get(key)]
    targets = sys.argv[1:]
    if missing or not targets:
        print(f"Missing in .env: {', '.join(missing)}" if missing else __doc__)
        return 1

    client = TelegramClient(MemorySession(), int(os.environ["TELEGRAM_API_ID"]),
                            os.environ["TELEGRAM_API_HASH"], receive_updates=False)
    try:
        await client.start(bot_token=os.environ["BOT_TOKEN"])
        for target in targets:
            await check(client, target)
    except FloodWaitError as error:
        print(f"Telegram asks to wait {error.seconds}s, try again later")
        return 1
    finally:
        await client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
