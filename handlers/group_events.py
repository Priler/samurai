"""
Group event handlers - message processing, profanity/spam detection, reputation system.

IMPORTANT: Handler order matters in aiogram 3.x!
- Command handlers must come BEFORE catch-all message handlers
- The on_user_message handler should be LAST as it catches all text messages
"""
import asyncio
import io
import logging
import random
import re
from contextlib import suppress
from datetime import datetime
from functools import wraps
from typing import Optional

from aiohttp import ClientError
from aiogram import Router, F, Bot
from aiogram.types import (
    Message, ContentType, InlineKeyboardMarkup, InlineKeyboardButton,
    ChatMemberAdministrator, ChatMemberOwner,
    MessageOriginChannel, MessageOriginUser, MessageOriginChat, MessageOriginHiddenUser
)
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command

from PIL import Image, UnidentifiedImageError
import numpy as np
from cachetools import TTLCache

from config import config
from filters import IsOwnerFilter, InMainGroups, ThrottleFilter
from db.models import Member, Spam
from services import (
    retrieve_or_create_member, retrieve_tgmember, detect_gender,
    check_for_profanity_all, check_name_for_violations, Gender
)
from services.spam import predict as ruspam_predict, is_drug_spam, is_drug_offer
from services.nsfw import classify_explicit_content as nsfw_predict
from services.cache import (
    queue_member_update, 
    is_trusted_user,
    get_cached_nsfw_result,
    cache_nsfw_result,
    get_cached_nsfw_profile_result,
    mark_nsfw_profile_checked,
    edit_member,
    MemberData
)
from services.announcements import track_message
from services.translit import to_cyrillic
from services import avatars, bait, burst, raid, stats, strikes
from services import reactions
from services.recent_messages import delete_recent_messages, delete_message_if_present, ban_and_cleanup
from utils import (
    get_string, _random, user_mention, write_log, 
    generate_log_message, remove_prefix, get_message_text,
    MemberStatus, escape_html, has_extra_content
)

router = Router(name="group_events")


MEDIA_CONTENT_TYPES = {
    ContentType.PHOTO, ContentType.VIDEO, ContentType.AUDIO,
    ContentType.DOCUMENT, ContentType.VOICE, ContentType.VIDEO_NOTE,
    ContentType.ANIMATION, ContentType.STICKER,
    ContentType.STORY, ContentType.PAID_MEDIA, ContentType.LIVE_PHOTO,
    ContentType.POLL, ContentType.VENUE, ContentType.CHECKLIST
}

# media types only handled by on_user_media (not covered by on_user_message)
# VOICE is handled by on_user_voice separately
MEDIA_ONLY_CONTENT_TYPES = {
    ContentType.AUDIO, ContentType.VIDEO_NOTE, ContentType.ANIMATION
}


### COMMAND HANDLERS (must be before catch-all) ###

def moderate_extra_content(handler):
    """A command must not shield the text or media sent along with it, nor work in a raid."""
    @wraps(handler)
    async def wrapper(message: Message) -> None:
        if ((has_extra_content(message) or raid.is_active(message.chat.id))
                and await _process_user_message(message, count_clean_message=True)):
            return
        await handler(message)
    return wrapper


# fun command
@router.message(InMainGroups(), Command("бу", prefix="!/"))
@moderate_extra_content
async def on_bu(message: Message) -> None:
    """Fun command - bot gets 'scared'."""
    await message.reply(_random("bu-responses"))


# translit -> Cyrillic
@router.message(
    InMainGroups(),
    Command("рус", "ru", "translit", prefix="!/"),
    ThrottleFilter(interval=5, per_member=True, per_group=True)
)
@moderate_extra_content
async def on_translit(message: Message) -> None:
    """Rewrite the replied-to message, typed in Latin letters, in Cyrillic."""
    target = message.reply_to_message
    source = get_message_text(target) if target and not target.is_automatic_forward else None
    if not source:
        await message.reply("Ответьте этой командой на сообщение, написанное транслитом.")
        return

    result = to_cyrillic(source)
    if result == source:
        await message.reply("Тут нечего переводить, транслита не вижу.")
        return
    # The profanity filter reads Cyrillic better, so the bot must not spell it out
    result = re.sub(r"\w+", lambda word: (
        word.group()[0] + "*" * (len(word.group()) - 1)
        if check_for_profanity_all(word.group())[0] else word.group()
    ), result)
    with suppress(TelegramBadRequest):  # the original may be gone already
        await target.reply(f"🔤 {escape_html(result[:4000])}")


# rules (throttled per group)
@router.message(
    InMainGroups(), 
    Command("rules", "правила", prefix="!/"),
    ThrottleFilter(interval=60, per_group=True)
)
@moderate_extra_content
async def on_rules(message: Message) -> None:
    """Show chat rules (throttled per group - once per minute)."""
    await message.answer(get_string("rules-message"))


