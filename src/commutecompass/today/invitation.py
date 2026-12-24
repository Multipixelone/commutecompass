"""Removes video-meeting access details from calendar text. Best effort.

People write secrets in ways no rules foresee, so a line that may carry one is
dropped whole. Shorten the result, never the input, or a cut could hide the
label that marks a secret. Input is untrusted: its size is bounded, and no
pattern has unbounded repetition that can be retried from every position.
"""

import html
import re
import unicodedata
from collections.abc import Iterator
from urllib.parse import unquote

from .htmltext import html_text

MAX_INPUT_CHARS = 20_000  # Google allows 8,192 in a description.
# Decoding can make one character 18. Ordinary text barely grows.
MAX_DECODED_CHARS = 2 * MAX_INPUT_CHARS
_MAX_RULED_LINES = 60

_MEETING_LINK = re.compile(
    r"(?<![a-z0-9-])(?:meet\.google\.com|hangouts\.google\.com|g\.co/meet|zoom\.us|zoom\.com"
    r"|zoomgov\.com|teams\.microsoft\.(?:com|us)|teams\.live\.com|teams\.cloud\.microsoft"
    r"|aka\.ms/jointeams|webex\.com|gotomeeting\.com|gotomeet\.me|gotowebinar\.com|meet\.goto\.com"
    r"|bluejeans\.com|whereby\.com|jit\.si|8x8\.vc|join\.skype\.com|meet\.lync\.com|chime\.aws"
    r"|ringcentral\.com|dialpad\.com|facetime\.apple\.com|discord\.gg|join\.me|uberconference\.com"
    r"|freeconferencecall\.com|daily\.co|streamyard\.com|riverside\.fm|gather\.town|livestorm\.co"
    r"|doxy\.me|call\.whatsapp\.com|signal\.link/call|t\.me/call|app\.slack\.com/huddle|starleaf\.com"
    r")(?![a-z0-9-])"
    r"|https?://(?:meet|meeting|meetings|conference|conf|vc|join)\."
    r"|(?<![a-z])(?:zoommtg|zoomus|msteams|sips?|h323|callto):"
    r"|[?&#;](?:pwd|passwd|password|passcode|pass|pin|token|tk|key|secret|access_?code)="
)
# SIP and H.323: a conferencing domain, a meeting number as the user, or IP##number.
_CONFERENCE_ADDRESS = re.compile(
    r"@(?:[a-z0-9-]{1,63}\.){0,4}(?:zoomcrc\.com|bjn\.vc|plcm\.vc|pexip\.me|lifesizecloud\.com)\b"
    r"|(?<![\w.+-])(?:\d{9,64}|\d{6,64}\.\d{1,64})(?:\.[\w.]{0,64})?@[a-z0-9]"
    r"|\d\.\d{1,3}##\d"
)
_MEET_CODE = re.compile(r"(?<![a-z0-9-])[a-z]{3}-[a-z]{4}-[a-z]{3}(?![a-z0-9-])")
# Words that name a credential whatever surrounds them.
_LABEL = re.compile(
    r"pass[ -]?(?:code|word|phrase)|passwor[dt]|kennwort|contrase(?:ñ|n)a|mot de passe|\bsenha\b"
    r"|\b(?:pwd|passwd|pw)\b|\bpass ?[:=]|\bclave\b"
    r"|\b(?:access|security|join|joining|entry|guest|host|participant|attendee|room|meeting"
    r"|conference|moderator|leader|event|webinar|session|invite)[ -](?:code|pin|key|id)s?\b"
    r"|\b(?:access|meeting|conference|webinar)[ -]numbers?\b|\blog-?in\s?[:=]|\buser ?name\b"
    r"|\bc(?:ó|o)digo de acceso\b|\bcode d.acc(?:è|e)s\b|\bid de (?:la )?r[eé]uni[oó]n\b"
    r"|\b(?:besprechungs|meeting)-?id\b|\bcredentials?\b|\btenant key\b|\bpersonal link name\b"
)
# Headings that matter only when the next line holds an address or number.
_ENDPOINT_HEADING = re.compile(
    r"\W{0,5}(?:dial|join (?:by|from|on|using|via|with)\b.{0,30}"
    r"\b(?:sip|h\.?323|video conferenc(?:e|ing) (?:device|system)))\W{0,5}"
)
# Words that do so only next to something like a value.
_WEAK_LABEL = re.compile(
    r"\bpins?\b(?=\W{0,5}$|.{0,20}\d|\s?[:=#]|\s(?:is|are)\b)|\d.{0,20}\bpin\b"
    r"|(?<!dress )(?<!zip )(?<!postal )(?<!area )\bcodes?\b(?=\W{0,5}$|.{0,20}\d|\s?[:=#]|\sis\b)"
    r"|\d.{0,12}(?<!zip )(?<!postal )(?<!area )\bcode\b"
    r"|^\W{0,5}id\W{0,3}$|(?<![?&/=_.-])\bid\b(?=\s?[:#]|\W{1,4}(?:is )?\d{3})"
)
_VALUE_FOLLOWS = frozenset({
    "is", "are", "as", "follows", "below", "here", "the", "this", "and", "for", "to", "join",
    "your",
})
_PHONE = re.compile(r"\d(?:[ ().+/-]{0,3}\d){6}")
_ENDPOINT = re.compile(r"\S@[a-z0-9]|\d{1,3}(?:\.\d{1,3}){3}|" + _PHONE.pattern)
_LONG_NUMBER = re.compile(r"\d(?:[ .-]?\d){7}")
_DIAL_SEQUENCE = re.compile(r"\d\s{0,3}(?:,,|[,;]\s{0,3}\*?\d{4,12}\s{0,3}#)|\d{3}\s{0,3}#|\*\d{1,12}#")
_DIAL = re.compile(r"\bdial(?:ing)?[ -]?in\b|\bone[ -]tap\b|\btoll[ -]?free\b|\bdial by\b|\bor dial\b")
_DIAL_WITH_NUMBER = re.compile(
    r"\bcall[ -]in\b|\bdial\b|\b(?:join|audio) by (?:phone|telephone)\b|\bby phone\b"
    r"|\b(?:phone|conference|audio) (?:call|bridge|line|conference)\b|\bbridge (?:line|number)\b"
)
_PROVIDER = re.compile(
    r"\bzoom\b|\bgoogle meet\b|\bteams\b|\bwebex\b|\bgotomeeting\b|\bskype\b|\bbluejeans\b|\bchime\b"
)
_MEETING = re.compile(r"\bmeeting\b")
_CALL_A_PERSON = re.compile(r"\b(?:call|text|contact|reach) (?!in\b|into\b)\w{1,30} (?:at|on)\b")
_DATE = re.compile(r"\b\d{4}[.-]\d{2}[.-]\d{2}\b|\b\d{1,2}[.-]\d{1,2}[.-]\d{4}\b")
# Lines that only belong to a joining block while inside one.
_BOILERPLATE = re.compile(
    r"find your local number|local numbers|phone numbers|dial by your|join (?:from|by|with|on|using|via)\b"
    r"|video (?:conferenc|system)|mobile app|room device|download teams|meeting options|for organi[sz]ers"
    r"|need help|learn more|do not edit|phone conference|\btenant\b|\bh\.?323\b|\bsip\b|reset .{0,10}pin"
    r"|privacy and security|system reference|more ways to join|\btap to\b|global call|if you are a host"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"
)
_NUMBER_FIRST = re.compile(r"\W{0,6}(?:\d|\(?[a-z][a-z .,()'-]{0,40}[:)]\s{0,3}\+\d)")
_JOIN_WORDS = frozenset({
    "join", "click", "here", "the", "a", "our", "your", "this", "now", "to", "on", "with",
    "via", "by", "using", "from", "or", "and", "meeting", "meet", "call", "webinar", "video",
    "audio", "phone", "online", "google", "zoom", "microsoft", "teams", "webex", "skype",
    "link", "in", "browser", "web", "computer", "app", "mobile", "telephone", "conference",
    "event", "session", "as", "host", "participant",
})
_PROVIDER_WORDS = frozenset({
    "google", "zoom", "microsoft", "teams", "webex", "skype",
})
_RULE = re.compile(r"\s{0,8}_{10,}\s*")
_SEPARATOR = re.compile(r"([,;|]\s+|\n+|(?<!\s)\s+(?=[(<\[]?https?://))")
_FIRST_TOKEN = re.compile(r"(\s*\S+)(\s+)(?=\S)")
# Six digits, or letters mixed with digits other than an ordinal such as "125th".
_CODE_LIKE = re.compile(r"\d{6,}|(?!\d+(?:st|nd|rd|th)$)(?=\D*\d)(?=\d*\D)\w{4,}")
_WORD = re.compile(r"\w+")


