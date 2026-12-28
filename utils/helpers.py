"""
Utility helper functions.
"""
import datetime
import html
import logging
from typing import Optional

import psutil
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message
from aiogram.enums import ContentType

from config import config
from utils.localization import get_string


def get_message_text(message: Message) -> Optional[str]:
    """
    Extract text content from a message.
    
    Handles both regular text messages and captions on media.
    
    Args:
        message: The message to extract text from
        
    Returns:
        The message text/caption or None if no text content
    """
    if message.content_type == ContentType.TEXT:
        return message.text
    elif message.content_type in (
        ContentType.PHOTO, 
        ContentType.DOCUMENT, 
        ContentType.VIDEO,
        ContentType.ANIMATION,
        ContentType.AUDIO,
        ContentType.VOICE,
        ContentType.VIDEO_NOTE,
        ContentType.PAID_MEDIA,
        ContentType.LIVE_PHOTO
    ):
        return message.caption

    parts = []
    if message.content_type == ContentType.POLL:
        poll = message.poll
        parts = [poll.question, poll.description, *(option.text for option in poll.options), poll.explanation]
    elif message.content_type == ContentType.VENUE:
        parts = [message.venue.title, message.venue.address]
    elif message.content_type == ContentType.CHECKLIST:
        parts = [message.checklist.title, *(task.text for task in message.checklist.tasks)]
    return "\n".join(part for part in parts if part) or None


def has_extra_content(message: Message) -> bool:
    """Whether a command message carries more than the bare command."""
    return message.text is None or len(message.text.split()) > 1


def user_mention(from_user) -> str:
    """Generate user mention HTML."""
    name = html.escape(from_user.full_name or str(from_user.id))
    return f'{name} (<a href="tg://user?id={from_user.id}">id{from_user.id}</a>)'


def escape_html(value: object) -> str:
    """Escape external text before embedding it in Telegram HTML."""
    return html.escape(str(value), quote=True)


def user_mention_by_id(user_id: int) -> str:
    """Generate clickable user link from user_id only."""
    return f'<a href="tg://user?id={user_id}">{user_id}</a>'


def generate_log_message(
    message: str,
    log_type: str = "default",
    chat_title: Optional[str] = None
) -> str:
    """
    Generate formatted log message.
    
    Args:
        message: Log message content
        log_type: Type of log (e.g., "ban", "mute", "spam")
        chat_title: Name of the chat (for multi-group support)
    """
    now = datetime.datetime.now()
    current_time = now.strftime("%H:%M:%S")

    log_message = f"🕥 <i>{current_time}</i> "
    
    if chat_title:
        log_message += f"[<b>{escape_html(chat_title)}</b>] "
    
    log_message += f"<b>[{escape_html(log_type.upper())}]</b> "
    log_message += message

    return log_message


async def write_log(
    bot,
    message: str,
    log_type: str = "default",
    chat_title: Optional[str] = None
):
    """
    Write log message to logs channel.
    
    Args:
        bot: Bot instance
        message: Log message content
        log_type: Type of log
        chat_title: Name of the chat (for multi-group support)
    """
    try:
        return await bot.send_message(
            config.groups.logs,
            generate_log_message(message, log_type, chat_title)
        )
    except TelegramAPIError:
        # The logs chat is rate limited during raids; moderation must go on
        logging.getLogger(__name__).exception("Failed to write to the logs chat")
        return None


def get_restriction_time(string: str) -> Optional[int]:
    """
    Get user restriction time in seconds. Russian units work too ("2ч").

    Args:
        string: Time string (e.g., "2h", "1d", "30m")

    Returns:
        Number of seconds or None if invalid format
    """
    if len(string) < 2:
        return None

    letter = string[-1].lower()
    try:
        number = int(string[:-1])
    except (TypeError, ValueError):
        return None
    else:
        if number <= 0:
            return None
        if letter in "mм":
            return 60 * number
        elif letter in "hч":
            return 3600 * number
        elif letter in "dд":
            return 86400 * number
        else:
            return None


def get_report_comment(
    message_date: datetime.datetime,
    message_id: int,
    chat_id: int,
    report_message: Optional[str] = None,
    chat_title: Optional[str] = None,
    reporter = None
) -> str:
    """
    Generate report message for admins.
    
    Args:
        message_date: Date of the reported message
        message_id: ID of the reported message
        chat_id: ID of the chat where message was sent
        report_message: Optional note from reporter
        chat_title: Name of the chat (for multi-group support)
        reporter: User object of the reporter (from_user)
    """
    # build header with chat name if provided
    header = ""
    if chat_title:
        header = f"🟢 <b>{escape_html(chat_title)}</b>\n\n"
    
    # pass variables directly to get_string for Fluent interpolation
    msg = header + get_string(
        "report_message",
        date=message_date.strftime(get_string("report_date_format")),
        chat_id=get_url_chat_id(chat_id),
        msg_id=message_id
    )

    # Add reporter info
    if reporter:
        msg += get_string("report_from", reporter=user_mention(reporter))

    if report_message:
        msg += get_string("report_note", note=escape_html(report_message))
    return msg


def get_url_chat_id(chat_id: int) -> int:
    """
    Convert chat_id for t.me links.

    This transforms the chat_id to work with https://t.me/c/{chat_id}/{msg_id} links.
    """
    return abs(chat_id + 1_000_000_000_000)


def remove_prefix(text: str, prefix: str) -> str:
    """Remove prefix from text if present."""
    if text.startswith(prefix):
        return text[len(prefix):]
    return text


def get_cpu_freq():
    """Get CPU frequency."""
    try:
        freq = psutil.cpu_freq()
        return freq.max if freq and freq.max > 0 else "N/A"
    except Exception:
        return "N/A"
