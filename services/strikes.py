"""Reputation strikes: repeated bot behaviour ends in a ban, a single hit never does."""
import logging

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import config
from services import bot_names, stats
from services.cache import queue_member_update, retrieve_or_create_member
from services.recent_messages import ban_and_cleanup, delete_recent_messages
from utils import escape_html, generate_log_message, user_mention

logger = logging.getLogger(__name__)


async def is_exempt(user_id: int) -> bool:
    """Whether a moderator marked this account as not a bot."""
    try:
        return await bot_names.store.is_exempt(user_id)
    except (OSError, ValueError):
        logger.exception("Cannot read bot exemptions")
        return True  # never punish someone a moderator may have cleared


async def strike(
    bot, chat, user, points: int, label: str, details: str, *,
    message_id: int | None = None, count: bool = True,
) -> bool:
    """Take reputation, remove recent messages, ban at the floor. Returns True if banned."""
    if count:
        stats.record(label)
    await queue_member_update(user.id, violations_count_spam=1, reputation_points=-points)
    member = await retrieve_or_create_member(user.id)
    reputation = member.reputation_points

    banned = False
    try:
        if config.spam.autoban_enabled and reputation <= config.spam.strike_ban_reputation:
            await ban_and_cleanup(bot, chat.id, user.id)
            banned = True
        else:
            await delete_recent_messages(bot, chat.id, user.id, exclude_message_id=message_id)
    except TelegramAPIError:
        logger.exception("Failed to enforce a strike against user %s", user.id)

    text = (
        f"{details}\n\n<i>Автор:</i> {user_mention(user)}\n"
        f"<i>Репутация:</i> {reputation} (−{points}), бан при {config.spam.strike_ban_reputation}"
    )
    if banned:
        text += "\n<b>Забанен: репутация слишком низкая.</b>"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Это не бот" + (" (разбанить)" if banned else ""),
        callback_data=f"notbot_{chat.id}_{user.id}",
    )]])
    try:
        await bot.send_message(
            config.groups.logs, generate_log_message(text, label, chat.title), reply_markup=keyboard,
        )
    except TelegramAPIError:
        logger.exception("Failed to log a strike against user %s", user.id)
    return banned


async def clear_strikes(user_id: int) -> None:
    """Give a wrongly punished member a clean start."""
    member = await retrieve_or_create_member(user_id)
    if member.reputation_points < 0 or member.violations_count_spam:
        await queue_member_update(
            user_id,
            reputation_points=max(0, -member.reputation_points),
            violations_count_spam=-member.violations_count_spam,
        )


def format_signals(text: str | None, signals) -> str:
    return (
        f"{escape_html(text or '[ранее отправленные сообщения]')}\n\n"
        f"<i>Признаки ({signals.score}):</i> {escape_html(', '.join(signals.reasons))}"
    )
