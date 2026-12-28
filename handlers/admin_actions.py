"""
Admin action handlers (ban, unban, etc.).
"""
import logging
import re
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from aiogram import Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import ChatPermissions, Message

from config import config
from db.models import Member
from services import avatars, raid, stats, strikes, usernames
from services.cache import invalidate_nsfw_cache, retrieve_or_create_member
from services.reactions import ban_member, lift_restrictions, restrict_member, unban_member
from filters import MemberCanRestrictFilter, InMainGroups, IsOwnerFilter
from utils import escape_html, get_restriction_time, get_string, MemberStatus, user_mention, user_mention_by_id

router = Router(name="admin_actions")
logger = logging.getLogger(__name__)

_MAX_MUTE_SECONDS = 365 * 86400  # Telegram treats more than 366 days as forever
_MAX_RAID_SECONDS = 86400


def _replied_user(message: Message):
    """Author of the replied-to message; channel posts and channel authors have none.

    A comment without an explicit reply still "replies" to the channel post.
    """
    reply = message.reply_to_message
    if reply is None or reply.is_automatic_forward or reply.sender_chat is not None:
        return None
    return reply.from_user


def _wants_everywhere(command: CommandObject) -> bool | None:
    """"all" after !ban or !unban; None leaves the choice to the config."""
    return True if (command.args or "").strip().lower() in ("all", "все", "везде") else None


