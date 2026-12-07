"""Polite HTTP: robots.txt, randomised delays, exponential backoff, clear User-Agent."""
from __future__ import annotations

import logging
import random
import time
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class RobotsDisallowed(Exception):
    """The URL is disallowed for our User-Agent by robots.txt."""


@dataclass
class FetchResult:
    url: str
    status: int | None
    body: bytes
    attempts: int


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

    def _polite_wait(self) -> None:
        wait = random.uniform(*self.delay_range) - (time.monotonic() - self._last_request)
        if wait > 0:
            self._sleep(wait)

    def get(self, url: str) -> FetchResult:
        """Fetch with robots check, delay and retries. Raises RobotsDisallowed / RequestException."""
        if self.respect_robots and not self._allowed(url):
            raise RobotsDisallowed(url)
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 2):
            self._polite_wait()
            try:
                resp = self.session.get(url, timeout=self.timeout)
                self._last_request = time.monotonic()
                if resp.status_code in RETRY_STATUS and attempt <= self.max_retries:
                    log.warning("HTTP %s from %s (attempt %d)", resp.status_code, url, attempt)
                    self._sleep(self.backoff ** attempt)
                    continue
                return FetchResult(url, resp.status_code, resp.content, attempt)
            except requests.RequestException as exc:
                self._last_request = time.monotonic()
                last_exc = exc
                log.warning("Request error for %s (attempt %d): %s", url, attempt, exc)
                if attempt <= self.max_retries:
                    self._sleep(self.backoff ** attempt)
        raise last_exc or requests.RequestException(f"failed: {url}")
