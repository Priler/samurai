"""
Bait-account detection: "dating" bots that post harmless on-topic comments.

Their text passes the spam model and their avatar is often clean, because the
payload sits in the profile (bio or attached channel). No single trait is
proof, so weak signals are added up and compared with the configured scores.
"""
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import PhotoSize
from cachetools import TTLCache

from config import config
from services.cache import detect_gender
from services.gender import Gender
from services.profanity import _RU_CONFUSABLES, check_name_for_violations, normalize_text

logger = logging.getLogger(__name__)

NSFW_AVATAR_POINTS = 3
MAX_LINKED_CHANNELS = 2
MAX_CHANNEL_PHOTOS = 2

_DECORATIONS = frozenset(
    "❤♥❣💋💌💐💓💔💕💖💗💘💙💚💛💜💝💞💟🖤🤍🤎🩷🩵🩶"
    "🌸🌹🌺🌷🌼🌻🏵💮🎀🍓🍒🍑👄💅🦋🧸😘🥰😍😈🔞"
)
_DIMINUTIVE = re.compile(
    r"^(?:[а-я]+(?:уля|юля|уня|юня|уся|юся|уша|юша|енька|онька|очка|ечка)"
    r"|[a-z]+(?:ulya|yulya|unya|usya|enka|onka|ochka|echka)"
    r"|оля|юля|olya|yulya|julia|nastya|katya|masha|dasha|alina|polina)$"
)
# Masculine diminutives that share those endings
_MALE_NAMES = frozenset({"ванюша", "андрюша", "илюша", "павлуша", "петруша", "кирюша", "колюня", "витюня"})

_EXPLICIT = re.compile(
    r"(?<!\d)18\s*\+|🔞|(?<!\w)(?:интим|эроти|порн|секс|вирт(?!у)|приватн?(?:ые|ое|ый|ая)?\s+(?:фот|видео|канал|чат)"
    r"|голы[ехй]|голая|голеньк|обнаж|onlyfans|nudes?(?!\w)|porn|sex(?!\w)|sexy)",
    re.IGNORECASE,
)
# "ТУТ БОЛЬШЕ ФОТО И ВИДЕО", "смотри сторис", "мои фотки ниже", "check my stories"
_LURE = re.compile(
    r"(?<!\w)(?:больше|ещ[её]|тут|здесь|сюда|мои|моих|смотри\w*|глянь|загляни|заходи|жми|чекай|чекни)(?!\w)"
    r"[^\n]{0,25}?(?<!\w)(?:фот(?:о|к\w+|очк\w+)|видео|видос\w*|сторис\w*|стори|истори(?:и|ю|ях))(?!\w)"
    r"|(?<!\w)(?:сторис|стори)\w*[^\n]{0,15}(?:👇|⬇|👆|☝|смотри|глянь)"
    r"|(?<!\w)(?:check|see|watch|look)(?!\w)[^\n]{0,15}(?<!\w)(?:stor(?:y|ies)|photos?|videos?)(?!\w)"
    r"|(?<!\w)more\s+(?:photos?|videos?)",
    re.IGNORECASE,
)
_BAIT_USERNAME = re.compile(
    r"18_?(?:plus|pl)|(?:plus|for|_)18(?!\d)|porn|xxx|nude|onlyfan|intim|eroti|sliv[yi]?(?:_|$)|sexy|hentai|goly[ej]",
    re.IGNORECASE,
)
_TELEGRAM_USERNAME = re.compile(
    r"(?:(?:t|telegram)\.me/(?:s/)?|(?<![\w.@/])@)([a-z]\w{3,31})(?!\w)", re.IGNORECASE)
# Digits stay: folding 0 to "о" would turn "2018+" into an "18+" match
_LETTER_LOOKALIKES = {code: char for code, char in _RU_CONFUSABLES.items() if not chr(code).isdigit()}
_PROFILE_LINK = re.compile(r"https?://|t\.me/|(?<!\w)@\w{4,}", re.IGNORECASE)

# chat_id -> deque[(monotonic timestamp, user)] of decorated newcomer accounts
_waves: dict[int, deque] = {}
# (chat_id, normalized text) -> author ids
_texts: TTLCache = TTLCache(maxsize=5000, ttl=600)
_profiles: TTLCache = TTLCache(maxsize=5000, ttl=3600)
# accounts already struck, so a wave does not punish them repeatedly
_struck: TTLCache = TTLCache(maxsize=5000, ttl=600)


@dataclass(slots=True)
class BaitSignals:
    score: int = 0
    reasons: list[str] = field(default_factory=list)
    # Profile and timing signals alone also fit ordinary newcomers
    suspicious: bool = False
    wave: list = field(default_factory=list)

    def add(self, points: int, reason: str, *, suspicious: bool = False) -> None:
        self.score += points
        self.reasons.append(f"{reason} +{points}")
        self.suspicious = self.suspicious or suspicious

    def reaches(self, threshold: int, extra: int = 0) -> bool:
        return self.suspicious and self.score + extra >= threshold


def has_decorated_name(name: str) -> bool:
    """A readable name that starts or ends with a heart, flower and the like."""
    stripped = name.replace("\ufe0f", "").replace("\u200d", "").strip()
    return (
        any(char.isalpha() for char in stripped)
        and (stripped[-1] in _DECORATIONS or stripped[0] in _DECORATIONS)
    )


def has_female_name(name: str) -> bool:
    words = re.findall(r"[^\W\d_]+", normalize_text(name).casefold())
    if not words or words[0] in _MALE_NAMES:
        return False
    return bool(_DIMINUTIVE.match(words[0])) or detect_gender(words[0]) == Gender.FEMALE


