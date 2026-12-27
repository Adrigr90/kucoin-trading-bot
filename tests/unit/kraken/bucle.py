"""An event loop whose time is only what is waited for: a wait of 40 s takes nothing, and ends in
the second 40 exactly."""

from __future__ import annotations

import asyncio
import heapq
from collections.abc import Coroutine
from typing import Any


class Bucle(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.ahora = 0.0

    def time(self) -> float:
        return self.ahora

    def run_in_executor(self, executor: Any, func: Any, *args: Any) -> Any:
        """Here and now: the time does not know how long a thread takes."""
        done = self.create_future()
        try:
            done.set_result(func(*args))
        except Exception as exc:
            done.set_exception(exc)
        return done

    def _run_once(self) -> None:
        """With nothing to do now, it is already the time of the next timer."""
        timers = self._scheduled  # type: ignore[attr-defined]
        while timers and timers[0]._cancelled:
            self._timer_cancelled_count -= 1  # type: ignore[attr-defined]
            heapq.heappop(timers)._scheduled = False
        if timers and not self._ready:  # type: ignore[attr-defined]
            self.ahora = max(self.ahora, timers[0]._when)
        super()._run_once()  # type: ignore[misc]


def corre_sin_reloj[T](coroutine: Coroutine[Any, Any, T]) -> T:
    with asyncio.Runner(loop_factory=Bucle) as runner:
        return runner.run(coroutine)