def _decoded(text: str) -> str:
    return unicodedata.normalize("NFKC", html.unescape(unquote(unquote(text)))).casefold()


def cleaning_cost(value: str) -> int:
    """Characters that cleaning ``value`` works on, up to where it gives up."""
    value = value[:MAX_INPUT_CHARS]
    return min(max(len(value), len(_decoded(value))), MAX_DECODED_CHARS + 1)


def _fold(line: str) -> str:
    """Matching form only: decoded, compatibility-normalized and without hidden characters."""
    return "".join(
        " " if char.isspace() else char for char in _decoded(line)
        if char.isspace() or unicodedata.category(char) not in ("Cc", "Cf")
    ).strip()


def _printable(line: str) -> str:
    text = "".join(
        char if char.isprintable() else " " if char.isspace() else ""
        for char in line
    )
    return " ".join(text.split())


def _labels(folded: str) -> list[re.Match[str]]:
    return [*_LABEL.finditer(folded), *_WEAK_LABEL.finditer(folded)]


def _awaited(folded: str, labels: list[re.Match[str]], before: int) -> int:
    """How many values later lines still owe after this one, as after ``Passcode:``."""
    tail = folded[max(label.end() for label in labels):]
    if tail.endswith((".", "!")) or not _VALUE_FOLLOWS.issuperset(_WORD.findall(tail)):
        return max(before - 1, 0)  # A sentence, or a label with its own value.
    return min(before + len(labels), 5)