# user info
@router.message(
    InMainGroups(),
    Command("me", "я", "info", "инфо", "lvl", "лвл", "whoami", "neofetch", "fastfetch", prefix="!/"),
    ThrottleFilter(interval=60, per_member=True, per_group=True)
)
@moderate_extra_content
async def on_me(message: Message) -> None:
    """Show user info and reputation."""
    if message.reply_to_message and not message.reply_to_message.is_automatic_forward:
        user_id = message.reply_to_message.from_user.id
    else:
        user_id = message.from_user.id

    member = await retrieve_or_create_member(user_id)
    tg_member = await retrieve_tgmember(message.bot, message.chat.id, user_id)

    # censor profanity in name
    full_name = tg_member.user.full_name.strip()
    is_profanity, bad_word = check_for_profanity_all(full_name)
    if is_profanity and bad_word:
        full_name = full_name.replace(bad_word, '#' * len(bad_word))

    member_gender = detect_gender(tg_member.user.first_name)

    # level and avatar
    is_creator = tg_member.status == MemberStatus.CREATOR
    is_admin = tg_member.status in MemberStatus.admin_statuses()

    if is_creator:
        member_level = get_string("level-king")
        member_rep = get_string("rep-creator")
        member_avatar = "✖️"
    elif is_admin:
        member_level = _random("admin-roles")
        member_rep = "🛡 "
        member_avatar = random.choice(['👮', '👮‍♂️', '👮‍♀️', '🚔', '⚖️', '🤖', '😼', '⚔️'])
    else:
        member_rep = ""

        if member.messages_count < 100:
            member_level = get_string("level-noname")
        elif 100 <= member.messages_count < 500:
            member_level = get_string("level-newbie")
        elif 500 <= member.messages_count < 1000:
            member_level = get_string("level-experienced")
        elif 1000 <= member.messages_count < 2000:
            member_level = get_string("level-professional")
        elif 2000 <= member.messages_count < 3000:
            member_level = get_string("level-veteran")
        elif 3000 <= member.messages_count < 5000:
            member_level = get_string("level-master")
        else:
            member_level = get_string("level-legend")

        if member_gender == Gender.FEMALE:
            member_avatar = random.choice(['👩‍🦰', '👩', '👱‍♀️', '👧', '👩‍🦱', '🤵‍♀️', '👩‍🦳'])
        elif member_gender == Gender.MALE:
            member_avatar = random.choice(['👨‍🦳', '🧔', '🧑', '👨', '🧔‍♂️', '🧑‍🦰', '🧑‍🦱', '👨‍🦰', '👦', '🤵‍♂️'])
        else:
            member_avatar = random.choice(['🤖', '😼', '👻', '😺'])

    # rep label
    member_rep_label = ""
    if not is_creator:
        if member.reputation_points < -2000:
            member_rep_label = get_string("rep-label-wanted")
        elif -2000 <= member.reputation_points < -1000:
            member_rep_label = get_string("rep-label-dangerous")
        elif -1000 <= member.reputation_points < -500:
            member_rep_label = get_string("rep-label-shady")
        elif -500 <= member.reputation_points < 0:
            member_rep_label = get_string("rep-label-violator")
        elif 0 <= member.reputation_points < 100:
            member_rep_label = get_string("rep-label-neutral")
        elif 100 <= member.reputation_points < 500:
            member_rep_label = get_string("rep-label-good")
        elif 500 <= member.reputation_points < 1000:
            member_rep_label = get_string("rep-label-very-good")
        else:
            member_rep_label = get_string("rep-label-generous")

    answer = f"{member_avatar} <b>{escape_html(full_name)}</b>"
    answer += f"\n<b>{get_string('rep-title')}: </b>{member_level} <i> 『{member_rep}{member_rep_label} (<tg-spoiler>{member.reputation_points}</tg-spoiler>)』</i>"

    try:
        await message.reply(answer)
    except TelegramBadRequest:
        pass  # original msg was deleted


### OWNER COMMANDS ###

@router.message(
    InMainGroups(),
    IsOwnerFilter(),
    Command("spam", prefix="!")
)
async def on_spam(message: Message) -> None:
    """Mark a message as spam (owner only)."""
    if not message.reply_to_message:
        await message.reply("Чего ты от меня хочешь :3")
        return

    member = await retrieve_or_create_member(message.reply_to_message.from_user.id)
    tg_member = await retrieve_tgmember(message.bot, message.chat.id, message.reply_to_message.from_user.id)

    # get msg text
    msg_text = None
    if message.reply_to_message.content_type == ContentType.TEXT:
        msg_text = message.reply_to_message.text
    elif message.reply_to_message.content_type in (ContentType.PHOTO, ContentType.DOCUMENT, ContentType.VIDEO):
        msg_text = message.reply_to_message.caption

    if msg_text is None:
        await message.reply("Нет текста - нет спама :3")
        return

    try:
        log_msg = escape_html(msg_text)
        log_msg += f"\n\n<i>Автор:</i> {user_mention(message.reply_to_message.from_user)}"

        # create DB record
        spam_rec = await Spam.objects.create(
            message=msg_text,
            is_spam=True,
            user_id=message.reply_to_message.from_user.id,
            chat_id=message.chat.id
        )

        spam_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="❌ Это спам + заблокировать пользователя",
                callback_data=f"spam_ban_{spam_rec.id}_{message.reply_to_message.from_user.id}"
            )],
            [InlineKeyboardButton(
                text="❎ Это НЕ спам",
                callback_data=f"spam_invert_{spam_rec.id}_{member.id}"
            )],
            [InlineKeyboardButton(
                text="Убрать из БД, это тест",
                callback_data=f"spam_test_{spam_rec.id}_{member.id}"
            )]
        ])

        await message.bot.send_message(
            config.groups.logs,
            generate_log_message(log_msg, "❌ АнтиСПАМ", message.chat.title),
            reply_markup=spam_keyboard
        )

        # remove msg if not admin
        if tg_member.status not in MemberStatus.admin_statuses():
            await message.reply_to_message.delete()

        await message.reply("🫡 Сообщение помечено как спам.")
    except Exception:
        logging.getLogger(__name__).exception("Failed to mark message as spam")
        await message.reply("O_o Мда")


@router.message(InMainGroups(), IsOwnerFilter(), Command("setlvl", prefix="!"))
async def on_setlvl(message: Message) -> None:
    """Set user level (owner only)."""
    if not message.reply_to_message:
        await message.reply("Чего ты от меня хочешь :3")
        return

    try:
        value = abs(int(remove_prefix(message.text, "!setlvl")))
        if value > 100000:
            await message.reply("Что куришь, другалёк? :3")
        else:
            async with edit_member(message.reply_to_message.from_user.id) as member:
                member.messages_count = value
                member.reputation_points += value
            await message.reply("Ладно :3")
    except ValueError:
        await message.reply("O_o Мда")


@router.message(InMainGroups(), IsOwnerFilter(), Command("reward", prefix="!"))
async def on_reward(message: Message) -> None:
    """Reward reputation points (owner only)."""
    if not message.reply_to_message:
        await message.reply("Чего ты от меня хочешь :3")
        return

    try:
        points = abs(int(remove_prefix(message.text, "!reward")))
    except ValueError:
        await message.reply("O_o Мда")
        return

    if points > 100_000:
        await message.reply("Нетб :3")
    else:
        await queue_member_update(message.reply_to_message.from_user.id, reputation_points=points)
        await message.reply(f"➕ Участник чата получает <i><b>{points}</b> очков репутации.</i>")


@router.message(InMainGroups(), IsOwnerFilter(), Command("rreset", prefix="!"))
async def on_rep_reset(message: Message) -> None:
    """Reset user reputation (owner only)."""
    if not message.reply_to_message:
        await message.reply("Чего ты от меня хочешь :3")
        return

    try:
        async with edit_member(message.reply_to_message.from_user.id) as member:
            member.reputation_points = member.messages_count
        await message.reply("☯ Уровень репутации участника <i><b>сброшен</b>.</i>")
    except Exception:
        logging.getLogger(__name__).exception("Failed to reset reputation")
        await message.reply("O_o Мда")


