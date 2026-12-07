"""Normalisation helpers: canonical URLs (D-001), UTC dates (Q-001), domains, titles."""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAMS = {"gclid", "fbclid", "msclkid", "ref", "source", "campaign"}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_TAG = re.compile(r"<[^>]+>")


def canonicalize_url(url: str) -> str:
    """D-001: lowercase host, drop fragment and default port, strip tracking params, sort query."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    netloc = host if port is None or port == _DEFAULT_PORTS.get(scheme) else f"{host}:{port}"
    query = sorted(
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    )
    return urlunsplit((scheme, netloc, parts.path or "/", urlencode(query), ""))


def domain_of(url: str | None) -> str | None:
    """Publisher domain without leading 'www.'; None if unparseable."""
    if not url:
        return None
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else (host or None)


def parse_pub_date(raw: str | None, now: datetime | None = None,
                   skew: timedelta = timedelta(days=1)) -> datetime | None:
    """Parse an RFC-822 feed date to aware UTC. Reject impossible/future dates (Q-001)."""
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    if dt > (now or datetime.now(timezone.utc)) + skew:
        return None
    return dt


def strip_html(text: str | None) -> str:
    """Remove tags/entities, collapse whitespace."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub(" ", html.unescape(text)))).strip()


def split_title_source(title: str, source_name: str | None) -> str:
    """Google News appends ' - <Publisher>' to titles; remove it when it matches the source."""
    title = title.strip()
    if source_name and title.endswith(f" - {source_name}"):
        return title[: -len(source_name) - 3].rstrip()
    return title
