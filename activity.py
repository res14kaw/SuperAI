"""Track cancellable inference streams and native workspace runs."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass

from tools import ExecutionCancellation


@dataclass(eq=False)
class Activity:
    cancellation: ExecutionCancellation
    stream_task: asyncio.Task | None


class Activities:
    def __init__(self):
        self.active = set()

    @contextmanager
    def track(self, *, stream=False):
        task = asyncio.current_task() if stream else None
        activity = Activity(ExecutionCancellation(), task)
        self.active.add(activity)
        try:
            yield activity.cancellation
        finally:
            self.active.discard(activity)

    def stop(self):
        count = 0
        for activity in tuple(self.active):
            task = activity.stream_task
            if task is not None and (task.done() or task.cancelling()):
                task = None
            if not activity.cancellation.cancelled:
                activity.cancellation.cancel()
                count += 1
            elif task is not None:
                count += 1
            if task is not None:
                task.cancel()
        return count
