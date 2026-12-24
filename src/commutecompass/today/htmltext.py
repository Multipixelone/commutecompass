"""Untrusted calendar HTML as plain lines, using only the standard library."""

import re
from html.parser import HTMLParser

_BREAKS = frozenset({
    "address", "article", "blockquote", "div", "dl", "dt", "dd", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "ol", "p", "pre", "section", "table",
    "tr", "ul",
})
_HIDDEN = frozenset({"script", "style", "title", "template"})
# Plain descriptions write <https://...> and <name@...>, which are not tags.
_ANGLE_TEXT = re.compile(r"<(?=(?:https?|mailto|tel):|[^<>\s\"'=]{1,254}@)", re.IGNORECASE)


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden: list[str] = []
        self._link: tuple[str, int] | None = None

    def _finish_link(self) -> None:
        if self._link is None:
            return
        href, start = self._link
        self._link = None
        # Show the target: it is useful, and a hidden one could be a meeting.
        if href not in "".join(self.parts[start:]):
            self.parts.append(f" ({href})")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN:
            self._hidden.append(tag)
        if self._hidden:
            return
        if tag == "br" or tag in _BREAKS:
            if self.parts[-1:] != ["\n- "]:  # <li><p>text stays on the item's line.
                self.parts.append("\n- " if tag == "li" else "\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag == "a":
            self._finish_link()
            href = (dict(attrs).get("href") or "").strip()
            if href.casefold().startswith(("http://", "https://")):
                self._link = "".join(href.split()), len(self.parts)

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag == self._hidden[-1]:
                self._hidden.pop()
        elif tag == "a":
            self._finish_link()
        elif tag in _BREAKS and tag != "li":
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def html_text(value: str) -> str:
    """Text of ``value``; plain text passes through with its own line breaks."""
    reader = _Reader()
    reader.feed(_ANGLE_TEXT.sub("&lt;", value))
    reader.close()
    reader._finish_link()
    return "".join(reader.parts)
