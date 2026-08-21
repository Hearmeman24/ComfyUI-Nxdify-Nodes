"""Reference-image hosting: fall through to the next host when one is blocked.

Run: python test_ref_hosts.py   (no network, no GPU — everything is faked)
"""
import asyncio

import aiohttp

import nxdify_node
from nxdify_node import NxdifyNode


class FakeResp:
    def __init__(self, status=200, json_body=None, text_body=""):
        self.status = status
        self._json = json_body
        self._text = text_body

    async def json(self, content_type=None):
        return self._json

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Routes post/get by URL substring to a scripted handler, and records calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def _resolve(self, url, **kw):
        self.calls.append((url, kw))
        for key, handler in self.routes.items():
            if key in url:
                return handler() if callable(handler) else handler
        raise AssertionError(f"unrouted URL: {url}")

    def post(self, url, **kw):
        return self._resolve(url, **kw)

    def get(self, url, **kw):
        return self._resolve(url, **kw)


TMPFILES_OK = FakeResp(200, {"data": {"url": "https://tmpfiles.org/abc123/image.jpg"}})
VIEWER_PAGE = FakeResp(200, text_body='<a href="https://tmpfiles.org/dl/abc123/image.jpg">dl</a>')
JPEG = b"\xff\xd8\xff\xdb" + b"\x00" * 64


def refused():
    raise aiohttp.ClientConnectionError(
        "Cannot connect to host tmpfiles.org:443 ssl:default [The remote computer refused the network connection]"
    )


def run(session, **kw):
    node = NxdifyNode()
    return asyncio.run(node.upload_ref_with_retry(JPEG, session, idx=1, **kw))


def test_tmpfiles_first_when_it_works():
    s = FakeSession({"api/v1/upload": TMPFILES_OK, "tmpfiles.org/abc123": VIEWER_PAGE})
    url = run(s)
    assert url == "https://tmpfiles.org/dl/abc123/image.jpg", url
    assert not any("catbox" in u for u, _ in s.calls), "catbox must not be touched when tmpfiles works"


def test_falls_back_to_catbox_when_tmpfiles_is_blocked():
    s = FakeSession({
        "tmpfiles.org": refused,
        "catbox.moe": FakeResp(200, text_body="https://files.catbox.moe/oh98bz.jpg\n"),
    })
    url = run(s)
    assert url == "https://files.catbox.moe/oh98bz.jpg", url
    ua = next(kw["headers"]["User-Agent"] for u, kw in s.calls if "catbox" in u)
    assert "Python" not in ua, f"catbox drops Python user-agents, got {ua!r}"
    tmp_calls = [u for u, _ in s.calls if "tmpfiles" in u]
    assert len(tmp_calls) == 1, f"a refused connection must not be retried with backoff, got {tmp_calls}"


def test_retries_a_transient_tmpfiles_error_before_moving_on():
    slept = []
    seq = [FakeResp(500, {"error": "nope"}), TMPFILES_OK]

    async def no_sleep(s):
        slept.append(s)

    nxdify_node.asyncio.sleep, real = no_sleep, nxdify_node.asyncio.sleep
    try:
        s = FakeSession({"api/v1/upload": lambda: seq.pop(0), "tmpfiles.org/abc123": VIEWER_PAGE})
        url = run(s)
    finally:
        nxdify_node.asyncio.sleep = real
    assert url == "https://tmpfiles.org/dl/abc123/image.jpg", url
    assert slept == [2], f"expected one backoff before the successful retry, got {slept}"


def test_raises_a_useful_error_when_every_host_fails():
    s = FakeSession({"tmpfiles.org": refused, "catbox.moe": refused})
    try:
        run(s)
    except ValueError as e:
        msg = str(e)
        assert "tmpfiles" in msg and "catbox" in msg, msg
        assert "blocking" in msg, "the error should point at a blocked network, not just repeat the stack"
    else:
        raise AssertionError("expected a ValueError when no host is reachable")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
    print("all ok")
