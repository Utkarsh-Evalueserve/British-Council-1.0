"""Text normalisation shared by tagging, geo-tagging and dedup (Unicode NFKC, script-aware)."""
from __future__ import annotations

import re
import unicodedata

# Scripts written without spaces between words: match as substrings (exact normalised phrase).
_UNSPACED = re.compile(
    r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯ᄀ-ᇿ"
    r"฀-໿ༀ-࿿က-႟ក-៿]")
_WS = re.compile(r"\s+")


def normalise(text: str | None, casefold: bool = True) -> str:
    """NFKC, optional casefold, every non letter/number/mark becomes a space, whitespace collapsed."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    if casefold:
        t = t.casefold()
    t = "".join(ch if unicodedata.category(ch)[0] in "LNM" else " " for ch in t)
    return _WS.sub(" ", t).strip()


def is_unspaced_script(text: str) -> bool:
    """True if the text contains CJK/Kana/Hangul/Thai-style characters (no word boundaries)."""
    return bool(_UNSPACED.search(text))


def is_latin_only(text: str) -> bool:
    """True if every letter is Latin script."""
    return all("LATIN" in unicodedata.name(c, "") for c in text if c.isalpha())


def primary_language(tag: str | None) -> str | None:
    """'en-GB' -> 'en'."""
    return tag.split("-")[0].lower() if tag else None