def observe(chat_id: int, user, text: str | None, messages_count: int, quick_comment: bool) -> BaitSignals:
    """Score what the update itself shows. Makes no API calls."""
    signals = BaitSignals()
    now = time.monotonic()
    decorated = has_decorated_name(user.full_name)
    if decorated:
        signals.add(2, "украшенное имя", suspicious=True)
    if has_female_name(user.full_name):
        signals.add(1, "женское имя", suspicious=True)
    if messages_count < 3:
        signals.add(1, "первые сообщения")
    if quick_comment:
        signals.add(1, "быстрый комментарий к посту")

    normalized = " ".join(normalize_text(text or "").casefold().split())
    if len(normalized) >= 8:  # "да", "лол" and "спасибо" repeat naturally
        key = (chat_id, normalized)
        authors = _texts.get(key, frozenset()) | {user.id}
        _texts[key] = authors
        if len(authors) > 1:
            signals.add(2, "тот же текст от другого аккаунта")

    if decorated:
        history = _waves.setdefault(chat_id, deque(maxlen=200))
        while history and history[0][0] < now - config.spam.bait_wave_window_seconds:
            history.popleft()
        history.append((now, user))
        accounts = {seen.id: seen for _, seen in history}
        if len(accounts) >= config.spam.bait_wave_min_accounts:
            signals.add(3, f"волна из {len(accounts)} похожих аккаунтов")
            signals.wave = [seen for uid, seen in accounts.items() if uid != user.id]
    return signals


async def _read(request):
    """Await a lookup; None means Telegram has nothing to show for it."""
    try:
        return await request
    except TelegramBadRequest:
        return None


def _text_signals(text: str) -> tuple[bool, bool]:
    """Return (explicit, lure) for profile text, seeing through mixed alphabets."""
    text = normalize_text(text)
    folded = text.casefold().translate(_LETTER_LOOKALIKES)
    return (
        bool(_EXPLICIT.search(text) or _EXPLICIT.search(folded)),
        bool(_LURE.search(text) or _LURE.search(folded)),
    )


async def _inspect_personal_channel(bot, user_id: int, channel, classify) -> tuple:
    title = channel.title if isinstance(channel.title, str) else ""
    username = channel.username if isinstance(channel.username, str) else ""
    if (_text_signals(title)[0] or _BAIT_USERNAME.search(username)
            or not check_name_for_violations(title)):
        return 4, "канал-приманка в профиле", True

    posts = await _read(bot.get_user_personal_chat_messages(user_id=user_id, limit=10)) or []
    texts = [post.text or post.caption or "" for post in posts]
    # A single post may be a joke
    if sum(_text_signals(text)[0] for text in texts) >= 2:
        return 4, "18+ посты в канале профиля", True
    for post in [post for post in posts if post.photo][:MAX_CHANNEL_PHOTOS]:
        if await classify(post.photo) == "hard":
            return 4, "NSFW фото в канале профиля", True
    return 1, "канал в профиле", False


async def _inspect_linked_channel(bot, username: str, classify) -> tuple | None:
    if _BAIT_USERNAME.search(username):
        return 3, f"18+ ссылка @{username}", True
    chat = await _read(bot.get_chat(f"@{username}"))
    if chat is None or chat.type == "private":
        return None
    if any(_text_signals(text or "")[0] for text in (chat.title, chat.description)):
        return 3, f"18+ канал @{username} в описании", True
    if chat.photo is not None:
        avatar = PhotoSize(file_id=chat.photo.big_file_id, file_unique_id=chat.photo.big_file_unique_id,
                           width=640, height=640)
        if await classify([avatar]) == "hard":
            return 3, f"NSFW аватар канала @{username}", True
    return None


async def _collect_profile_signals(bot, user_id: int, classify) -> list[tuple]:
    profile = await _read(bot.get_chat(user_id))
    if profile is None:
        return []
    found = []
    bio = profile.bio if isinstance(profile.bio, str) else ""
    explicit, lure = _text_signals(bio)
    if explicit:
        found.append((3, "18+ текст в описании", True))
    elif lure:
        found.append((2, "зазывающее описание", True))
    if _PROFILE_LINK.search(bio):
        found.append((1, "ссылка в описании", False))

    usernames = list(dict.fromkeys(name.lower() for name in _TELEGRAM_USERNAME.findall(bio)))
    lookups = [_inspect_linked_channel(bot, name, classify) for name in usernames[:MAX_LINKED_CHANNELS]]
    if profile.personal_chat is not None:
        lookups.append(_inspect_personal_channel(bot, user_id, profile.personal_chat, classify))
    found.extend(result for result in await asyncio.gather(*lookups) if result is not None)
    return found


async def inspect_profile(bot, user_id: int, signals: BaitSignals, classify) -> None:
    """Add signals from the bio and the channels it leads to.

    ``classify`` takes photo sizes and returns the NSFW level or None. Stories
    are not checked: Telegram does not let bots read them.
    """
    found = _profiles.get(user_id)
    if found is None:
        try:
            found = await _collect_profile_signals(bot, user_id, classify)
        except TelegramAPIError:
            logger.warning("Failed to inspect profile of user %s", user_id, exc_info=True)
            return  # transient, try again on the next message
        _profiles[user_id] = found
    for points, reason, suspicious in found:
        signals.add(points, reason, suspicious=suspicious)


def claim_strike(chat_id: int, user_id: int) -> bool:
    """Return False if this wave already cost the account a strike."""
    key = (chat_id, user_id)
    if key in _struck:
        return False
    _struck[key] = True
    return True


def clear() -> None:
    """Clear tracked state (primarily for tests)."""
    _waves.clear()
    _texts.clear()
    _profiles.clear()
    _struck.clear()
