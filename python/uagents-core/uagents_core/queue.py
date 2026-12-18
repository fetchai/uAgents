"""Generic per-agent buffer with round-robin scheduling."""

import asyncio
import contextlib
import logging
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Callable, Generic, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class FairBuffer(Generic[T]):
    """Per-agent buffer with round-robin scheduling.

    Items are grouped by agent address.  ``pop`` cycles through agents so
    no single agent can starve others.  Optional ``on_overflow`` receives
    the items dropped by an overflowing ``push``, and ``drop_notice`` may
    inject a synthetic item when recorded drops are consumed on ``pop``.
    """

    def __init__(
        self,
        per_agent_cap: int,
        *,
        on_overflow: Callable[[str, list[T]], None] | None = None,
        drop_notice: Callable[[str, int, datetime], T | None] | None = None,
    ) -> None:
        if per_agent_cap < 1:
            raise ValueError("per_agent_cap must be >= 1")

        self._buffers: OrderedDict[str, list[T]] = OrderedDict()
        self._per_agent_cap = per_agent_cap
        self._wake: asyncio.Event = asyncio.Event()
        self._drops: dict[str, tuple[int, datetime]] = {}
        self._is_shutdown = False
        self._on_overflow = on_overflow
        self._drop_notice = drop_notice
        self._in_overflow_hook = False

    @property
    def is_shutdown(self) -> bool:
        return self._is_shutdown

    def push(self, address: str, items: list[T]) -> bool:
        """Buffer items for an agent, dropping overflow.

        Returns ``False`` if the buffer has been shut down.
        """
        if not items:
            return True

        if self._is_shutdown:
            return False

        buffer = self._buffers.setdefault(address, [])
        remaining = self._per_agent_cap - len(buffer)

        if remaining > 0:
            if remaining >= len(items):
                buffer.extend(items)
            else:
                buffer.extend(items[:remaining])
                self._record_drop(address, len(items) - remaining)
                self._notify_overflow(address, items[remaining:])
            self._wake.set()
        else:
            self._record_drop(address, len(items))
            self._notify_overflow(address, items)

        return True

    async def pop(
        self,
        max_items: int,
        timeout: float = 1.0,
    ) -> tuple[str, list[T]] | None:
        """Take up to *max_items* from the next agent.

        Blocks until items are available.  Returns ``None`` only when the
        buffer has been shut down and is empty (the caller's signal to exit).

        During shutdown, returns remaining items without waiting so the
        consumer can drain the buffer.  The served agent is rotated to the
        back of the queue.
        """
        if max_items < 1:
            raise ValueError("max_items must be >= 1")

        while not self._buffers:
            if self._is_shutdown:
                return None
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)

        address, items = self._buffers.popitem(last=False)
        drops = self._drops.pop(address, None)

        notice: T | None = None
        if drops is not None:
            count, first_drop_at = drops
            if self._drop_notice is not None:
                notice = self._guarded_drop_notice(address, count, first_drop_at)
            else:
                logger.warning(
                    "Dropped %d item(s) for %s due to full buffer", count, address
                )

        item_limit = max_items - 1 if notice is not None else max_items
        if len(items) > item_limit:
            self._buffers[address] = items[item_limit:]
            items = items[:item_limit]

        if notice is not None:
            items.append(notice)

        return address, items

    def shutdown(self) -> None:
        """Stop accepting new items and unblock any waiting ``pop()``."""
        self._is_shutdown = True
        self._wake.set()

    def _record_drop(self, address: str, count: int) -> None:
        prev_count, first_at = self._drops.get(address, (0, _utc_now()))
        self._drops[address] = (prev_count + count, first_at)

    def _notify_overflow(self, address: str, dropped: list[T]) -> None:
        """Hand dropped items back to the producer's ``on_overflow`` hook.

        Re-entrant calls are suppressed: the buffer is at cap whenever this
        fires, so a callback that re-pushes the dropped items would recurse
        without bound.
        """
        if self._on_overflow is None or self._in_overflow_hook:
            return
        self._in_overflow_hook = True
        try:
            self._on_overflow(address, dropped)
        except Exception:  # noqa: BLE001 - hooks must never raise into push
            logger.exception("on_overflow callback failed for %s", address)
        finally:
            self._in_overflow_hook = False

    def _guarded_drop_notice(
        self, address: str, count: int, first_drop_at: datetime
    ) -> T | None:
        """Call the ``drop_notice`` hook, treating failures as ``None``."""
        try:
            return self._drop_notice(address, count, first_drop_at)
        except Exception:  # noqa: BLE001 - hooks must never raise into pop
            logger.exception("drop_notice callback failed for %s", address)
            return None