def _format_duration(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    parts = ((days, "д"), (hours, "ч"), (minutes, "мин"))
    return " ".join(f"{value} {unit}" for value, unit in parts if value)


_USER_ID = re.compile(r"(?:id)?(\d{1,19})", re.IGNORECASE)  # the logs show "id123"
_USERNAME = re.compile(r"(?:@|(?:https?://)?t\.me/)?([a-z]\w{3,31})/?", re.IGNORECASE)


@router.message(
    InMainGroups(),
    Command("ban", prefix="!/"),
    MemberCanRestrictFilter()
)
async def cmd_ban(message: Message, command: CommandObject) -> None:
    """Ban a user (reply to their message)."""
    if _replied_user(message) is None:
        await message.reply(get_string("error_no_reply"))
        return

    # admins cannot be banned
    user = await message.bot.get_chat_member(
        message.chat.id,
        message.reply_to_message.from_user.id
    )
    if user.status in MemberStatus.admin_statuses():
        await message.reply(get_string("error_ban_admin"))
        return

    # remove admin's command
    await message.delete()

    # ban
    await ban_member(message.bot,
        chat_id=message.chat.id,
        user_id=message.reply_to_message.from_user.id,
        everywhere=_wants_everywhere(command)
    )

    await message.reply_to_message.reply(get_string("resolved_ban"))


@router.message(
    InMainGroups(),
    Command("unban", prefix="!/"),
    MemberCanRestrictFilter()
)
async def cmd_unban(message: Message, command: CommandObject) -> None:
    """Unban a user (reply to their message)."""
    if _replied_user(message) is None:
        await message.reply(get_string("error_no_reply"))
        return

    # admins cannot be unbanned
    user = await message.bot.get_chat_member(
        message.chat.id,
        message.reply_to_message.from_user.id
    )
    if user.status in MemberStatus.admin_statuses():
        await message.reply(get_string("error_ban_admin"))
        return

    # remove admin's command
    await message.delete()

    # unban
    await unban_member(
        message.bot, message.chat.id, message.reply_to_message.from_user.id,
        everywhere=_wants_everywhere(command)
    )

    await message.reply_to_message.reply(get_string("resolved_unban"))


@router.message(InMainGroups(), Command("mute", "мут", prefix="!/"), MemberCanRestrictFilter())
async def cmd_mute(message: Message, command: CommandObject) -> None:
    """Forbid a user to write for a while (reply to their message)."""
    user = _replied_user(message)
    if user is None:
        await message.reply(get_string("error_no_reply"))
        return
    seconds = get_restriction_time((command.args or "").strip())
    if seconds is None or seconds > _MAX_MUTE_SECONDS:
        await message.reply("Укажите срок: <code>!mute 30m</code>, <code>!mute 2h</code> или <code>!mute 7d</code>.")
        return
    role = await message.bot.get_chat_member(message.chat.id, user.id)
    if role.status in MemberStatus.admin_statuses():
        await message.reply("Админа замутить нельзя.")
        return

    await restrict_member(
        message.bot, chat_id=message.chat.id, user_id=user.id,
        permissions=ChatPermissions(can_send_messages=False),
        until_date=datetime.now(timezone.utc) + timedelta(seconds=seconds),
    )
    with suppress(TelegramBadRequest):
        await message.delete()
    await message.reply_to_message.reply(f"🤐 {user_mention(user)} молчит {_format_duration(seconds)}.")


@router.message(InMainGroups(), Command("unmute", "размут", prefix="!/"), MemberCanRestrictFilter())
async def cmd_unmute(message: Message) -> None:
    """Let a muted user write again (reply to their message)."""
    user = _replied_user(message)
    if user is None:
        await message.reply(get_string("error_no_reply"))
        return
    role = await lift_restrictions(message.bot, message.chat.id, user.id, unban=False)
    if role is None or role.status != "restricted":
        await message.reply("Этот пользователь не в муте.")
        return
    with suppress(TelegramBadRequest):
        await message.delete()
    await message.reply_to_message.reply(f"🗣 {user_mention(user)} снова может писать.")


@router.message(InMainGroups(), Command("raid", "рейд", prefix="!/"), MemberCanRestrictFilter())
async def cmd_raid(message: Message, command: CommandObject) -> None:
    """Let only members with enough reputation write for a while."""
    chat_id, argument = message.chat.id, (command.args or "").strip().lower()
    if argument in ("off", "stop", "стоп", "выкл"):
        await message.reply("🛡 Режим рейда выключен." if raid.stop(chat_id) else "Режим рейда и так выключен.")
        return
    if not argument:
        left = raid.seconds_left(chat_id)
        await message.reply(
            (f"🛡 Режим рейда включён, осталось {_format_duration(left)}." if left else "Режим рейда выключен.")
            + "\n<code>!raid 30m</code> включает, <code>!raid off</code> выключает."
        )
        return
    seconds = get_restriction_time(argument)
    if seconds is None or seconds > _MAX_RAID_SECONDS:
        await message.reply("Укажите срок не больше суток: <code>!raid 30m</code> или <code>!raid 2h</code>.")
        return
    raid.start(chat_id, seconds)
    await message.answer(
        f"🛡 <b>Режим рейда на {_format_duration(seconds)}.</b>\n"
        f"Писать могут только участники с репутацией от {config.spam.raid_rep_threshold}."
    )


@router.message(IsOwnerFilter(), Command("stats", "стата", prefix="!/"))
async def cmd_stats(message: Message, command: CommandObject) -> None:
    """Show what moderation removed lately (owner only, works in PM and groups)."""
    days = _parse_count(command, default=7, max_val=90)
    removals, actions = await stats.summary(days)
    lines = [f"📊 <b>Модерация за {days} дн.</b>\n", f"<b>Срабатываний: {sum(count for _, count in removals)}</b>"]
    lines += [f"{escape_html(kind)}: {count}" for kind, count in removals]
    lines += ["", *(f"{escape_html(kind)}: {count}" for kind, count in actions.items())]
    await message.reply("\n".join(lines))


async def _find_target(message: Message, command: CommandObject) -> tuple[int | None, str | None]:
    """Return (user id, error) for an ID, @username, name mention or reply."""
    for entity in message.entities or []:
        if entity.type == "text_mention" and entity.user is not None:
            return entity.user.id, None
    argument = (command.args or "").strip()
    if not argument:
        reply = message.reply_to_message
        if reply is not None and reply.from_user is not None and not reply.is_automatic_forward:
            return reply.from_user.id, None
        return None, (
            "<b>Использование:</b>\n<code>!purify 123456789</code>\n<code>!purify @username</code>\n"
            "или ответом на сообщение пользователя."
        )
    if match := _USER_ID.fullmatch(argument):
        return int(match.group(1)), None
    if match := _USERNAME.fullmatch(argument):
        user_id = await usernames.resolve(match.group(1))
        if user_id is not None:
            return user_id, None
        return None, (
            f"Не знаю, кто такой @{escape_html(match.group(1))}: Telegram не даёт ботам искать людей по юзернейму, "
            "а при мне он ещё не писал. Укажите ID, он есть в логах."
        )
    return None, "Не понял, кого очищать. Нужен ID или @username."


@router.message(IsOwnerFilter(), Command("purify", prefix="!/"))
async def cmd_purify(message: Message, command: CommandObject) -> None:
    """Unban and unmute a user in every main group (owner only, works in PM and groups)."""
    user_id, error = await _find_target(message, command)
    if user_id is None:
        await message.reply(error)
        return

    user, lines, lifted = None, [], False
    for chat_id in config.groups.main:
        title = str(chat_id)
        try:
            title = (await message.bot.get_chat(chat_id)).title or title
            role = await lift_restrictions(message.bot, chat_id, user_id)
        except TelegramAPIError as exc:
            logger.exception("Failed to purify user %s in chat %s", user_id, chat_id)
            result = f"❌ {escape_html(exc.message)}"
        else:
            if role is None:
                result = "не найден"
            else:
                user = role.user
                result = {"kicked": "✅ разбанен", "restricted": "✅ ограничения сняты"}.get(
                    role.status, "не был ограничен")
                lifted = lifted or role.status in ("kicked", "restricted")
        lines.append(f"{escape_html(title)}: {result}")

    if user is not None:
        # Otherwise the next small violation would ban them again
        await strikes.clear_strikes(user_id)
        await avatars.forget(user_id)
        invalidate_nsfw_cache(user_id)
        member = await retrieve_or_create_member(user_id)
        lines.append(f"\nРепутация: {member.reputation_points}, спам-нарушения сброшены.")
        if lifted and config.reactions.enabled and member.reputation_points < config.reactions.rep_threshold:
            lines.append(f"Реакции откроются с {config.reactions.rep_threshold} репутации.")
    who = user_mention(user) if user is not None else user_mention_by_id(user_id)
    await message.reply(f"🧼 <b>Очищение:</b> {who}\n\n" + "\n".join(lines))


def _parse_count(command: CommandObject, default: int = 10, max_val: int = 50) -> int:
    """Parse count argument from command, with bounds."""
    if not command.args:
        return default
    try:
        count = int(command.args.strip())
        return max(1, min(count, max_val))
    except ValueError:
        return default


@router.message(
    IsOwnerFilter(),
    Command("top_violators_profanity", prefix="!/")
)
async def cmd_top_violators_profanity(message: Message, command: CommandObject) -> None:
    """
    Show top profanity violators (owner only, works in PM and groups).
    
    Usage: /top_violators_profanity [count]
    Default count: 10, Max: 50
    """
    count = _parse_count(command)
    
    # query db
    violators = await Member.objects.filter(
        violations_count_profanity__gt=0
    ).order_by("-violations_count_profanity").limit(count).all()
    
    if not violators:
        await message.reply("🧼 Нарушителей не найдено")
        return
    
    # build response
    lines = [f"🤬 <b>Топ-{len(violators)} нарушителей (мат):</b>\n"]
    
    for i, member in enumerate(violators, 1):
        lines.append(
            f"{i}. {user_mention_by_id(member.user_id)} — "
            f"<b>{member.violations_count_profanity}</b> нарушений"
        )
    
    await message.reply("\n".join(lines))


@router.message(
    IsOwnerFilter(),
    Command("top_violators_spam", prefix="!/")
)
async def cmd_top_violators_spam(message: Message, command: CommandObject) -> None:
    """
    Show top spam violators (owner only, works in PM and groups).
    
    Usage: /top_violators_spam [count]
    Default count: 10, Max: 50
    """
    count = _parse_count(command)
    
    # query db
    violators = await Member.objects.filter(
        violations_count_spam__gt=0
    ).order_by("-violations_count_spam").limit(count).all()
    
    if not violators:
        await message.reply("🧼 Нарушителей не найдено")
        return
    
    # build response
    lines = [f"📨 <b>Топ-{len(violators)} нарушителей (спам):</b>\n"]
    
    for i, member in enumerate(violators, 1):
        lines.append(
            f"{i}. {user_mention_by_id(member.user_id)} — "
            f"<b>{member.violations_count_spam}</b> нарушений"
        )

    await message.reply("\n".join(lines))