@router.message(InMainGroups(), IsOwnerFilter(), Command("punish", prefix="!"))
async def on_punish(message: Message) -> None:
    """Punish user - remove reputation (owner only)."""
    if not message.reply_to_message:
        await message.reply("Чего ты от меня хочешь :3")
        return

    try:
        points = abs(int(remove_prefix(message.text, "!punish")))
    except ValueError:
        await message.reply("O_o Мда")
        return

    if points > 100_000:
        await message.reply("Нетб :3")
    else:
        await queue_member_update(message.reply_to_message.from_user.id, reputation_points=-points)
        await message.reply(f"➖ Участник чата теряет <i><b>{points}</b> очков репутации.</i>")


### SERVICE MESSAGE HANDLERS ###

# user join
@router.message(InMainGroups(), F.content_type == ContentType.NEW_CHAT_MEMBERS)
async def on_user_join(message: Message) -> None:
    """Remove 'user joined' service message."""
    with suppress(TelegramBadRequest):
        await message.delete()
    for joined_user in message.new_chat_members or []:
        if message.chat.type == "supergroup" and not joined_user.is_bot:
            await reactions.sync_member(message.bot, message.chat.id, joined_user.id)
        await write_log(
            message.bot,
            f"Присоединился пользователь {user_mention(joined_user)}",
            "➕ Новый участник",
            message.chat.title
        )


# voice messages (discourage)
@router.message(InMainGroups(), F.content_type == ContentType.VOICE)
async def on_user_voice(message: Message) -> None:
    """React to voice messages (discourage them)."""
    if message.from_user is None or await _process_user_message(message, count_clean_message=True):
        return
    if random.random() < 0.75:  # 75% chance
        await message.reply(_random("voice-responses"))
        await queue_member_update(message.from_user.id, reputation_points=-10)


# contacts
@router.message(InMainGroups(), F.content_type == ContentType.CONTACT)
async def on_user_contact(message: Message) -> None:
    """Delete contact messages from non-admins."""
    tg_member = await retrieve_tgmember(message.bot, message.chat.id, message.from_user.id)

    if tg_member.status not in MemberStatus.admin_statuses():
        await message.delete()


# shared locations
@router.message(InMainGroups(), F.content_type == ContentType.LOCATION)
async def on_user_location(message: Message) -> None:
    """Delete shared locations from low-rep users."""
    if message.from_user is None:
        return

    tg_member = await retrieve_tgmember(message.bot, message.chat.id, message.from_user.id)

    if tg_member.status in MemberStatus.admin_statuses():
        return

    member = await retrieve_or_create_member(message.from_user.id)

    if member.reputation_points < config.spam.links_rep_threshold:
        await message.delete()

        await queue_member_update(
            message.from_user.id,
            violations_count_spam=1,
            reputation_points=-10
        )

        stats.record("📍 Антиспам (геолокация)")
        await write_log(
            message.bot,
            f"Геолокация удалена\n\n<i>Автор:</i> {user_mention(message.from_user)}\n"
            f"<i>Репутация:</i> {member.reputation_points}",
            "📍 Антиспам (геолокация)",
            message.chat.title
        )
        await _maybe_autoban(message, member, 10, "геолокация")


# cross-chat reply restriction ("Reply in Another Chat")
async def _handle_external_reply(message: Message) -> bool:
    """
    Delete cross-chat replies from low-rep users.

    Messages sent via "Reply in Another Chat" have external_reply set.
    This covers both plain text replies and forwards containing an external reply.
    """
    if message.from_user is None:
        return False

    tg_member = await retrieve_tgmember(message.bot, message.chat.id, message.from_user.id)

    if tg_member.status in MemberStatus.admin_statuses():
        return False

    member = await retrieve_or_create_member(message.from_user.id)

    if member.reputation_points < config.spam.external_reply_rep_threshold:
        await message.delete()

        await queue_member_update(
            message.from_user.id,
            violations_count_spam=1,
            reputation_points=-10
        )

        msg_text = get_message_text(message) or "[медиа без текста]"
        stats.record("↩️ Антиспам (кросс-чат)")
        await write_log(
            message.bot,
            f"{escape_html(msg_text)}\n\n<i>Автор:</i> {user_mention(message.from_user)}",
            "↩️ Антиспам (кросс-чат)",
            message.chat.title
        )
        await _maybe_autoban(message, member, 10, "кросс-чат")
        return True
    return False


# forwards restriction
async def _handle_user_forward(message: Message) -> bool:
    """
    Delete forwards from low-rep users (anti-spam).
    
    Allowed: auto-forwards, linked channels, group members
    Blocked: external channels, non-members
    """
    # skip auto-forwards
    if message.is_automatic_forward:
        return False

    origin = message.forward_origin

    # allow forwards from linked channels
    if isinstance(origin, MessageOriginChannel):
        if config.groups.is_linked_channel(origin.chat.id):
            return False

    # allow forwards from group members
    if isinstance(origin, MessageOriginUser):
        try:
            forwarded_member = await message.bot.get_chat_member(
                message.chat.id,
                origin.sender_user.id
            )
            if forwarded_member.status not in ("left", "kicked"):
                return False
        except TelegramAPIError:
            logging.getLogger(__name__).debug(
                "Could not verify forwarded user membership", exc_info=True
            )

    # external forward - check rep
    member = await retrieve_or_create_member(message.from_user.id)
    tg_member = await retrieve_tgmember(message.bot, message.chat.id, message.from_user.id)

    # skip admins
    if tg_member.status in MemberStatus.admin_statuses():
        return False

    if member.reputation_points < config.spam.allow_forwards_threshold:
        await message.delete()
        
        await queue_member_update(
            message.from_user.id,
            reputation_points=-config.spam.forward_violation_penalty,
            violations_count_spam=1
        )
        
        # log
        forward_from = "Unknown"
        if isinstance(origin, MessageOriginUser):
            forward_from = f"👤 {escape_html(origin.sender_user.full_name)}"
        elif isinstance(origin, MessageOriginChannel):
            forward_from = f"📢 {escape_html(origin.chat.title or origin.chat.id)}"
        elif isinstance(origin, MessageOriginChat):
            forward_from = f"📢 {escape_html(origin.sender_chat.title or origin.sender_chat.id)}"
        elif isinstance(origin, MessageOriginHiddenUser):
            forward_from = f"👤 {escape_html(origin.sender_user_name)}"

        stats.record("📨 Антиспам (форвард)")
        await write_log(
            message.bot,
            f"Удалён форвард от: {forward_from}\n\n"
            f"<i>Автор:</i> {user_mention(message.from_user)}\n"
            f"<i>Репутация:</i> {member.reputation_points}",
            "📨 Антиспам",
            message.chat.title
        )
        await _maybe_autoban(message, member, config.spam.forward_violation_penalty, "форвард")
        return True
    return False


