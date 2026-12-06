"""Bounded notifications for clients sharing a SuperAI chat database."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal, NotRequired, TypedDict


class ChatChange(TypedDict):
    kind: Literal["ready", "reset", "thread", "message", "project"]
    thread_id: NotRequired[int]
    deleted: NotRequired[bool]


class ChatSync:
    MAX_CLIENTS = 64
    BUFFER_SIZE = 32

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._subscribers: set[asyncio.Queue[ChatChange]] = set()

    def publish(self, changes: tuple[ChatChange, ...]) -> None:
        # FastAPI's synchronous handlers can commit from a worker thread.
        self._loop.call_soon_threadsafe(self._broadcast, changes)

    def _broadcast(self, changes: tuple[ChatChange, ...]) -> None:
        for queue in self._subscribers:
            if queue.qsize() + len(changes) > queue.maxsize:
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"kind": "reset"})
            else:
                for change in changes:
                    queue.put_nowait(change)

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Queue[ChatChange] | None]:
        if len(self._subscribers) >= self.MAX_CLIENTS:
            yield None
            return
        queue: asyncio.Queue[ChatChange] = asyncio.Queue(maxsize=self.BUFFER_SIZE)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)
