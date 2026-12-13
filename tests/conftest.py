"""Shared fixtures: fixture loader and a fake HTTP transport routed by URL."""
import json
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIX = Path(__file__).parent / "fixtures"
TEST_EMAIL = "tests@example.com"
TEST_UA = f"CPDD ({TEST_EMAIL})"


def load(name: str):
    return json.loads((FIX / name).read_text())


def body(name: str) -> bytes:
    return (FIX / name).read_bytes()


class FakeTransport:
    """transport(url, headers, timeout) -> (status, headers, body_bytes).

    `routes` is a list of (substring, responder); first match wins. A responder is
    either a tuple (status, headers, body) or a callable(url) returning one, or an
    Exception instance/class to raise (network failure / timeout).
    """

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls: list[str] = []

    def __call__(self, url, headers, timeout):
        self.calls.append(url)
        for needle, responder in self.routes:
            if needle in url:
                if callable(responder) and not isinstance(responder, type):
                    responder = responder(url)
                if isinstance(responder, BaseException) or (
                    isinstance(responder, type) and issubclass(responder, BaseException)
                ):
                    raise responder if isinstance(responder, BaseException) else responder()
                return responder
        return (404, {}, b"{}")


def ok(data, **hdrs):
    h = {"content-type": "application/json", **hdrs}
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return (200, h, raw)


@pytest.fixture
def fix():
    return load


@pytest.fixture(autouse=True)
def _identified_and_offline(monkeypatch):
    """Every test runs with a User-Agent e-mail set and with the real network switched off."""
    monkeypatch.setenv("USER_AGENT_EMAIL", TEST_EMAIL)

    def no_network(*args, **kwargs):
        raise AssertionError(f"test attempted a real network request: {args[:1]}")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