# media restriction
### CHANNEL AUTO-FORWARD (bot comments on posts) ###

# Album identifiers are unique within a chat
_commented_albums: TTLCache = TTLCache(maxsize=10000, ttl=24 * 60 * 60)


@router.message(InMainGroups(), F.is_automatic_forward)
async def on_channel_post(message: Message) -> None:
    """Reply once to each auto-forwarded post, including multi-message albums."""
    album_key = None
    if message.media_group_id is not None:
        album_key = (message.chat.id, message.media_group_id)
        if album_key in _commented_albums:
            return
        # Reserve before awaiting Telegram so concurrent attachments cannot reply.
        _commented_albums[album_key] = True

    replied = False
    try:
        await message.reply(_random("bot-comments"))
        replied = True
    except TelegramBadRequest as e:
        logging.getLogger(__name__).warning(f"Failed to reply to channel post: {e}")
    finally:
        if album_key is not None and not replied:
            # Allow a later attachment to retry after failure or cancellation.
            _commented_albums.pop(album_key, None)


### CATCH-ALL MESSAGE HANDLER (must be last!) ###

@router.message(
    InMainGroups(),
    F.content_type.in_(MEDIA_CONTENT_TYPES | {ContentType.TEXT}),
    ~F.is_automatic_forward
)
async def on_user_message(message: Message) -> None:
    await _process_user_message(message, count_clean_message=True)


@router.edited_message(
    InMainGroups(),
    F.content_type.in_(MEDIA_CONTENT_TYPES | {ContentType.TEXT}),
    ~F.is_automatic_forward
)
async def on_edited_user_message(message: Message) -> None:
    await _process_user_message(message, count_clean_message=False)


