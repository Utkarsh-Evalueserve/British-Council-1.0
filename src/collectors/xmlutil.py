"""Tolerant XML parsing for real-world feeds (undefined HTML entities, stray ampersands)."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET

_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_NAMED = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_BARE_AMP = re.compile(r"&(?![A-Za-z][A-Za-z0-9]*;|#\d+;|#x[0-9A-Fa-f]+;)")
_DECL = re.compile(r"^\s*<\?xml[^>]*\?>", re.I)


def parse_xml(body: bytes) -> ET.Element:
    """Parse XML; if strict parsing fails, repair undefined entities (&nbsp; ...) and bare '&' and retry.

    Raises ET.ParseError only if the repaired text is still not XML (e.g. an HTML page).
    """
    try:
        return ET.fromstring(body)
    except ET.ParseError:
        text = _DECL.sub("", body.decode("utf-8", errors="replace"))
        text = _NAMED.sub(lambda m: m.group(0) if m.group(1) in _XML_ENTITIES else html.unescape(m.group(0))
                          if html.unescape(m.group(0)) != m.group(0) else "", text)
        text = _BARE_AMP.sub("&amp;", text)
        return ET.fromstring(text)
