"""Agent and Bureau must construct when the thread has no current event loop (#903)."""

import asyncio

import pytest

from uagents.agent import _resolve_event_loop


def test_returns_the_loop_it_is_given():
    loop = asyncio.new_event_loop()
    try:
        assert _resolve_event_loop(loop) is loop
    finally:
        loop.close()


def test_uses_the_running_loop():
    async def check():
        running = asyncio.get_running_loop()
        return _resolve_event_loop(None) is running

    assert asyncio.run(check()) is True


def test_creates_a_loop_when_the_policy_has_none(monkeypatch):
    class NoLoopPolicy:
        def get_event_loop(self):
            raise RuntimeError("There is no current event loop in thread 'MainThread'.")

    monkeypatch.setattr(asyncio, "get_event_loop_policy", lambda: NoLoopPolicy())

    loop = _resolve_event_loop(None)

    assert isinstance(loop, asyncio.AbstractEventLoop)
    assert not loop.is_closed()
    loop.close()


def test_creates_a_loop_when_the_policy_is_gone(monkeypatch):
    monkeypatch.delattr(asyncio, "get_event_loop_policy", raising=False)

    loop = _resolve_event_loop(None)

    assert isinstance(loop, asyncio.AbstractEventLoop)
    loop.close()
