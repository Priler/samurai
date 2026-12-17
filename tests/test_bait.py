import asyncio
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetFile
from aiogram.types import Chat, Message, MessageOriginChannel, User
from PIL import Image

from config import config
from handlers import admin_actions, callbacks, group_events, personal_actions
from services import bait, bot_names, cache, recent_messages, strikes
from middlewares.recent_messages import RecentMessagesMiddleware
from services.profanity import check_name_for_violations

CHAT = -100123
# The raid from the bug report: clean text, clean names, clean avatars
RAID = [("сашуля 3 💖", "answers.txt"), ("olya 💐", "answers.txt"),
        ("Vasilisa ❤️", "ну и правильно сделали"),
        ("стасенька 💗", "главное чтобы нас не коснулось"),
        ("машуля 💖", "Рекурсия вежливости вышла боком.")]

PHOTO_BIO = "ТУТ БОЛЬШЕ ФОТО И ВИДЕО\nhttps://t.me/photo18plustut"


class ProfileTextTests(unittest.TestCase):
    def test_lures(self):
        for text in (PHOTO_BIO, "смотри сторис", "Мои фотки ниже 👇", "check my stories", "загляни в истории"):
            with self.subTest(text=text):
                self.assertEqual(bait._text_signals(text), (False, True))

    def test_ordinary_bios(self):
        for text in ("Backend dev, люблю историю", "Фотограф, Москва", "Sexton, Essex",
                     "C++ 2018+", "виртуализация и k8s", "энтузиаст"):
            with self.subTest(text=text):
                self.assertEqual(bait._text_signals(text), (False, False))

    def test_usernames(self):
        self.assertEqual(bait._TELEGRAM_USERNAME.findall(
            "https://t.me/photo18plustut @some_one mail@example.com t.me/+AbCdEf"), ["photo18plustut", "some_one"])
        self.assertTrue(bait._BAIT_USERNAME.search("photo18plustut"))
        for name in ("ivan2018", "dev_notes", "slivki_shop"):
            self.assertFalse(bait._BAIT_USERNAME.search(name), name)


class NameTests(unittest.TestCase):
    def test_raid_names_are_recognized(self):
        for name, _ in RAID:
            with self.subTest(name=name):
                self.assertTrue(bait.has_decorated_name(name))
                self.assertTrue(bait.has_female_name(name))

    def test_ordinary_names_are_not(self):
        for name in ("Иван Петров", "Alex", "илюша", "dev 🚀", "❤️", ""):
            with self.subTest(name=name):
                self.assertFalse(bait.has_decorated_name(name))
                self.assertFalse(bait.has_female_name(name))

    def test_blacklist_tokens_with_emoji_and_digits(self):
        for name in ("🎀 Аня", "Аня 💖🎀", "🎀", "Anna 18+", "cam4 girl"):
            with self.subTest(name=name):
                self.assertFalse(check_name_for_violations(name))
        for name in ("Camaro", "Anna 18", "118+2"):
            with self.subTest(name=name):
                self.assertTrue(check_name_for_violations(name))


class BaitModerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bait.clear()
        cache.clear_all_caches()
        recent_messages.clear_recent_messages()
        self.addCleanup(bait.clear)
        self.addCleanup(cache.clear_all_caches)
        self.addCleanup(recent_messages.clear_recent_messages)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = bot_names.BotNameStore(Path(directory.name) / "names.json")
        self.profile = SimpleNamespace(bio=None, personal_chat=None)
        self.bot = AsyncMock()
        self.channels = {}
        self.bot.get_chat.side_effect = lambda chat_id: self.channels.get(chat_id) if isinstance(chat_id, str) else self.profile
        self.bot.get_user_personal_chat_messages.return_value = []
        self.bot.get_user_profile_photos.return_value = SimpleNamespace(photos=[])
        self.members = {}

        async def member(user_id):
            return self.members.setdefault(user_id, SimpleNamespace(
                id=1, user_id=user_id, reputation_points=0, messages_count=0, violations_count_spam=0))

        async def update(user_id, **changes):
            target = await member(user_id)
            for name, delta in changes.items():
                setattr(target, name, getattr(target, name) + delta)

        for patcher in (
            patch.object(group_events, "retrieve_or_create_member", new=member),
            patch.object(group_events, "retrieve_tgmember",
                         new=AsyncMock(return_value=SimpleNamespace(status="member"))),
            patch.object(group_events, "queue_member_update", new=update),
            patch.object(strikes, "queue_member_update", new=update),
            patch.object(strikes, "retrieve_or_create_member", new=member),
            patch.object(group_events, "ruspam_predict", return_value=False),
            patch.object(bot_names, "store", self.store),
            patch.object(config.spam, "bait_enabled", True),
            patch.object(config.spam, "bait_action", "strike"),
            patch.object(config.spam, "autoban_enabled", True),
            patch.object(type(config.groups), "is_linked_channel", side_effect=lambda cid: cid == -100321),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def message(self, user_id, name, text, comment=True):
        now = datetime.now(timezone.utc)
        post = Message(
            message_id=1000, date=now, chat=Chat(id=CHAT, type="supergroup"), text="post",
            forward_origin=MessageOriginChannel(
                date=now - timedelta(minutes=2), chat=Chat(id=-100321, type="channel"), message_id=1),
        )
        return Message(
            message_id=user_id, date=now, chat=Chat(id=CHAT, type="supergroup", title="Group"),
            from_user=User(id=user_id, is_bot=False, first_name=name), text=text,
            reply_to_message=post if comment else None,
        ).as_(self.bot)

    async def send(self, user_id, name, text, **kwargs):
        recent_messages.track_recent_message(CHAT, user_id, user_id)
        await group_events.on_user_message(self.message(user_id, name, text, **kwargs))

    def banned(self):
        return sorted(call.kwargs["user_id"] for call in self.bot.ban_chat_member.await_args_list)

    def reputation(self):
        return [self.members[i].reputation_points for i in sorted(self.members)]

    async def test_raid_is_removed_and_struck_including_first_accounts(self):
        for user_id, (name, text) in enumerate(RAID, 1):
            await self.send(user_id, name, text)
        # The first earned +1 before the wave was visible; the second repeated its text
        self.assertEqual(self.reputation(), [-19, -10, -20, -20, -20])
        self.assertEqual(self.banned(), [])
        cleaned = {mid for call in self.bot.delete_messages.await_args_list for mid in call.args[1]}
        self.assertEqual(cleaned, {1})  # the rest are deleted as they arrive

    async def test_concurrent_raid_strikes_each_account_once(self):
        await asyncio.gather(*(self.send(i, *account) for i, account in enumerate(RAID, 1)))
        self.assertTrue(all(rep in (-10, -19, -20) for rep in self.reputation()), self.reputation())

    async def test_repeated_strikes_end_in_ban(self):
        self.profile.bio = PHOTO_BIO
        for expected in ([], [], [1]):
            await self.send(1, "Аня ❤️", "ну и правильно сделали")
            self.assertEqual(self.banned(), expected)

    async def test_single_decorated_newcomer_is_left_alone(self):
        await self.send(1, "Аня ❤️", "ну и правильно сделали")
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.delete_messages.assert_not_awaited()

    async def test_bio_from_bug_report_is_enough_without_decorated_name(self):
        self.profile.bio = PHOTO_BIO
        await self.send(1, "Alex", "ну и правильно сделали")
        self.assertEqual(self.reputation(), [-20])

    async def test_neutral_link_to_explicit_channel_is_followed(self):
        self.profile.bio = "смотри сторис 👇 t.me/anya_life"
        self.channels["@anya_life"] = SimpleNamespace(
            type="channel", title="Аня", description="Интим фото", photo=None)
        await self.send(1, "Alex", "ну и правильно сделали")
        self.assertLess(self.reputation()[0], 0)

    async def test_nsfw_photo_in_personal_channel_is_found(self):
        self.profile.personal_chat = SimpleNamespace(title="Аня", username="anya_life")
        photo = [SimpleNamespace(file_unique_id="post", file_id="post")]
        self.bot.get_user_personal_chat_messages.return_value = [
            SimpleNamespace(text=None, caption=None, photo=photo)]
        cache.cache_nsfw_result(1, "post", "hard")
        await self.send(1, "Alex", "ну и правильно сделали")
        self.assertEqual(self.reputation(), [-10])

    async def test_explicit_avatar_costs_reputation_on_every_message(self):
        cache.mark_nsfw_profile_checked(1, "hard")
        with patch.object(type(config.groups), "is_main_group", return_value=True), \
             patch("middlewares.recent_messages.retrieve_tgmember",
                   new=AsyncMock(return_value=SimpleNamespace(status="member"))):
            for _ in range(5):
                await RecentMessagesMiddleware()(AsyncMock(), self.message(1, "Иван", "привет"), {})
        self.assertEqual(self.reputation(), [-50])
        self.assertEqual(self.banned(), [1])

    async def test_not_a_bot_button_unbans_and_restores_reputation(self):
        self.members[1] = SimpleNamespace(
            user_id=1, reputation_points=-60, messages_count=0, violations_count_spam=3)
        call = SimpleNamespace(
            data=f"notbot_{CHAT}_1", bot=self.bot, answer=AsyncMock(), from_user=SimpleNamespace(id=config.bot.owner),
            message=SimpleNamespace(html_text="log", edit_text=AsyncMock()))
        with patch.object(callbacks, "retrieve_or_create_member", new=strikes.retrieve_or_create_member), \
             patch.object(callbacks, "queue_member_update", new=strikes.queue_member_update):
            await callbacks.callback_not_a_bot(call)
        self.bot.unban_chat_member.assert_awaited_once_with(CHAT, 1, only_if_banned=True)
        self.assertEqual((self.members[1].reputation_points, self.members[1].violations_count_spam), (0, 0))

    async def test_developer_with_channel_and_link_is_left_alone(self):
        self.profile.bio = "Backend dev, https://github.com/someone"
        self.profile.personal_chat = SimpleNamespace(title="Заметки разработчика", username="devnotes")
        for user_id, name in ((1, "Иван"), (2, "Анна")):
            await self.send(user_id, name, f"нормальный комментарий {user_id}")
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.delete_messages.assert_not_awaited()

    async def test_wave_of_ordinary_newcomers_is_left_alone(self):
        for user_id in range(1, 8):
            await self.send(user_id, f"Иван{user_id}", "поддерживаю полностью")
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_log_mode_only_reports(self):
        with patch.object(config.spam, "bait_action", "log"):
            for user_id, (name, text) in enumerate(RAID, 1):
                await self.send(user_id, name, text)
        self.assertEqual(self.reputation(), [1] * 5)
        self.bot.delete_messages.assert_not_awaited()
        self.assertTrue(self.bot.send_message.await_count)

    async def test_exempt_user_survives_wave(self):
        await self.store.exempt(1)
        for user_id, (name, text) in enumerate(RAID, 1):
            await self.send(user_id, name, text)
        self.assertEqual(self.reputation(), [1, -10, -20, -20, -20])

    async def test_failed_photo_check_is_not_cached_as_clean(self):
        photo = SimpleNamespace(file_unique_id="p", file_id="f")
        self.bot.get_user_profile_photos.return_value = SimpleNamespace(photos=[[photo]])
        self.bot.get_file.side_effect = TelegramNetworkError(method=GetFile(file_id="f"), message="offline")
        with self.assertLogs("handlers.group_events", level="ERROR"):
            await self.send(1, "Иван", "обычный комментарий")
        self.assertIsNone(cache.get_cached_nsfw_profile_result(1))

    async def test_explicit_older_profile_photo_is_found(self):
        photos = [[SimpleNamespace(file_unique_id=i, file_id=i)] for i in ("new", "old")]
        self.bot.get_user_profile_photos.return_value = SimpleNamespace(photos=photos)
        cache.cache_nsfw_result(1, "new", "none")
        cache.cache_nsfw_result(1, "old", "hard")
        await self.send(1, "Иван", "обычный комментарий")
        self.assertEqual(cache.get_cached_nsfw_profile_result(1), "hard")
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_photo_bytes_are_decoded_and_small_size_is_downloaded(self):
        sizes = [SimpleNamespace(file_unique_id=str(s), file_id=str(s), width=s, height=s) for s in (160, 320, 640)]
        data = io.BytesIO()
        Image.new("RGB", (320, 320)).save(data, "PNG")
        self.bot.download_file.return_value = data
        scores = {"Normal": 1.0, "Anime Picture": 0.0, "Hentai": 0.0, "Pornography": 0.0, "Enticing or Sensual": 0.0}
        with patch.object(group_events, "nsfw_predict", Mock(return_value=scores)):
            level, _ = await group_events._classify_photo(self.bot, 1, sizes)
        self.assertEqual(level, "none")
        self.bot.get_file.assert_awaited_once_with("320")


class FilterOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_messages_do_not_trigger_permission_lookups(self):
        bot = AsyncMock()
        message = Message(
            message_id=1, date=datetime.now(timezone.utc), text="обычное сообщение",
            chat=Chat(id=CHAT, type="supergroup"), from_user=User(id=1, is_bot=False, first_name="A"),
        ).as_(bot)
        with patch.object(type(config.groups), "is_main_group", return_value=True):
            for router in (admin_actions.router, personal_actions.router):
                for handler in router.message.handlers:
                    await handler.check(message, bot=bot)
        bot.get_chat_member.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