async def _process_user_message(message: Message, count_clean_message: bool) -> bool:
    """
    Process every user message - profanity, spam, reputation.

    Returns True if the message was removed.
    
    NOTE: This handler MUST be last in this file!
    """
    # track for announcement rate limiting
    track_message(message.chat.id, is_announcement=False)

    # skip channel-originated messages (sender_chat set, from_user is None)
    if message.from_user is None:
        return False

    # Anonymous admins and the linked channel write under shared service accounts
    if message.sender_chat is not None and (
            message.sender_chat.id == message.chat.id
            or config.groups.is_linked_channel(message.sender_chat.id)):
        return False

    if count_clean_message and message.external_reply and await _handle_external_reply(message):
        return True
    if count_clean_message and message.forward_origin and await _handle_user_forward(message):
        return True

    member = await retrieve_or_create_member(message.from_user.id)
    tg_member = await retrieve_tgmember(message.bot, message.chat.id, message.from_user.id)

    # skip admins
    if tg_member.status in MemberStatus.admin_statuses():
        return False

    # record newcomer cohort before any filter can return, so a wave stays
    # visible even when individual messages are caught by other rules
    burst_cohort = 0
    if (count_clean_message and config.spam.burst_enabled
            and member.reputation_points < config.spam.burst_rep_threshold):
        burst_cohort = burst.record_newcomer(message.chat.id, message.from_user.id)

    # Same reason for observing here: waves include messages other rules remove
    signals = None
    if (count_clean_message and config.spam.bait_enabled and message.sender_chat is None
            and not is_trusted_user(member)
            and member.reputation_points < config.spam.bait_rep_threshold):
        signals = bait.observe(
            message.chat.id, message.from_user, get_message_text(message),
            member.messages_count, _is_quick_comment(message),
        )

    # No penalty: ordinary newcomers write during a raid too
    if (count_clean_message and raid.is_active(message.chat.id)
            and member.reputation_points < config.spam.raid_rep_threshold):
        await delete_message_if_present(message)
        stats.record("Режим рейда")
        return True

    # Telegram embeds custom emoji artwork in text/caption entities, so the
    # usual media-type and Unicode single-emoji checks do not cover it.
    if (member.reputation_points < config.spam.custom_emoji_rep_threshold
            and _contains_custom_emoji(message)):
        await delete_message_if_present(message)
        if count_clean_message:
            await queue_member_update(
                message.from_user.id, violations_count_spam=1, reputation_points=-5,
            )
            await _maybe_autoban(message, member, 5, "кастомные эмодзи")
        stats.record("🤖 Антиспам (кастомные эмодзи)")
        await write_log(
            message.bot,
            f"{escape_html(get_message_text(message) or '[кастомный эмодзи]')}\n\n"
            f"<i>Автор:</i> {user_mention(message.from_user)}",
            "🤖 Антиспам (кастомные эмодзи)", message.chat.title,
        )
        return True

    # media restriction for low-rep users (including stickers)
    if message.content_type != ContentType.TEXT:
        if member.reputation_points < config.spam.allow_media_threshold:
            await message.delete()
            stats.record("Медиа от новичка")
            return True

    msg_text = get_message_text(message)
    user_id = message.from_user.id

    if msg_text is not None:
        # Drug-shop bots often post only a sample request or a gram quantity.
        # Explicit sample offers ("дам на пробу ...") are checked for every
        # non-trusted user: these accounts farm enough rep to skip ML.
        if (config.spam.drug_spam_enabled
                and ((member.reputation_points < config.spam.drug_spam_rep_threshold
                      and is_drug_spam(msg_text))
                     or (not is_trusted_user(member) and is_drug_offer(msg_text)))):
            await delete_message_if_present(message)
            if count_clean_message:
                await queue_member_update(user_id, violations_count_spam=1, reputation_points=-5)
                await _maybe_autoban(message, member, 5, "пробы / вес")
            stats.record("🤖 Антиспам (пробы / вес)")
            await write_log(
                message.bot,
                f"{escape_html(msg_text)}\n\n<i>Автор:</i> {user_mention(message.from_user)}",
                "🤖 Антиспам (пробы / вес)", message.chat.title,
            )
            return True

        # chinese spam bots
        if _contains_chinese(msg_text):
            await message.delete()

            if count_clean_message:
                await queue_member_update(
                    user_id, violations_count_spam=1, reputation_points=-5
                )

            log_msg = escape_html(msg_text)
            log_msg += f"\n\n<i>Автор:</i> {user_mention(message.from_user)}"
            stats.record("🈲 Антиспам (CN)")
            await write_log(message.bot, log_msg, "🈲 Антиспам (CN)", message.chat.title)
            if count_clean_message:
                await _maybe_autoban(message, member, 5, "CN-спам")
            return True

        # invisible unicode spacing spam (Hangul filler chars between words)
        if (member.reputation_points < config.spam.links_rep_threshold and
                _contains_invisible_spacing(msg_text)):
            await message.delete()

            if count_clean_message:
                await queue_member_update(
                    user_id, violations_count_spam=1, reputation_points=-10
                )

            log_msg = escape_html(msg_text)
            log_msg += f"\n\n<i>Автор:</i> {user_mention(message.from_user)}"
            stats.record("👻 Антиспам (невидимые символы)")
            await write_log(message.bot, log_msg, "👻 Антиспам (невидимые символы)", message.chat.title)
            if count_clean_message:
                await _maybe_autoban(message, member, 10, "невидимые символы")
            return True

        # check profanity
        is_profanity, bad_word = check_for_profanity_all(msg_text)

        if is_profanity:
            await message.delete()

            if count_clean_message:
                await queue_member_update(
                    user_id, violations_count_profanity=1, reputation_points=-20
                )

            log_msg = escape_html(msg_text)
            log_msg += f"\n\n<i>Автор:</i> {user_mention(message.from_user)}"
            stats.record("🤬 Антимат")
            await write_log(message.bot, log_msg, "🤬 Антимат", message.chat.title)
            return True

        # single-emoji spam (bots flooding with lone emojis)
        if (member.reputation_points < config.spam.single_emoji_rep_threshold and
                _is_single_emoji(msg_text)):
            await message.delete()

            if count_clean_message:
                await queue_member_update(
                    user_id, violations_count_spam=1, reputation_points=-5
                )

            stats.record("🤖 Антиспам (эмодзи)")
            await write_log(
                message.bot,
                f"{escape_html(msg_text)}\n\n<i>Автор:</i> {user_mention(message.from_user)}",
                "🤖 Антиспам (эмодзи)",
                message.chat.title
            )
            return True

        # link spam (t.me invites, external URLs) from low-rep users
        if (member.reputation_points < config.spam.links_rep_threshold and
                _contains_link(message)):
            await message.delete()

            if count_clean_message:
                await queue_member_update(
                    user_id, violations_count_spam=1, reputation_points=-10
                )

            stats.record("🔗 Антиспам (ссылка)")
            await write_log(
                message.bot,
                f"{escape_html(msg_text)}\n\n<i>Автор:</i> {user_mention(message.from_user)}",
                "🔗 Антиспам (ссылка)",
                message.chat.title
            )
            if count_clean_message:
                await _maybe_autoban(message, member, 10, "ссылка")
            return True

        if signals is not None and await _check_bait_account(message, msg_text, signals):
            return True

        # no profanity - check spam
        # skip expensive ML for trusted users
        should_check_spam = not is_trusted_user(member) and (
            member.messages_count < config.spam.member_messages_threshold or 
            member.reputation_points < config.spam.member_reputation_threshold
        )
        
        if should_check_spam and await asyncio.to_thread(ruspam_predict, msg_text):
            # spam detected
            await message.delete()

            if count_clean_message:
                await queue_member_update(
                    user_id, violations_count_spam=1, reputation_points=-5
                )
            
            if count_clean_message:
                await _maybe_autoban(message, member, 5, "спам")
            stats.record("🤖 Антиспам (ML)")
            await write_log(
                message.bot,
                f"{escape_html(msg_text)}\n\n<i>Автор:</i> {user_mention(message.from_user)}",
                "🤖 Антиспам (ML)", message.chat.title,
            )
            return True

    # check for unwanted content (nsfw, suspicious profiles)
    handled = await check_for_unwanted(message, msg_text, member)

    # an explicit avatar costs reputation, more so on an account that looks like bait
    if (handled and count_clean_message
            and get_cached_nsfw_profile_result(user_id) == NSFW_HARD
            and not await strikes.is_exempt(user_id)):
        strong = signals is not None and signals.reaches(
            config.spam.bait_strong_score, bait.NSFW_AVATAR_POINTS)
        await strikes.strike(
            message.bot, message.chat, message.from_user,
            config.spam.bait_strong_penalty if strong else config.spam.bait_penalty,
            "🔞 NSFW профиль", escape_html(msg_text or "[медиа без текста]"),
            message_id=message.message_id, count=False,  # counted by _report_nsfw
        )

    if (not handled and count_clean_message
            and member.reputation_points < config.spam.learned_name_rep_threshold):
        handled = await _check_known_avatar(message, msg_text)

    # coordinated newcomer burst (many fresh accounts talking at once)
    if not handled and count_clean_message:
        handled = await _check_newcomer_burst(message, msg_text, member, burst_cohort)

    if not handled and count_clean_message:
        # clean msg - increase rep
        await queue_member_update(
            user_id,
            messages_count=1,
            reputation_points=1
        )

    return handled


### HELPER FUNCTIONS ###

def _linked_channel_post_date(message: Message) -> Optional[datetime]:
    """Return the original post date if this message is a linked-channel post.

    In a discussion group the channel post arrives as an auto-forward, and user
    comments are replies to it.
    """
    origin = message.forward_origin
    if not isinstance(origin, MessageOriginChannel):
        return None
    if not config.groups.is_linked_channel(origin.chat.id):
        return None
    return origin.date


def _is_quick_comment(message: Message) -> bool:
    post_date = (
        _linked_channel_post_date(message.reply_to_message)
        if message.reply_to_message else None
    )
    return post_date is not None and (
        0 <= (message.date - post_date).total_seconds() <= config.spam.bait_comment_window_seconds
    )


