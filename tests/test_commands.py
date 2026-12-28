"""Commands through the dispatcher: moderation of extra content, /report, !unban, !purify."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import databases
import sqlalchemy
from aiogram import Dispatcher
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import CommandObject
from aiogram.types import (
    Chat, Location, Message, PhotoSize, Poll, PollOption, User, Venue, Voice,
)

from config import config
from db.models import KnownUsername, Member
from handlers import admin_actions, group_events, user_actions
from services import cache, reactions, reports, strikes, usernames

CHAT = -100123
PHOTO = [PhotoSize(file_id="p", file_unique_id="p", width=9, height=9)]


def poll(question):
    return Poll(
        id="1", question=question, options=[PollOption(persistent_id="1", text="да", voter_count=0)],
        total_voter_count=0, is_closed=False, is_anonymous=True, type="regular",
        allows_multiple_answers=False, allows_revoting=False, members_only=False,
    )


class CommandModerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.bot.id = 999
        self.bot.me.return_value = SimpleNamespace(username="samurai_bot")
        self.member = SimpleNamespace(
            id=1, user_id=5, reputation_points=16, messages_count=1, violations_count_spam=0)
        for patcher in (
            patch.object(config.groups, "_main_set", {CHAT}),
            patch.object(config.nsfw, "enabled", False),
            patch.object(config.spam, "burst_enabled", False),
            patch.object(config.spam, "bait_enabled", False),
            patch.object(config.spam, "allow_media_threshold", 15),
            patch.object(config.spam, "links_rep_threshold", 20),
            patch.object(group_events, "retrieve_or_create_member", new=AsyncMock(return_value=self.member)),
            patch.object(group_events, "retrieve_tgmember",
                         new=AsyncMock(return_value=SimpleNamespace(status="member"))),
            patch.object(group_events, "queue_member_update", new=AsyncMock()),
            patch.object(group_events, "write_log", new=AsyncMock()),
            patch.object(group_events, "ruspam_predict", return_value=False),
            patch.object(group_events.random, "random", return_value=0.1),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def message(self, **content):
        if "text" in content and "t.me" in content["text"]:
            offset = content["text"].index("t.me")
            content["entities"] = [{"type": "url", "offset": offset, "length": len(content["text"]) - offset}]
        return Message(
            message_id=10, date=datetime.now(timezone.utc), chat=Chat(id=CHAT, type="supergroup", title="t"),
            from_user=User(id=5, is_bot=False, first_name="X"), **content,
        ).as_(self.bot)

    def sent(self):
        return [type(call.args[0]).__name__ for call in self.bot.await_args_list]

    async def test_command_does_not_shield_an_ad(self):
        for handler in (group_events.on_bu, group_events.on_rules, group_events.on_me):
            self.bot.reset_mock()
            await handler(self.message(text="!бу купи t.me/x"))
            self.assertEqual(self.sent(), ["DeleteMessage"])

    async def test_bare_command_still_answers(self):
        await group_events.on_bu(self.message(text="!бу"))
        self.assertEqual(self.sent(), ["SendMessage"])

    async def test_command_as_photo_caption_follows_the_media_rule(self):
        self.member.reputation_points = 0
        await group_events.on_bu(self.message(photo=PHOTO, caption="!бу"))
        self.assertEqual(self.sent(), ["DeleteMessage"])

    async def test_commands_still_work_through_the_dispatcher(self):
        dispatcher = Dispatcher()
        dispatcher.message.register(group_events.on_bu)
        await dispatcher.feed_raw_update(self.bot, {"update_id": 1, "message": self.message(
            text="!бу").model_dump(mode="json", exclude_none=True)})
        self.assertEqual(self.sent(), ["SendMessage"])

    async def test_voice_poll_and_venue_text_is_moderated(self):
        location = Location(latitude=1, longitude=1)
        venue = Venue(location=location, title="Скидки", address="t.me/x")
        for handler, content in (
            (group_events.on_user_message, {"poll": poll("купи t.me/x")}),
            (group_events.on_user_message, {"venue": venue, "location": location}),
            (group_events.on_user_voice, {
                "voice": Voice(file_id="v", file_unique_id="v", duration=1), "caption": "купи t.me/x",
                "caption_entities": [{"type": "url", "offset": 5, "length": 6}]}),
        ):
            self.bot.reset_mock()
            await handler(self.message(**content))
            self.assertEqual(self.sent(), ["DeleteMessage"], content)

    async def test_ordinary_poll_is_kept(self):
        await group_events.on_user_message(self.message(poll=poll("Python или Rust?")))
        self.assertEqual(self.sent(), [])

    async def test_poll_from_a_newcomer_is_removed(self):
        self.member.reputation_points = 0
        await group_events.on_user_message(self.message(poll=poll("Python или Rust?")))
        self.assertEqual(self.sent(), ["DeleteMessage"])

    async def translit(self, text):
        target = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=CHAT, type="supergroup"),
                         from_user=User(id=6, is_bot=False, first_name="Y"), text=text)
        self.bot.reset_mock()
        await group_events.on_translit(self.message(text="!рус", reply_to_message=target.as_(self.bot)))
        method = self.bot.await_args.args[0]
        return method.text, method.reply_parameters.message_id

    async def test_translit_answers_the_original_message(self):
        self.assertEqual(await self.translit("ya <3 toje"), ("🔤 я &lt;3 тоже", 9))
        text, message_id = await self.translit("уже по-русски")
        self.assertIn("нечего переводить", text)
        self.assertEqual(message_id, 10)
        self.assertEqual((await self.translit("eto huy"))[0], "🔤 это х**")

    async def test_rejected_report_with_text_goes_on_to_moderation(self):
        with self.assertRaises(SkipHandler):
            await user_actions.cmd_report(self.message(text="/report купи t.me/x"))
        await user_actions.cmd_report(self.message(text="/report"))

    async def test_report_in_a_caption_is_delivered(self):
        reports._state_lock = asyncio.Lock()
        for state in (reports._recent_reports, reports._pending_reports,
                      reports._active_report_by_user, reports._report_users):
            state.clear()
            self.addCleanup(state.clear)
        target = SimpleNamespace(
            message_id=9, from_user=User(id=6, is_bot=False, first_name="Y"), date=datetime.now(timezone.utc),
            reply=AsyncMock(return_value=SimpleNamespace(message_id=11, delete=AsyncMock())), forward=AsyncMock(),
        )
        message = SimpleNamespace(
            text=None, caption="/report спам", reply_to_message=target, chat=Chat(id=CHAT, type="supergroup"),
            from_user=User(id=5, is_bot=False, first_name="X"), bot=self.bot, delete=AsyncMock(), reply=AsyncMock(),
        )
        self.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        with patch.object(reports.bot_names.store, "remember_report", new=AsyncMock()):
            await user_actions.cmd_report(message)
        self.assertIn("спам", self.bot.send_message.await_args.args[1])
        self.assertFalse(reports._pending_reports)

    async def test_unban_does_not_kick_current_members(self):
        message = SimpleNamespace(
            bot=self.bot, chat=SimpleNamespace(id=CHAT), delete=AsyncMock(),
            reply_to_message=SimpleNamespace(
                from_user=SimpleNamespace(id=6), reply=AsyncMock(), is_automatic_forward=None, sender_chat=None))
        self.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        await admin_actions.cmd_unban(message, CommandObject(prefix="!", command="unban"))
        self.bot.unban_chat_member.assert_awaited_once_with(chat_id=CHAT, user_id=6, only_if_banned=True)


class PurifyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = (Path(directory.name) / "test.sqlite").as_posix()
        engine = sqlalchemy.create_engine(f"sqlite:///{path}")
        self.addCleanup(engine.dispose)
        Member.ormar_config.metadata.create_all(engine)
        self.database = databases.Database(f"sqlite+aiosqlite:///{path}")
        for model in (Member, KnownUsername):
            self.addCleanup(setattr, model.ormar_config, "database", model.ormar_config.database)
            model.ormar_config.database = self.database
        await self.database.connect()
        cache._batch_lock, cache._flush_lock = asyncio.Lock(), asyncio.Lock()
        cache._pending_updates.clear()
        cache.clear_all_caches()
        usernames._stored.clear()
        await Member.objects.create(user_id=77, reputation_points=-60, violations_count_spam=4)

        self.user = User(id=77, is_bot=False, first_name="Имя", username="BeZuMeN_Do_iDeaL")
        self.roles = {CHAT: "kicked", -100456: "restricted"}
        self.bot = AsyncMock()
        self.bot.get_chat.return_value = SimpleNamespace(title="Чат")
        self.bot.get_chat_member.side_effect = lambda chat_id, user_id: SimpleNamespace(
            status=self.roles[chat_id], user=self.user)
        for patcher in (patch.object(config.groups, "main", list(self.roles)),
                        patch.object(reactions, "_bot", None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.database.disconnect()
        cache._pending_updates.clear()
        cache.clear_all_caches()
        usernames._stored.clear()

    async def purify(self, args=None, reply=None):
        message = SimpleNamespace(bot=self.bot, entities=None, reply_to_message=reply, reply=AsyncMock())
        await admin_actions.cmd_purify(message, CommandObject(prefix="!", command="purify", args=args))
        return message.reply.await_args.args[0]

    async def test_by_id_unbans_unmutes_and_clears_strikes(self):
        answer = await self.purify("77")
        self.assertIn("разбанен", answer)
        self.assertIn("ограничения сняты", answer)
        self.bot.unban_chat_member.assert_awaited_once_with(chat_id=CHAT, user_id=77, only_if_banned=True)
        call = self.bot.restrict_chat_member.await_args.kwargs
        self.assertEqual((call["chat_id"], call["user_id"]), (-100456, 77))
        self.assertTrue(all(call["permissions"].model_dump().values()))
        member = await cache.retrieve_or_create_member(77)
        self.assertEqual((member.reputation_points, member.violations_count_spam), (0, 0))

    async def test_by_username_in_any_case_once_seen(self):
        self.assertIn("Не знаю", await self.purify("@BeZuMeN_Do_iDeaL"))
        self.bot.unban_chat_member.assert_not_awaited()
        await usernames.remember(self.user)
        for argument in ("@BeZuMeN_Do_iDeaL", "bezumen_do_ideal", "https://t.me/BeZuMeN_Do_iDeaL", "id77"):
            self.bot.unban_chat_member.reset_mock()
            self.assertIn("разбанен", await self.purify(argument))
            self.bot.unban_chat_member.assert_awaited_once()

    async def test_username_moves_to_its_new_owner(self):
        await usernames.remember(self.user)
        await usernames.remember(User(id=78, is_bot=False, first_name="Z", username="bezumen_do_ideal"))
        self.assertEqual(await usernames.resolve("@BeZuMeN_Do_iDeaL"), 78)

    async def test_member_without_restrictions_is_not_touched(self):
        self.roles.update({CHAT: "member", -100456: "left"})
        self.assertIn("не был ограничен", await self.purify("77"))
        self.bot.unban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_no_argument_shows_usage_and_reply_works(self):
        self.assertIn("Использование", await self.purify())
        reply = SimpleNamespace(from_user=self.user, is_automatic_forward=None)
        self.assertIn("разбанен", await self.purify(reply=reply))


if __name__ == "__main__":
    unittest.main()