def _is_link(folded: str) -> bool:
    return any(
        pattern.search(folded) for pattern in (_MEETING_LINK, _MEET_CODE, _CONFERENCE_ADDRESS)
    )


def _has_meeting_number(folded: str) -> bool:
    return _LONG_NUMBER.search(_DATE.sub(" ", folded)) is not None


def _is_access(folded: str) -> bool:
    """Whether a line on its own may carry a way into a meeting."""
    if _is_link(folded) or _DIAL_SEQUENCE.search(folded) or _DIAL.search(folded):
        return True
    if _DIAL_WITH_NUMBER.search(folded) and _PHONE.search(folded):
        return True
    if not _has_meeting_number(folded):
        return False
    return _PROVIDER.search(folded) is not None or (
        _MEETING.search(folded) is not None and _CALL_A_PERSON.search(folded) is None
    )


def _opens_block(folded: str) -> bool:
    if "inviting you to a scheduled" in folded:
        return True
    words = _WORD.findall(folded)
    return (
        0 < len(words) <= 12 and _JOIN_WORDS.issuperset(words)
        and (words[0] == "join" or not _PROVIDER_WORDS.isdisjoint(words))
    )


def _in_block(folded: str) -> bool:
    """Whether a line continues a joining block that has already begun."""
    if _BOILERPLATE.search(folded):
        return True
    if _PHONE.search(folded) and _NUMBER_FIRST.match(folded):
        return True
    words = folded.split()
    return len(words) == 1 and len(folded) >= 4 and any(char.isdigit() for char in folded)


def _endpoint_after(folded: list[str], index: int) -> int | None:
    """Index of the address or number announced by a heading at ``index``, if any."""
    if _ENDPOINT_HEADING.fullmatch(folded[index]) is None:
        return None
    for following in range(index + 1, min(len(folded), index + 4)):
        if folded[following]:
            return following if _ENDPOINT.search(folded[following]) else None
    return None


