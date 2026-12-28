"""Known avatars, bans in all groups, !mute, !raid, !stats and backups."""
import asyncio
import io
import random
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import databases
import sqlalchemy
from PIL import Image, ImageDraw
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.methods import BanChatMember
from aiogram.types import Chat, Message, User

from config import config
from db.models import Member, Spam
from handlers import admin_actions, group_events
from services import avatars, backup, cache, raid, reactions, stats
from tools.restore_backup import restore
from utils import get_restriction_time

CHAT, OTHER = -100123, -100456


def command(args=None):
    return CommandObject(prefix="!", command="x", args=args)


def picture(seed):
    rng = random.Random(seed)
    image = Image.new("RGB", (640, 640), "white")
    draw = ImageDraw.Draw(image)
    for _ in range(40):
        x, y, size = rng.randrange(600), rng.randrange(600), rng.randrange(60, 260)
        draw.ellipse((x, y, x + size, y + size), fill=tuple(rng.randrange(256) for _ in range(3)))
    return image


def jpeg(image, size=640, quality=90):
    buffer = io.BytesIO()
    image.resize((size, size)).save(buffer, "JPEG", quality=quality)
    return buffer.getvalue()


class DatabaseCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for model in backup.MODELS:
            self.addCleanup(setattr, model.ormar_config, "database", model.ormar_config.database)
        self.database = None
        await self.use_database("test.sqlite")
        cache._batch_lock, cache._flush_lock = asyncio.Lock(), asyncio.Lock()
        stats._flush_lock = asyncio.Lock()
        self.clear()
        self.addCleanup(self.clear)
        self.bot = AsyncMock()
        for patcher in (patch.object(config.groups, "main", [CHAT, OTHER]),
                        patch.object(config.groups, "_main_set", {CHAT, OTHER}),
                        patch.object(reactions, "_bot", None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def use_database(self, name):
        if self.database is not None:
            await self.database.disconnect()
        path = (self.directory / name).as_posix()
        engine = sqlalchemy.create_engine(f"sqlite:///{path}")
        Member.ormar_config.metadata.create_all(engine)
        engine.dispose()
        self.database = databases.Database(f"sqlite+aiosqlite:///{path}")
        for model in backup.MODELS:
            model.ormar_config.database = self.database
        await self.database.connect()

    @staticmethod
    def clear():
        cache._pending_updates.clear()
        cache.clear_all_caches()
        avatars.clear()
        stats._counts.clear()
        raid._until.clear()

    async def asyncTearDown(self):
        await self.database.disconnect()


class AvatarTests(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.downloads = {}
        self.photos = {}
        self.bot.get_user_profile_photos.side_effect = lambda user_id, limit=None: SimpleNamespace(
            photos=[[self.photos[user_id]]] if user_id in self.photos else [])
        self.bot.get_file.side_effect = lambda file_id: SimpleNamespace(file_path=file_id)
        self.bot.download_file.side_effect = lambda path: io.BytesIO(self.downloads[path])
        self.exempt = AsyncMock(return_value=False)
        clean = {"Normal": 0.99, "Pornography": 0.0, "Enticing or Sensual": 0.01, "Hentai": 0.0, "Anime Picture": 0.0}
        for patcher in (
            patch.object(config.spam, "bait_enabled", False), patch.object(config.spam, "burst_enabled", False),
            patch.object(group_events, "nsfw_predict", return_value=clean),
            patch.object(group_events, "ruspam_predict", return_value=False),
            patch.object(group_events, "retrieve_tgmember", new=AsyncMock(return_value=SimpleNamespace(status="member"))),
            patch.object(group_events.strikes, "is_exempt", new=self.exempt),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def set_avatar(self, user_id, data):
        self.downloads[f"f{user_id}"] = data
        self.photos[user_id] = SimpleNamespace(file_id=f"f{user_id}", file_unique_id=f"u{user_id}", width=640, height=640)

    async def write(self, user_id):
        """Return whether the message was removed."""
        message = Message(
            message_id=user_id, date=datetime.now(timezone.utc), chat=Chat(id=CHAT, type="supergroup", title="t"),
            from_user=User(id=user_id, is_bot=False, first_name="Иван"), text="обычный комментарий").as_(self.bot)
        return await group_events._process_user_message(message, count_clean_message=True)

    async def test_copy_of_a_banned_avatar_costs_a_strike(self):
        self.set_avatar(1, jpeg(picture(1)))
        await avatars.learn(self.bot, 1)
        await avatars.learn(self.bot, 1)
        self.set_avatar(2, jpeg(picture(1), size=320, quality=50))
        self.set_avatar(3, jpeg(picture(2)))
        self.assertTrue(await self.write(2))
        self.assertFalse(await self.write(3))
        self.assertEqual((await cache.retrieve_or_create_member(2)).reputation_points, -config.spam.bait_penalty)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_account_checked_before_the_ban_is_caught_afterwards(self):
        for user_id in (1, 2):
            self.set_avatar(user_id, jpeg(picture(1)))
        self.assertFalse(await self.write(2))
        await avatars.learn(self.bot, 1)
        self.assertTrue(await self.write(2))

    async def test_exempt_and_forgotten(self):
        for user_id in (1, 2):
            self.set_avatar(user_id, jpeg(picture(1)))
        await avatars.learn(self.bot, 1)
        self.exempt.return_value = True
        self.assertFalse(await self.write(2))
        self.exempt.return_value = False
        await avatars.forget(1)
        self.assertFalse(await self.write(2))
        self.assertEqual(avatars._known, {})

    async def test_plain_picture_and_missing_avatar_are_not_learned(self):
        self.set_avatar(1, jpeg(Image.new("RGB", (640, 640), "navy")))
        await avatars.learn(self.bot, 1)
        await avatars.learn(self.bot, 2)
        self.assertEqual(avatars._known, {})


class BanReachTests(DatabaseCase):
    def banned(self):
        return [call.kwargs["chat_id"] for call in self.bot.ban_chat_member.await_args_list]

    async def test_only_one_group_by_default(self):
        await reactions.ban_member(self.bot, chat_id=CHAT, user_id=5)
        self.assertEqual(self.banned(), [CHAT])

    async def test_all_groups_by_config_and_unban_mirrors_it(self):
        with patch.object(config.groups, "ban_in_all_groups", True):
            await reactions.ban_member(self.bot, chat_id=OTHER, user_id=5, revoke_messages=True)
            await reactions.unban_member(self.bot, OTHER, 5)
        self.assertEqual(self.banned(), [OTHER, CHAT])
        self.assertTrue(all(call.kwargs["revoke_messages"] for call in self.bot.ban_chat_member.await_args_list))
        self.assertEqual(self.bot.unban_chat_member.await_count, 2)

    async def test_failure_in_another_group_keeps_the_ban(self):
        error = TelegramBadRequest(method=BanChatMember(chat_id=OTHER, user_id=5), message="not enough rights")
        self.bot.ban_chat_member.side_effect = [True, error]
        with self.assertLogs("services.reactions", level="ERROR"):
            self.assertTrue(await reactions.ban_member(self.bot, chat_id=CHAT, user_id=5, everywhere=True))


class CommandTests(DatabaseCase):
    def message(self, status="member", **reply):
        self.bot.get_chat_member.return_value = SimpleNamespace(status=status, user=None)
        target = SimpleNamespace(
            from_user=User(id=5, is_bot=False, first_name="X"), sender_chat=None, is_automatic_forward=None,
            reply=AsyncMock())
        vars(target).update(reply)
        return SimpleNamespace(bot=self.bot, chat=SimpleNamespace(id=CHAT), reply_to_message=target,
                               reply=AsyncMock(), answer=AsyncMock(), delete=AsyncMock())

    async def test_durations(self):
        for text, seconds in {"30m": 1800, "2h": 7200, "1D": 86400, "2ч": 7200, "0m": None, "-5m": None,
                              "": None, "5": None, "abc": None}.items():
            self.assertEqual(get_restriction_time(text), seconds, text)

    async def test_ban_all(self):
        await admin_actions.cmd_ban(self.message(), command("all"))
        self.assertEqual(self.bot.ban_chat_member.await_count, 2)

    async def test_ban_ignores_comment_without_a_reply(self):
        for reply in ({"is_automatic_forward": True}, {"sender_chat": object()}, {"from_user": None}):
            await admin_actions.cmd_ban(self.message(**reply), command())
            await admin_actions.cmd_mute(self.message(**reply), command("2h"))
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_mute(self):
        await admin_actions.cmd_mute(self.message(), command("2h"))
        call = self.bot.restrict_chat_member.await_args.kwargs
        self.assertFalse(call["permissions"].can_send_messages)
        left = call["until_date"] - datetime.now(timezone.utc)
        self.assertAlmostEqual(left / timedelta(hours=1), 2, places=1)

    async def test_mute_rejects_admins_and_bad_durations(self):
        await admin_actions.cmd_mute(self.message(status="administrator"), command("2h"))
        for argument in (None, "soon", "9999d"):
            await admin_actions.cmd_mute(self.message(), command(argument))
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_unmute_lifts_a_mute_but_never_a_ban(self):
        await admin_actions.cmd_unmute(self.message(status="kicked"))
        await admin_actions.cmd_unmute(self.message(status="member"))
        self.bot.unban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        await admin_actions.cmd_unmute(self.message(status="restricted"))
        self.assertTrue(self.bot.restrict_chat_member.await_args.kwargs["permissions"].can_send_messages)

    async def test_raid_mode_removes_only_newcomers_without_penalty(self):
        await Member.objects.create(user_id=1, reputation_points=5)
        await Member.objects.create(user_id=2, reputation_points=500, messages_count=500)
        await admin_actions.cmd_raid(self.message(), command("30m"))

        async def write(user_id, text="привет всем"):
            return await group_events._process_user_message(Message(
                message_id=user_id, date=datetime.now(timezone.utc), chat=Chat(id=CHAT, type="supergroup"),
                from_user=User(id=user_id, is_bot=False, first_name="Иван"), text=text,
            ).as_(self.bot), count_clean_message=True)

        with patch.object(config.spam, "bait_enabled", False), patch.object(config.nsfw, "enabled", False), \
             patch.object(config.spam, "burst_enabled", False), \
             patch.object(group_events, "ruspam_predict", return_value=False), \
             patch.object(group_events, "retrieve_tgmember",
                          new=AsyncMock(return_value=SimpleNamespace(status="member"))):
            self.assertEqual((await write(1), await write(2)), (True, False))
            self.assertEqual((await cache.retrieve_or_create_member(1)).reputation_points, 5)
            await admin_actions.cmd_raid(self.message(), command("off"))
            self.assertFalse(await write(1))

    async def test_raid_expires(self):
        raid.start(CHAT, 60)
        self.assertTrue(raid.is_active(CHAT))
        self.assertFalse(raid.is_active(OTHER))
        raid.start(CHAT, 0)
        self.assertFalse(raid.is_active(CHAT))

    async def test_stats_add_up_across_flushes(self):
        for label in ("🤖 Антиспам (ML)", "🤖 Антиспам (ML)", "🤬 Антимат", stats.BANS):
            stats.record(label)
        await stats.flush()
        stats.record("🤖 Антиспам (ML)")
        removals, actions = await stats.summary(7)
        self.assertEqual(removals, [("Антиспам (ML)", 3), ("Антимат", 1)])
        self.assertEqual(actions[stats.BANS], 1)
        message = SimpleNamespace(reply=AsyncMock())
        await admin_actions.cmd_stats(message, command())
        self.assertIn("Срабатываний: 4", message.reply.await_args.args[0])


class BackupTests(DatabaseCase):
    async def test_backup_restores_into_an_empty_database_only(self):
        for index in range(3):
            await Member.objects.create(user_id=index, reputation_points=index * 10)
        await Spam.objects.create(message="спам 💋\nстрока", is_spam=True, chat_id=CHAT, user_id=1)
        original = await Spam.objects.get(user_id=1)
        config_patch = patch.object(backup.ormar_config, "database", self.database)
        with patch.object(backup, "BACKUP_DIR", self.directory / "backups"), config_patch, \
             patch.object(backup, "_PAGE", 2), patch.object(config.backup, "keep", 1):
            self.assertTrue(backup._is_due())
            with patch.object(backup, "datetime", SimpleNamespace(now=lambda: datetime(2020, 1, 1))), \
                 patch.object(backup, "_encode", side_effect=lambda value: str(value)):
                await backup.create_backup()
            path = await backup.create_backup()
            self.assertEqual([file.name for file in backup.BACKUP_DIR.iterdir()], [path.name])
            self.assertFalse(backup._is_due())
        self.assertIn("members.jsonl", zipfile.ZipFile(path).namelist())

        engine = SimpleNamespace(begin=lambda: AsyncMock())
        with patch.object(backup.ormar_config, "engine", engine), \
             patch.object(backup.ormar_config, "database", self.database):
            with self.assertRaises(SystemExit):
                await restore(path)
        await self.use_database("restored.sqlite")
        with patch.object(backup.ormar_config, "engine", engine), \
             patch.object(backup.ormar_config, "database", self.database):
            counts = await restore(path)
        self.assertEqual((counts["members"], counts["spam"]), (3, 1))
        restored = await Spam.objects.get(user_id=1)
        self.assertEqual((restored.message, restored.date), (original.message, original.date))
        self.assertEqual((await Member.objects.get(user_id=2)).reputation_points, 20)


if __name__ == "__main__":
    unittest.main()
