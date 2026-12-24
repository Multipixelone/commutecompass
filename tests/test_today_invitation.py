"""Meeting access details are removed from calendar text; ordinary text is not.

Every address, number and code is synthetic. Removal is best effort (see the
Today README), so these cover common providers' own layouts and general rules.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from time import process_time

import pytest

from commutecompass.today.invitation import MAX_INPUT_CHARS, clean_description, clean_location

_FENCE = "-::~:~::~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~::~:~::-"
_RULE = "_" * 80
_MEET = f"""{_FENCE}
Join with Google Meet: https://meet.google.com/abc-defg-hij
Or dial: (US) +1 555-555-0100 PIN: 417283956#
More phone numbers: https://tel.meet/abc-defg-hij?pin=4172839561234&hs=7
Learn more about Meet at: https://support.google.com/a/users/answer/9282720

Please do not edit this section.
{_FENCE}"""
_MEET_COPIED = """Google Meet joining info
Video call link: https://meet.google.com/abc-defg-hij
Or dial: \u202a(US) +1 555-555-0100\u202c PIN: \u202a417 283 956\u202c#
More phone numbers: https://tel.meet/abc-defg-hij?pin=4172839561234"""
_ZOOM = """Sample Host is inviting you to a scheduled Zoom meeting.

Join Zoom Meeting
https://us02web.zoom.us/j/81273645546?pwd=SENTINELlink.1

Meeting ID: 812 7364 5546
Passcode: SENTINELpass

---

One tap mobile
+15555550100,,81273645546#,,,,*417283# US (New York)

---

Dial by your location
• +1 555 555 0100 US (New York)
        888 555 0100 US Toll-free

Meeting ID: 812 7364 5546
Passcode: 417283

Find your local number: https://us02web.zoom.us/u/kSENTINEL

---

Join by SIP
• 81273645546@zoomcrc.com

---

Join by H.323
• 192.0.2.10 (US West)

Meeting ID: 812 7364 5546
Passcode: 417283"""
_TEAMS = f"""{_RULE}
Microsoft Teams Need help?<https://aka.ms/JoinTeamsMeeting?omkt=en-US>
Join the meeting now<https://teams.microsoft.com/l/meetup-join/19%3ameeting_SENTINEL%40thread.v2/0>
Meeting ID: 812 736 455 460
Passcode: SENTINELpass
________________________________
Dial in by phone
+1 555-555-0100,,417283956#<tel:+15555550100,,417283956#> United States, New York City
Find a local number<https://dialin.teams.microsoft.com/SENTINEL?id=417283956>
Phone conference ID: 417 283 956#
Join on a video conferencing device
Tenant key: sentinel@vc.example.com
Video ID: 114 172 839 5
For organizers: Meeting options<https://teams.microsoft.com/meetingOptions/?organizerId=SENTINEL>
{_RULE}"""
_WEBEX = """Join meeting<https://example.webex.com/example/j.php?MTID=mSENTINEL>

More ways to join:

Join from the meeting link
https://example.webex.com/example/j.php?MTID=mSENTINEL

Join by meeting number
Meeting number (access code): 8127 364 5546
Meeting password: SENTINELpass (41728395 when dialing from a phone or video system)

Tap to join from a mobile device (attendees only)
+1-555-555-0100,,81273645546## US Toll

Join by phone
+1-555-555-0100 US Toll
Global call-in numbers

Join from a video system or application
Dial 81273645546@example.webex.com
You can also dial 192.0.2.20 and enter your meeting number."""
_SECRETS = ("sentinel", "abcdefghij", "417283", "8127364", "5550100")


def _assert_clean(text: str) -> None:
    # Separators must not hide a number that is still readable.
    squeezed = re.sub(r"[^a-z0-9]", "", text.casefold())
    assert [secret for secret in _SECRETS if secret in squeezed] == [], text


def _html(text: str, row: str) -> str:
    """The same invitation as markup: targets in links, bold labels."""
    lines = []
    for line in text.splitlines():
        if re.search(r"<(?:https?|tel):", line):
            line = re.sub(r"([^<>]+)<([^>]+)>", lambda m: (
                f'<a href="{html.escape(m[2])}">{html.escape(m[1]).strip()}</a>'
            ), line)
        else:
            line = re.sub(r"(https?://\S+)", r'<a href="\1">\1</a>', html.escape(line))
        lines.append(row.format(re.sub(r"^([A-Z][\w ()]*:) (.+)$", r"<b>\1</b>&nbsp;\2", line)))
    return "".join(lines)


_FORMS: dict[str, Callable[[str], str]] = {
    "plain": lambda text: f"\n{text}\n",
    "crlf": lambda text: f"\n{text}\n".replace("\n", "\r\n"),
    "br": lambda text: "<br>" + _html(text, "{}<br>"),
    "div": lambda text: _html(text, "<div>{}</div>"),
}


# Catches: a provider's own block losing its first line but keeping later codes,
# numbers or hidden link targets, or taking the author's text around it along.
@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("invitation", [_MEET, _MEET_COPIED, _ZOOM, _TEAMS, _WEBEX],
                         ids=["meet", "meet-copied", "zoom", "teams", "webex"])
def test_generated_invitations_are_removed_from_surrounding_text(invitation: str, form: str) -> None:
    before, after = "Bring the sample notes.", "Lunch follows at 200 Example St."
    text = clean_description(before + _FORMS[form](invitation) + _FORMS[form]("") + after)
    _assert_clean(text)
    assert text.startswith(before) and text.endswith(after)


