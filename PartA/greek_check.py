"""
The Greek check from the assignment (Section 1), used by both the crawler and
the notebook so they always agree.

    1. Remove <script>, <style> and all HTML tags, so only the visible text is left.
    2. A word is a sequence of letters (any alphabet). Numbers, punctuation and
       symbols are ignored.
    3. A Greek word is a word whose letters are all in U+0370-03FF or U+1F00-1FFF.
    4. Greek share = Greek words / all words.
    5. The website is Greek if the Greek share is 0.5 or more.
    A homepage with no words is blank: it is left out of the list entirely.

"Remove all HTML tags" can be implemented in slightly different ways, and the
organizer's exact code is unknown. So the text is extracted in several ways
and each share is recorded:

    spaced   tags removed, text pieces joined with spaces   (e.g. BeautifulSoup get_text(" "))
    joined   tags removed, text pieces joined with nothing  (e.g. get_text(), lxml text_content())
    visible  like spaced, but also without <head>/<title>, <noscript>, <template>
    naive    regex tag strip on the raw HTML, entities NOT decoded

`spaced` is the reference share, and the one that decides (see `accept`).
The others are recorded for analysis; strict mode also requires all of them.
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field

import lxml.html
from lxml import etree

THRESHOLD = 0.5

# A word = a maximal run of letters of any alphabet. [^\W\d_] is "a word
# character that is not a digit or underscore", i.e. a letter.
WORD = re.compile(r"[^\W\d_]+")
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>", re.I)
_SCRIPT_STYLE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.I | re.S)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_TAG = re.compile(r"<[^>]+>")


def is_greek_word(word: str) -> bool:
    for c in word:
        o = ord(c)
        if not (0x0370 <= o <= 0x03FF or 0x1F00 <= o <= 0x1FFF):
            return False
    return True


def greek_share(text: str) -> tuple[float | None, int, int]:
    """(share, greek_words, words) for a piece of text. share is None if the
    text has no words at all (a blank page)."""
    words = WORD.findall(text)
    if not words:
        return None, 0, 0
    greek = sum(1 for w in words if is_greek_word(w))
    return greek / len(words), greek, len(words)


@dataclass
class Check:
    share: float | None          # reference share ("spaced"); None = blank page
    greek_words: int
    words: int
    shares: dict[str, float | None] = field(default_factory=dict)  # per variant
    text: str = ""               # the reference text (what gets saved)
    title: str = ""
    lang: str = ""
    links: list[str] = field(default_factory=list)   # raw href values
    meta_robots: list[str] = field(default_factory=list)
    meta_tdm: str = ""

    @property
    def blank(self) -> bool:
        return self.share is None

    def accept(self, threshold: float = THRESHOLD, strict: bool = False) -> bool:
        """Greek by the assignment rule, on the spaced share (text pieces joined
        with spaces, so words in neighbouring tags stay separate words).
        strict=True also requires joined, visible and naive."""
        names = ("spaced", "joined", "visible", "naive") if strict else ("spaced",)
        vals = [self.shares.get(n) for n in names]
        vals = [v for v in vals if v is not None]
        return bool(vals) and self.share is not None and min(vals) >= threshold


def _naive_text(raw: str) -> str:
    t = _SCRIPT_STYLE.sub(" ", raw)
    t = _COMMENT.sub(" ", t)
    return _TAG.sub(" ", t)


def _drop(el) -> None:
    """Remove an element but keep the text after it. A comment placed before or
    after <html> (common in CMS output) has no parent element; it is not part of
    the page text anyway, so it is simply left alone."""
    if el.getparent() is not None:
        el.drop_tree()


def check_html(raw: str, bot_name: str = "", want_links: bool = True) -> Check:
    """Run the Greek check on a homepage's HTML (already decoded to str)."""
    raw = _XML_DECL.sub("", raw, count=1)
    try:
        doc = lxml.html.document_fromstring(raw) if raw.strip() else None
    except (etree.ParserError, ValueError):
        doc = None
    if doc is None:
        s, g, n = greek_share(html_lib.unescape(_naive_text(raw)))
        return Check(s, g, n, {"spaced": s, "joined": s, "visible": s, "naive": s})

    # Things the crawler needs besides the share
    title_el = doc.find(".//title")
    title = (title_el.text_content().strip() if title_el is not None else "")[:300]
    lang = doc.get("lang") or ""
    links = [h for h in doc.xpath("//a/@href")] if want_links else []
    robots_meta, tdm = [], ""
    for m in doc.xpath("//meta[@name and @content]"):
        name = m.get("name", "").strip().lower()
        if name in ("robots", bot_name.lower()):
            robots_meta.append(m.get("content", "").strip().lower())
        elif name == "tdm-reservation":
            tdm = m.get("content", "").strip().lower()

    # 1. remove script, style, comments and processing instructions
    for el in doc.xpath("//script|//style|//comment()|//processing-instruction()"):
        _drop(el)  # keeps the text that follows the element
    shares: dict[str, float | None] = {}
    spaced = " ".join(doc.itertext())
    shares["spaced"], g, n = greek_share(spaced)
    shares["joined"] = greek_share(doc.text_content())[0]
    for el in doc.xpath("//head|//noscript|//template"):
        _drop(el)
    shares["visible"] = greek_share(" ".join(doc.itertext()))[0]
    shares["naive"] = greek_share(_naive_text(raw))[0]

    text = " ".join(spaced.split())  # collapse whitespace for storage
    return Check(shares["spaced"], g, n, shares, text, title, lang, links, robots_meta, tdm)
