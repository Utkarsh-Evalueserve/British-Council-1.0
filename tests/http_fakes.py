"""Shared fake HTTP helpers for collector tests."""

from src.collectors.http import PoliteFetcher


class FakeResp:
    def __init__(self, status=200, content=b"", text=""):
        self.status_code, self.content, self.text = status, content, text


class FakeSession:
    """Scripted session: robots.txt response + queue of feed responses."""
    def __init__(self, robots, feeds):
        self.headers, self.robots, self.feeds, self.calls = {}, robots, list(feeds), []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return self.robots
        r = self.feeds.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def fetcher(session, sleeps=None):
    return PoliteFetcher("TestBot/1.0", 5, 2, 2.0, True, (0, 0), session,
                         sleep=(sleeps.append if sleeps is not None else lambda s: None))


ALLOW = FakeResp(404)


ALLOW = FakeResp(404)