async def _check_bait_account(
    message: Message, msg_text: Optional[str], signals: bait.BaitSignals
) -> bool:
    """Act on bait accounts. Returns True only when the message was removed."""
    user = message.from_user
    if not signals.reaches(config.spam.bait_strong_score):
        async def classify(sizes) -> Optional[str]:
            return (await _classify_photo(message.bot, user.id, sizes))[0]

        await bait.inspect_profile(message.bot, user.id, signals, classify)
    if not signals.reaches(config.spam.bait_delete_score) or await strikes.is_exempt(user.id):
        return False

    details = strikes.format_signals(msg_text or "[медиа без текста]", signals)
    if config.spam.bait_action == "log":
        await write_log(
            message.bot, f"{details}\n<i>Автор:</i> {user_mention(user)}",
            "💘 Бот-приманка (наблюдение)", message.chat.title,
        )
        return False

    points = (config.spam.bait_strong_penalty if signals.reaches(config.spam.bait_strong_score)
              else config.spam.bait_penalty)
    bait.claim_strike(message.chat.id, user.id)
    await delete_message_if_present(message)
    await strikes.strike(message.bot, message.chat, user, points, "💘 Бот-приманка", details,
                         message_id=message.message_id)

    # The first members of a wave wrote before it was recognizable as one
    for earlier in signals.wave:
        if not await strikes.is_exempt(earlier.id) and bait.claim_strike(message.chat.id, earlier.id):
            await strikes.strike(message.bot, message.chat, earlier, points, "💘 Бот-приманка",
                                 strikes.format_signals(None, signals))
    return True


async def _check_known_avatar(message: Message, msg_text: Optional[str]) -> bool:
    """Strike a newcomer who shows the avatar of a banned bot."""
    user = message.from_user
    owner = avatars.match(user.id)
    if owner is None or await strikes.is_exempt(user.id):
        return False
    await delete_message_if_present(message)
    await strikes.strike(
        message.bot, message.chat, user, config.spam.bait_penalty, "🖼 Аватар забаненного бота",
        f"{escape_html(msg_text or '[медиа без текста]')}\n\n"
        f"<i>Такой же аватар был у забаненного</i> <code>id{owner}</code>",
        message_id=message.message_id,
    )
    return True


def _pick_photo_size(sizes):
    """Smallest size that still covers the model input; the original is wasted traffic."""
    for size in sizes[:-1]:
        if min(size.width, size.height) >= NSFW_INPUT_SIZE:
            return size
    return sizes[-1]


def _predict_image_bytes(data: bytes) -> dict:
    """Decode and classify; runs in a worker thread."""
    with Image.open(io.BytesIO(data)) as image:
        return nsfw_predict(np.asarray(image.convert("RGB")))


def _analyze_photo(data: bytes, file_unique_id: str) -> dict:
    """Classify, and fingerprint the same download for the avatar check."""
    avatars.remember_photo(file_unique_id, avatars.fingerprint_bytes(data))
    return _predict_image_bytes(data)


async def _classify_photo(bot, user_id: int, sizes) -> tuple[Optional[str], Optional[dict]]:
    """Return (level, scores). Level is None when the photo could not be checked."""
    photo = _pick_photo_size(sizes)
    cached = get_cached_nsfw_result(user_id, photo.file_unique_id)
    if cached is not None:
        return cached, None
    try:
        img_file = await bot.get_file(photo.file_id)
        file_bytes = await bot.download_file(img_file.file_path)
        prediction = await asyncio.to_thread(
            _analyze_photo, file_bytes.getvalue(), photo.file_unique_id)
    except (TelegramAPIError, ClientError, asyncio.TimeoutError, UnidentifiedImageError, OSError):
        logging.getLogger(__name__).exception("Failed to check a photo of user %s", user_id)
        return None, None
    if not any(prediction.values()):  # all-zero fallback means inference failed
        return None, None
    level = classify_nsfw_level(prediction)
    cache_nsfw_result(user_id, photo.file_unique_id, level)
    return level, prediction


async def check_for_unwanted(message: Message, msg_text: Optional[str], member: MemberData) -> bool:
    """Check for unwanted content (first comments, NSFW images, suspicious profiles)."""
    # check if reply to channel post (comment)
    post_date = (
        _linked_channel_post_date(message.reply_to_message)
        if message.reply_to_message else None
    )
    if post_date is not None:
        # remove early comments from low-rep users
        threshold = config.spam.allow_comments_rep_threshold
        interval = config.spam.remove_first_comments_interval

        if (member.reputation_points < threshold and
            0 <= (message.date - post_date).total_seconds() <= interval):
            try:
                await message.delete()
                stats.record("🤖 Антибот")
                await write_log(
                    message.bot,
                    f"Удалено сообщение: {escape_html(msg_text or '[медиа без текста]')}\n\n<i>Автор:</i> {user_mention(message.from_user)}",
                    "🤖 Антибот",
                    message.chat.title
                )
                return True
            except TelegramBadRequest:
                pass

    if not config.nsfw.enabled:
        return False

    user_id = message.from_user.id
    is_low_rep = member.reputation_points < config.nsfw.check_rep_threshold

    # in-chat image nsfw check
    if message.content_type == ContentType.PHOTO and is_low_rep:
        level, prediction = await _classify_photo(message.bot, user_id, message.photo)

        if level not in (None, NSFW_NONE):
            extra = f"<i>Scores:</i> {_format_nsfw_scores(prediction)}" if prediction else None
            hard = level == NSFW_HARD
            await _report_nsfw(
                message, msg_text, member,
                "🔞 NSFW (фото)" if hard else "⚠️ Софт-NSFW (фото)",
                extra,
                cleanup_recent=hard,
            )
            return True

    # Name checks are cheap and must also notice changes during cooldown.
    if is_low_rep:
        # name violation check (spam names like "посмотри мой профиль")
        if not check_name_for_violations(message.from_user.full_name):
            await _report_nsfw(
                message, msg_text, member, "🚫 Антиспам (имя)",
                f"<i>Имя:</i> {escape_html(message.from_user.full_name)}",
                cleanup_recent=True,
            )
            return True

        # Reuse the verdict during cooldown without allowing unsafe profiles
        # to send subsequent messages
        profile_level = get_cached_nsfw_profile_result(user_id)
        if profile_level is not None:
            if profile_level != NSFW_NONE:
                hard = profile_level == NSFW_HARD
                await _report_nsfw(
                    message, msg_text, member,
                    "🔞 NSFW (профиль)" if hard else "⚠️ Софт-NSFW (профиль)",
                    cleanup_recent=True,
                )
                return True
            return False

        # profile photo nsfw check
        try:
            profile_photos = await message.bot.get_user_profile_photos(user_id=user_id)
        except TelegramAPIError:
            logging.getLogger(__name__).exception("Failed to retrieve profile photos for user %s", user_id)
            return False

        unchecked = False
        for index, sizes in enumerate(profile_photos.photos[:config.nsfw.profile_photos_to_check]):
            level, prediction = await _classify_photo(message.bot, user_id, sizes)
            if index == 0:
                avatars.set_current(user_id, sizes)
            if level is None:
                unchecked = True
                continue
            # Older photos are not on display, so only explicit ones count
            if level == NSFW_HARD or (level == NSFW_SOFT and index == 0):
                mark_nsfw_profile_checked(user_id, level)
                extra = f"<i>Scores:</i> {_format_nsfw_scores(prediction)}" if prediction else None
                hard = level == NSFW_HARD
                await _report_nsfw(
                    message, msg_text, member,
                    "🔞 NSFW (профиль)" if hard else "⚠️ Софт-NSFW (профиль)",
                    extra,
                    cleanup_recent=True,
                )
                return True

        if not unchecked:
            mark_nsfw_profile_checked(user_id)

    return False