# Catches: the meeting ID, and the passcode some accounts append to it, surviving
# in Zoom's SIP section when an ordinary line has ended the joining block.
@pytest.mark.parametrize("address", ["81273645546@zoomcrc.com", "81273645546.417283@zoomcrc.com"])
def test_zoom_sip_section_is_removed_after_an_ordinary_line(address: str) -> None:
    _assert_clean(clean_description(f"""Join Zoom Meeting
https://us02web.zoom.us/j/81273645546

View meeting insights with Zoom AI Companion

Join by SIP
• {address}"""))


# Catches: relying on English wording inside a block its provider delimits.
@pytest.mark.parametrize("rule", [_FENCE, _RULE], ids=["meet", "teams"])
def test_delimited_blocks_are_removed_in_any_language(rule: str) -> None:
    link = "https://meet.google.com/abc-defg-hij" if rule == _FENCE else "https://teams.microsoft.com/l/1"
    text = f"Bring notes\n{rule}\n{link}\nXyzzy plugh SENTINEL\nXyzzy\n{rule}\nLunch"
    assert clean_description(text) == "Bring notes\nLunch"


# Catches: matching raw markup or raw characters instead of what a reader sees.
@pytest.mark.parametrize("value", [
    '<a href="https://example.zoom.us/j/1?x=SENTINEL">Agenda</a>',
    '<a href="https://www.google.com/url?q=https%3A%2F%2Fmeet.google.com%2Fabc-defg-hij&amp;sa=D">Agenda</a>',
    "https://www.google.com/url?q=https://meet.google.com/abc-defg-hij&sa=D",
    "https&#58;//example.zoom&#46;us/j/SENTINEL",
    "Pass<b>wo</b>rd: SENTINEL",
    "Pass\u200bword: SENTINEL", "Pass\u00adword: SENTINEL", "Pass\u2060word: SENTINEL",
    "\uff30\uff29\uff2e: SENTINEL",
    "Passcode:\nSENTINEL", "Passcode<br><br>SENTINEL", "<p>Passcode:</p><p>SENTINEL</p>",
    "<table><tr><td>Passcode</td><td>SENTINEL</td></tr></table>",
    "Meeting ID\n812 7364 5546\nPasscode\nSENTINEL",
    "Meeting ID:\nPasscode:\n812 7364 5546\nSENTINEL",
])
def test_disguised_links_and_labels_are_recognized(value: str) -> None:
    text = clean_description(f"Bring the sample notes.<br>{value}")
    _assert_clean(text)
    assert text.startswith("Bring the sample notes.")


# Catches: rules broad enough to eat the text the field exists for.
def test_ordinary_text_and_layout_survive() -> None:
    text = """Meet at 200 Example St, New York, NY 10001
Agenda: https://example.com/agenda?item=5

- Bring your sheet music
- Dress code: black

1. Warm up 2:00-2:30
2. Lunch in room 204
Call Sam at 555-555-0100 or <sam@example.com>
Phone: +1 555-555-0100
Seats where a < b & c > d"""
    assert clean_description(text) == text
    assert clean_description(text.replace("\n", "\r\n")) == text
    markup = ("<p>Agenda</p><ul><li>One</li><li><p>Two</p></li></ul>"
              '<a href="https://example.com/map">Map</a> &amp; notes<script>hidden()</script>')
    lines = [line for line in clean_description(markup).splitlines() if line]
    assert lines == ["Agenda", "- One", "- Two", "Map (https://example.com/map) & notes"]


@pytest.mark.parametrize(("value", "expected"), [
    ("200 Example St, New York, NY 10001, https://example.zoom.us/j/1?pwd=SENTINEL",
     "200 Example St, New York, NY 10001"),
    ("https://example.zoom.us/j/1?pwd=SENTINEL, 200 Example St", "200 Example St"),
    ("200 Example St (https://meet.google.com/abc-defg-hij)", "200 Example St"),
    ("200 Example St\nhttps://example.webex.com/meet/SENTINEL\nRoom 4", "200 Example St\nRoom 4"),
    ("Room 5, 200 Example St; Passcode: SENTINEL", "Room 5, 200 Example St"),
    ("https://meet.google.com/abc-defg-hij", ""),
    ("Zoom Meeting ID 812 7364 5546", ""),
    # Nothing to remove: the calendar's own text, spacing included.
    ("  Example Hall,\n 200 Example St ", "  Example Hall,\n 200 Example St "),
    ("Example Hall https://example.com/map", "Example Hall https://example.com/map"),
])
def test_location_keeps_only_the_place(value: str, expected: str) -> None:
    assert clean_location(value) == expected


# Catches: a pattern or parser that backtracks or rescans on input built for it.
# These take well under 0.1 s, so the bound only trips on runaway growth.
@pytest.mark.parametrize("unit", [
    "<", "<a ", "</", "<!--", "<![CDATA[", "<div>", "&#", "&amp;amp;", "%25", "1 ", "1,", "(", " ",
    "pass ", "dial 1 ", "passcode\n", "abc-defg-", "https://", ", ", '<a href="https://e.example">x',
    "_" * 12 + "\njoin zoom\n",
])
def test_hostile_text_is_cleaned_quickly(unit: str) -> None:
    value = (unit * MAX_INPUT_CHARS)[:MAX_INPUT_CHARS]
    started = process_time()
    clean_description(value)
    clean_location(value)
    assert process_time() - started < 3
