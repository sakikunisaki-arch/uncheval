"""Event log between the workers and the window.

Work runs in the background and only writes here. The window can disconnect, reload or
open late: it asks for everything after the last event it saw, and nothing gets lost.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable
from typing import Any

HEARTBEAT_SECONDS = 15


class EventHub:
    def __init__(self, size: int = 5000) -> None:
        self._events: deque[tuple[int, str]] = deque(maxlen=size)
        self._last = 0
        self._wake = asyncio.Event()
        self._closed = False
        #: Set by the desktop window, which tells the user who may be in Resolve meanwhile.
        self.on_attention: Callable[[], None] | None = None

    @property
    def last_id(self) -> int:
        return self._last

    def publish(self, topic: str, **data: Any) -> int:
        self._last += 1
        payload = json.dumps({"id": self._last, "topic": topic, **data}, ensure_ascii=False, default=str)
        self._events.append((self._last, payload))
        wake, self._wake = self._wake, asyncio.Event()
        wake.set()
        return self._last

    def attention(self) -> None:
        """Long work has ended, or an answer is needed."""
        if self.on_attention and not self._closed:
            self.on_attention()

    def close(self) -> None:
        self._closed = True
        self._wake.set()

    async def stream(self, after: int) -> AsyncIterator[str]:
        """Server-sent events, starting after the given id."""
        yield "retry: 1000\n\n"
        while not self._closed:
            wake = self._wake
            oldest = self._events[0][0] if self._events else self._last + 1
            if after > self._last or after < oldest - 1:
                # The window belongs to an earlier launch, or was away too long: it has to
                # read the whole state again instead of continuing with a gap.
                after = self._last
                yield f"id: {after}\ndata: {json.dumps({'id': after, 'topic': 'resync'})}\n\n"
            for event_id, payload in [e for e in self._events if e[0] > after]:
                after = event_id
                yield f"id: {event_id}\ndata: {payload}\n\n"
            if wake.is_set():
                continue
            try:
                await asyncio.wait_for(wake.wait(), HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": keep-alive\n\n"