async def _check_newcomer_burst(
    message: Message, msg_text: Optional[str], member: MemberData, cohort_size: int
) -> bool:
    """Surface coordinated waves of fresh low-rep accounts.

    ``cohort_size`` comes from the tracker in _process_user_message. Returns True
    only when the message was deleted, so a logged-but-kept message still counts
    toward the author's reputation.
    """
    if not burst.is_burst(cohort_size):
        return False

    enforcing = config.spam.burst_action == "delete"

    if enforcing:
        with suppress(TelegramBadRequest):
            await message.delete()

    if enforcing:
        stats.record("Наплыв новых аккаунтов")
    if burst.should_alert(message.chat.id) or enforcing:
        await write_log(
            message.bot,
            f"{escape_html(msg_text or '[медиа без текста]')}\n\n"
            f"<i>Аккаунтов в окне:</i> {cohort_size} "
            f"за {config.spam.burst_window_seconds}с\n"
            f"<i>Автор:</i> {user_mention(message.from_user)}\n"
            f"<i>Репутация:</i> {member.reputation_points}",
            "👥 Наплыв новых аккаунтов" + ("" if enforcing else " (наблюдение)"),
            message.chat.title
        )

    return enforcing


async def _maybe_autoban(
    message: Message, member: MemberData, penalty: int, reason: str
) -> None:
    """Ban user if violations + rep thresholds are exceeded."""
    if not config.spam.autoban_enabled:
        return
    # queue_member_update mutates the cached MemberData immediately, so these
    # values already include the current violation and penalty
    new_violations = member.violations_count_spam
    new_rep = member.reputation_points
    if (new_violations >= config.spam.autoban_threshold and
            new_rep < config.spam.autoban_rep_threshold):
        try:
            await ban_and_cleanup(message.bot, message.chat.id, message.from_user.id)
            await write_log(
                message.bot,
                f"Автобан ({reason}): {new_violations} нарушений\n"
                f"<i>Репутация:</i> {new_rep}\n\n"
                f"<i>Пользователь:</i> {user_mention(message.from_user)}",
                "🚫 Автобан",
                message.chat.title
            )
        except TelegramAPIError:
            logging.getLogger(__name__).exception(
                "Failed to autoban user %s for %s", message.from_user.id, reason
            )


async def _report_nsfw(
    message: Message, msg_text: Optional[str], member: MemberData,
    log_label: str, extra_info: str = None, *, cleanup_recent: bool = False
) -> None:
    """Delete message and report to log channel with action buttons."""
    # Enforce first so an unavailable logs channel cannot leave content up
    await delete_message_if_present(message)
    stats.record(log_label)
    if cleanup_recent:
        try:
            await delete_recent_messages(
                message.bot,
                message.chat.id,
                message.from_user.id,
                exclude_message_id=message.message_id,
            )
        except TelegramAPIError:
            logging.getLogger(__name__).exception("Failed to clean up recent NSFW messages")
    log_msg = escape_html(msg_text) if msg_text else "[медиа без текста]"
    if extra_info:
        log_msg += f"\n\n{extra_info}"
    log_msg += f"\n\n<i>Автор:</i> {user_mention(message.from_user)}"

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="❌ NSFW + бан",
            callback_data=f"nsfw_ban_{message.from_user.id}_{message.chat.id}"
        )],
        [InlineKeyboardButton(
            text="❎ Это НЕ NSFW",
            callback_data=f"nsfw_safe_{member.id}"
        )]
    ])

    try:
        await message.bot.send_message(
            config.groups.logs,
            generate_log_message(log_msg, log_label, message.chat.title),
            reply_markup=keyboard
        )
    except TelegramAPIError:
        logging.getLogger(__name__).exception("Failed to log NSFW moderation")


def _format_nsfw_scores(prediction: dict) -> str:
    """Format NSFW prediction scores for log messages."""
    labels = {
        "Normal": "N", "Pornography": "P", "Enticing or Sensual": "S",
        "Hentai": "H", "Anime Picture": "A"
    }
    return " | ".join(f"{labels.get(k, k)}: {v}" for k, v in prediction.items())


def _contains_custom_emoji(message: Message) -> bool:
    """Identify custom emoji by Telegram metadata, regardless of fallback text."""
    sticker = getattr(message, "sticker", None)
    if sticker is not None and (
        getattr(sticker, "type", None) == "custom_emoji"
        or getattr(sticker, "custom_emoji_id", None)
    ):
        return True
    return any(
        entity.type == "custom_emoji"
        for entities in (getattr(message, "entities", None), getattr(message, "caption_entities", None))
        for entity in entities or ()
    )


_BARE_LINK = re.compile(r"https?://|(?<!\w)(?:t|telegram)\.me/|(?<!\w)www\.", re.IGNORECASE)


def _contains_link(message: Message) -> bool:
    """Return True if message contains any URL or clickable link.

    Uses Telegram's own entity parsing - covers plain URLs (http/https/t.me)
    and inline hyperlinks (text_link entities).
    Polls, venues and checklists carry no such entities, so their text is searched.
    """
    if getattr(message, "content_type", None) in (
            ContentType.POLL, ContentType.VENUE, ContentType.CHECKLIST):
        return bool(_BARE_LINK.search(get_message_text(message) or ""))
    entities = message.entities or message.caption_entities or []
    return any(e.type in ("url", "text_link") for e in entities)


