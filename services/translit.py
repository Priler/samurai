"""Turn Russian typed in Latin letters ("yeshyo besit") into Cyrillic.

Informal translit is ambiguous, so this is a set of rules plus exceptions for
frequent words whose soft sign, "ы" or "щ" the Latin spelling loses.
"""
import re

# Links, mentions and hashtags stay as they are; "4" stands for "ч" ("4to")
_TOKEN = re.compile(
    r"https?://\S+|\S+@\S+|[@#/]\w+|\b[\w-]+(?:\.[a-z]\w+)+\S*"
    r"|(?<!\w)(?P<word>[a-z4][a-z4'’`]*)(?!\w)",
    re.IGNORECASE,
)

# English words people leave untranslated. Words that also read as Russian
# translit ("on", "no", "tut", "most") must not be listed.
_ENGLISH = frozenset("""
ai api app apps backend bug bugs build chatgpt chat claude cloud code coder coding commit cpu css cursor data
deploy dev developer docker email feature file fix framework frontend game github git google gpt gpu hello html
http https internet java javascript js json junior laptop linux llm lol mac merge middle model ok okay online
open opensource openai password php pr prompt pull push python react release review rust seo server senior soft
software sql startup steam telegram test tests the this token tokens typescript ui update usb ux vibe vpn web
wifi windows wordpress youtube ram finish you and with what your is are of
""".split())

_WORDS = {
    "a": "а", "bit": "быть", "bil": "был", "bila": "была", "bili": "были", "bilo": "было", "bolshe": "больше",
    "budto": "будто", "chto": "что", "chtob": "чтоб", "chtobi": "чтобы", "den": "день", "est": "есть",
    "hot": "хоть", "jizn": "жизнь", "kak": "как", "konechno": "конечно", "kto": "кто", "libo": "либо",
    "ludi": "люди", "menshe": "меньше", "mi": "мы", "neskolko": "несколько", "ochen": "очень",
    "opyat": "опять", "pust": "пусть", "rebyata": "ребята", "sechas": "сейчас", "seychas": "сейчас",
    "segodnya": "сегодня", "shas": "щас", "schas": "щас", "shto": "что", "shtob": "чтоб", "shtobi": "чтобы",
    "skolko": "сколько", "stolko": "столько", "takje": "также", "teper": "теперь", "ti": "ты",
    "tolko": "только", "ranshe": "раньше", "nibud": "нибудь", "dojd": "дождь", "malish": "малыш", "vi": "вы", "voobshe": "вообще", "voobsche": "вообще", "vobshem": "в общем",
    "vsyo": "всё", "yest": "есть", "zhizn": "жизнь",
}
_ESHCHO = re.compile(r"^(?:y?e|je)(?:shch|sch|sh)(?:yo|jo|o|e|io)$")

# Stems with "ы" that informal translit writes as "i"
_STEMS = (
    (re.compile(r"^((?:po|is|vi)?)pit(?=a)"), r"\1pyt"),
    (re.compile(r"^((?:za|po|ot|u|s)?)kri(?=[tlv])"), r"\1kry"),
    (re.compile(r"^visok"), "vysok"),
    (re.compile(r"^yazik"), "yazyk"),
)

_CHUNKS = {
    "shch": "щ", "sch": "щ", "sh": "ш", "ch": "ч", "zh": "ж", "kh": "х", "ts": "ц", "tz": "ц", "ck": "к",
    "ya": "я", "yu": "ю", "yo": "ё", "ye": "е",
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и", "j": "ж",
    "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т",
    "u": "у", "v": "в", "w": "в", "x": "х", "z": "з", "4": "ч", "'": "ь",
}
_CHUNK = re.compile("|".join(sorted(map(re.escape, _CHUNKS), key=len, reverse=True)) + "|y")
_INITIAL_E = re.compile(r"^e(?=t(?:[aoui]|$)|kr|ks|ko|ff|lek|mo)")
_REFLEXIVE = re.compile(r"(?<=[аеиоуыюя])(?:ца|цья|ця)$")
_ADJECTIVE = re.compile(r"(?<=[бвдзлмпрт])ий$")

# An infinitive follows these: "pitayutsa sporit" is "пытаются спорить"
_MODAL = re.compile(
    r"^(?:по)?пыта|^(?:за)?хо(?:ч|т(?:ел|ит|ят))|^с?мо(?:г|ж(?:ет|ешь|ем|но|ете))|^(?:надо|нужно|нельзя|пора|лень|было)$"
    r"|^буд(?:у|ет|ешь|ем|ете|ут)$|^(?:на|пере)?ста[лн]|^начал|^люб(?:лю|ит|ят)|^уме(?:ю|ет|ют)|^реши"
)
_SECOND_PERSON = re.compile(r"(?<=[а-я]{2}[еи])ш$")  # "делаеш"
_INFINITIVE = re.compile(r"(?<=[аеиыуя])т$")


def _convert_word(word: str) -> str:
    word = word.lower().replace("’", "'").replace("`", "'")
    if word in _WORDS:
        return _WORDS[word]
    if _ESHCHO.match(word):
        return "ещё"
    for pattern, replacement in _STEMS:
        word = pattern.sub(replacement, word)
    result = "э" if _INITIAL_E.match(word) else ""
    for chunk in _CHUNK.findall(word[len(result):]):
        if chunk == "y":
            chunk = "й" if result and result[-1] in "аеёиоуыэюя" else "ы"
            result += chunk
        else:
            result += _CHUNKS[chunk]
    result = _REFLEXIVE.sub("тся", result)
    result = _SECOND_PERSON.sub("шь", result)
    return _ADJECTIVE.sub("ый", result)


def to_cyrillic(text: str) -> str:
    """Convert translit words, leaving links, English words and Cyrillic alone."""
    previous = ""

    def replace(match: re.Match) -> str:
        nonlocal previous
        word = match.group("word")
        if word is None or word.strip("4") == "" or word.lower() in _ENGLISH:
            previous = ""
            return match.group()
        result = _convert_word(word)
        if _MODAL.search(previous):
            result = _INFINITIVE.sub("ть", result)
        previous = result
        if len(word) > 1 and word.isupper():
            return result.upper()
        return result[:1].upper() + result[1:] if word[0].isupper() else result

    return _TOKEN.sub(replace, text)
