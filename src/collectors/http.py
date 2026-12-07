"""Polite HTTP: robots.txt, randomised delays, exponential backoff, clear User-Agent."""
from __future__ import annotations

import logging
import random
import time
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import requests

log = logging.getLogger(__name__)
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 120   # never wait longer than this for one retry (seconds)


class RobotsDisallowed(Exception):
    """The URL is disallowed for our User-Agent by robots.txt."""


@dataclass
class FetchResult:
    url: str
    status: int | None
    body: bytes
    attempts: int
    final_url: str = ""
    content_type: str = ""


class PoliteFetcher:
    """GET wrapper. Never bypasses robots.txt, paywalls, logins or CAPTCHAs."""

    def __init__(self, user_agent: str, timeout: int, max_retries: int, backoff: float,
                 respect_robots: bool = True, delay_range: tuple[float, float] = (1.0, 3.0),
                 session: requests.Session | None = None, sleep=time.sleep) -> None:
        self.ua, self.timeout, self.max_retries, self.backoff = user_agent, timeout, max_retries, backoff
        self.respect_robots, self.delay_range = respect_robots, delay_range
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self._sleep = sleep
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last_request = 0.0

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.session.get(f"{origin}/robots.txt", timeout=self.timeout)
                if r.status_code in (401, 403):
                    rp.disallow_all = True
                elif r.status_code >= 400:
                    rp.allow_all = True  # no robots.txt published
                else:
                    rp.parse(r.text.splitlines())
                self._robots[origin] = rp
            except requests.RequestException as exc:
                log.warning("robots.txt unreachable for %s (%s); treating as disallowed", origin, exc)
                self._robots[origin] = None
        rp = self._robots[origin]
        return rp is not None and rp.can_fetch(self.ua, url)

    def site_maps(self, url: str) -> list[str]:
        """Sitemap URLs declared in the site's robots.txt (empty if none / not fetched)."""
        parts = urlsplit(url)
        self._allowed(url)
        rp = self._robots.get(f"{parts.scheme}://{parts.netloc}")
        return list(rp.site_maps() or []) if rp is not None else []

    def _polite_wait(self) -> None:
        wait = random.uniform(*self.delay_range) - (time.monotonic() - self._last_request)
        if wait > 0:
            self._sleep(wait)

    def get(self, url: str, max_redirects: int = 5) -> FetchResult:
        """Fetch with robots check on every hop, delays and retries.

        Raises RobotsDisallowed / RequestException. Redirects are followed manually so that
        robots.txt is honoured on each host we are sent to.
        """
        current = url
        for _ in range(max_redirects + 1):
            if self.respect_robots and not self._allowed(current):
                raise RobotsDisallowed(current)
            res = self._get_once(current)
            loc = res.headers.get("Location") if res.status in (301, 302, 303, 307, 308) else None
            if loc:
                current = urljoin(current, loc)
                continue
            res.final_url = current
            return res
        raise requests.TooManyRedirects(f"too many redirects: {url}")

    def _get_once(self, url: str) -> FetchResult:
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 2):
            self._polite_wait()
            try:
                resp = self.session.get(url, timeout=self.timeout, allow_redirects=False)
                self._last_request = time.monotonic()
                if resp.status_code in RETRY_STATUS and attempt <= self.max_retries:
                    wait = self.backoff ** attempt
                    ra = (getattr(resp, "headers", None) or {}).get("Retry-After")
                    if ra and str(ra).strip().isdigit():       # the site told us how long to wait: obey it
                        wait = max(wait, min(int(ra), MAX_RETRY_AFTER))
                    log.warning("HTTP %s from %s (attempt %d); waiting %.0fs", resp.status_code, url, attempt, wait)
                    self._sleep(wait)
                    continue
                headers = getattr(resp, "headers", None) or {}
                out = FetchResult(url, resp.status_code, resp.content, attempt, url,
                                  str(headers.get("Content-Type", "")))
                out.headers = headers  # type: ignore[attr-defined]
                return out
            except requests.RequestException as exc:
                self._last_request = time.monotonic()
                last_exc = exc
                log.warning("Request error for %s (attempt %d): %s", url, attempt, exc)
                if attempt <= self.max_retries:
                    self._sleep(self.backoff ** attempt)
        raise last_exc or requests.RequestException(f"failed: {url}")