def _is_single_emoji(text: str) -> bool:
    """Return True if text contains exactly one emoji and nothing else.

    Handles simple emoji, emoji + variation selector / skin-tone modifier,
    and two-regional-indicator flag sequences (e.g. 🇺🇸).
    ZWJ sequences (👨‍👩‍👧) are intentionally treated as multi-emoji so they
    are NOT flagged - only trivial single-character bot spam is caught.
    """
    stripped = text.strip()
    if not stripped:
        return False
    # Even the most exotic single emoji is < 10 UTF-16 code units
    if len(stripped) > 10:
        return False

    _SKIP = {0xFE0F, 0x200D, 0x20E3}  # variation selector, ZWJ, combining keycap

    base_count = 0
    all_regional = True

    for char in stripped:
        cp = ord(char)

        # Non-base combiners: skip without counting
        if cp in _SKIP or 0x1F3FB <= cp <= 0x1F3FF:
            continue

        is_emoji = (
            0x1F600 <= cp <= 0x1F64F or  # emoticons
            0x1F300 <= cp <= 0x1F5FF or  # misc symbols & pictographs
            0x1F680 <= cp <= 0x1F6FF or  # transport & map
            0x1F700 <= cp <= 0x1FA6F or  # alchemical → chess symbols
            0x1FA70 <= cp <= 0x1FAFF or  # symbols & pictographs extended-A
            0x2600  <= cp <= 0x27BF  or  # misc symbols + dingbats
            0x1F1E0 <= cp <= 0x1F1FF or  # regional indicators (flags)
            0x2300  <= cp <= 0x23FF  or  # misc technical (⌚ etc.)
            0x2B00  <= cp <= 0x2BFF  or  # misc symbols and arrows
            cp in (0x00A9, 0x00AE, 0x2122)  # ©®™
        )
        if not is_emoji:
            return False  # contains real text

        if not (0x1F1E0 <= cp <= 0x1F1FF):
            all_regional = False
        base_count += 1

    if base_count == 1:
        return True  # ordinary single emoji
    if base_count == 2 and all_regional:
        return True  # flag (two regional indicator chars)
    return False


def _contains_invisible_spacing(text: str) -> bool:
    """Check if text contains invisible Unicode spacing chars used in spam.

    Spammers insert Hangul filler characters (U+115F, U+1160, U+3164, U+FFA0)
    between words to evade keyword filters while appearing as normal spaces.
    These have no legitimate use in Russian or English text.
    """
    _INVISIBLE_SPACING = {0x115F, 0x1160, 0x3164, 0xFFA0}
    return any(ord(ch) in _INVISIBLE_SPACING for ch in text)


def _contains_chinese(text: str) -> bool:
    """Check if text contains Chinese characters (CJK Unified Ideographs)."""
    for ch in text:
        cp = ord(ch)
        if (0x4E00 <= cp <= 0x9FFF or      # CJK Unified
            0x3400 <= cp <= 0x4DBF or      # CJK Extension A
            0x20000 <= cp <= 0x2A6DF or    # CJK Extension B
            0xF900 <= cp <= 0xFAFF):       # CJK Compatibility
            return True
    return False


NSFW_NONE = "none"
NSFW_SOFT = "soft"
NSFW_HARD = "hard"
NSFW_INPUT_SIZE = 256


def _is_soft_nsfw(prediction: dict) -> bool:
    """Catch suggestive-but-clothed images that is_nsfw_detected deliberately skips.

    That function requires explicit companion signals, so softcore avatars
    (cleavage/lingerie selfies scoring sensual ~0.4-0.6 with pornography ~0.02-0.10)
    fall straight through it.
    Spam accounts posing as women live in exactly that band.
    """
    if not config.nsfw.soft_enabled:
        return False

    normal = float(prediction["Normal"])
    sensual = float(prediction["Enticing or Sensual"])
    porn = float(prediction["Pornography"])
    hentai = float(prediction["Hentai"])

    if normal >= config.nsfw.soft_normal_ceiling:
        return False

    return (
        sensual > config.nsfw.soft_sensual_threshold
        or porn > config.nsfw.soft_pornography_threshold
        or hentai > config.nsfw.soft_hentai_threshold
    )


def classify_nsfw_level(prediction: dict) -> str:
    """Return NSFW_HARD, NSFW_SOFT or NSFW_NONE for a prediction."""
    if is_nsfw_detected(prediction):
        return NSFW_HARD
    if _is_soft_nsfw(prediction):
        return NSFW_SOFT
    return NSFW_NONE


def is_nsfw_detected(prediction: dict) -> bool:
    """Check if NSFW is detected based on thresholds.

    Detection requires *companion signals* - a single elevated category
    alone is not enough (the model produces too many false positives on
    clean anime art / attractive-but-safe photos).
    """
    normal = float(prediction["Normal"])
    anime = float(prediction["Anime Picture"])
    sensual = float(prediction["Enticing or Sensual"])
    porn = float(prediction["Pornography"])
    hentai = float(prediction["Hentai"])

    # safe: high Normal or Anime with low explicit signals
    # even if both sensual+porn are individually below limits, together they override
    is_safe = (
        (normal > config.nsfw.normal_prediction_threshold or
         anime > config.nsfw.anime_prediction_threshold)
        and
        (sensual < config.nsfw.normal_comb_sensual_prediction_threshold
         and porn < config.nsfw.normal_comb_pornography_prediction_threshold)
        and not (sensual > 0.25 and porn > 0.03)
    )

    # combined sensual + pornography - most reliable signal
    is_combined = (
        sensual > config.nsfw.comb_sensual_prediction_threshold
        and porn > config.nsfw.comb_pornography_prediction_threshold
    )

    # strong pornography alone
    is_porn = porn > config.nsfw.pornography_prediction_threshold

    # high sensual - needs some porn signal at moderate confidence,
    # but very high sensual (>0.95) is conclusive on its own
    is_sensual = (
        sensual > config.nsfw.sensual_prediction_threshold
        and (sensual > 0.95 or porn > 0.01)
    )

    # high hentai - only with explicit companion (avoids FP on clean anime art)
    is_hentai = (
        hentai > config.nsfw.hentai_prediction_threshold
        and (porn > 0.05 or sensual > 0.1)
    )

    return not is_safe and (is_combined or is_porn or is_sensual or is_hentai)