def _ruled_end(folded: list[str], start: int) -> int | None:
    """Index of the closing rule of a Teams-style block opened by the rule at ``start``."""
    following = [line for line in folded[start + 1:start + 8] if line.strip()][:3]
    if not any(_opens_block(line) or _is_link(line) for line in following):
        return None
    for index in range(start + 1, min(len(folded), start + _MAX_RULED_LINES)):
        if _RULE.fullmatch(folded[index]):
            return index
    return None


def _bounded(value: str) -> str:
    if len(value) <= MAX_INPUT_CHARS:
        return value
    # The last line may be cut inside a secret.
    return value[:MAX_INPUT_CHARS].rpartition("\n")[0]


def clean_description(value: str) -> str:
    """Readable lines of a description without its joining details."""
    if cleaning_cost(value) > MAX_DECODED_CHARS:
        return ""
    lines = html_text(_bounded(value)).splitlines()
    folded = [_fold(line) for line in lines]
    kept: list[str] = []
    generated = block = False
    awaited = skip_to = 0
    for index, (line, text) in enumerate(zip(lines, folded, strict=True)):
        if "-::~:~" in text or "~:~::-" in text:
            generated = not generated  # Google fences its own block with these.
            continue
        if generated or index < skip_to:
            continue
        if _RULE.fullmatch(text) and (end := _ruled_end(folded, index)) is not None:
            skip_to = end + 1
            continue
        if not any(char.isalnum() for char in text):
            if awaited and text:
                continue  # Perhaps a rule, perhaps a value made of symbols.
            clean = _printable(line)
            if clean or (kept and kept[-1]):
                kept.append(clean)
            continue
        if (endpoint := _endpoint_after(folded, index)) is not None:
            skip_to = endpoint + 1
            block = True
            continue
        labels = _labels(text)
        if labels:
            awaited = _awaited(text, labels, awaited)
            block = True
        elif _is_access(text) or _opens_block(text):
            block = True
        elif awaited:
            awaited -= 1
        elif not (block and _in_block(text)):
            block = False
            kept.append(_printable(line))
    return "\n".join(kept).strip()


def _location_parts(value: str) -> Iterator[tuple[str, str, bool]]:
    """Each part, its separator, and whether only a space parts it from a meeting link."""
    parts = [*_SEPARATOR.split(value), ""]
    for part, separator in zip(parts[::2], parts[1::2], strict=True):
        first = _FIRST_TOKEN.match(part)
        if first is not None and _is_link(_fold(first[1])):
            yield first[1], first[2], False
            yield part[first.end():], separator, True
        else:
            yield part, separator, False


def _reads_as_place(folded: str) -> bool:
    """Whether text right after a link is words, not possibly an unlabeled code."""
    words = _WORD.findall(folded)
    return (
        len(words) > 1 and any(len(word) > 1 and word.isalpha() for word in words)
        and not any(_CODE_LIKE.fullmatch(word) for word in words)
    )


def clean_location(value: str) -> str:
    """``value`` unchanged, or without the parts that hold joining details."""
    if cleaning_cost(value) > MAX_DECODED_CHARS:
        return ""
    value = _bounded(value)
    video = _PROVIDER.search(_fold(value)) is not None
    kept: list[str] = []
    dropped = False
    awaited = 0
    for part, separator, after_link in _location_parts(value):
        text = _fold(part)
        labels = _labels(text)
        drop = (
            bool(labels) or _is_access(text) or (awaited > 0 and bool(text))
            or (video and _has_meeting_number(text))
            or (after_link and not _reads_as_place(text))
        )
        if labels:
            awaited = _awaited(text, labels, awaited)
        elif drop and awaited:
            awaited -= 1
        if drop:
            dropped = True
        else:
            kept.append(part + separator)
    text = "".join(kept)
    return text.strip(" \t\r\n,;|-(<[") if dropped else text
