"""A limit for the whole of something that may hang. What is in the libraries limits each part."""

from __future__ import annotations

import threading
from collections.abc import Callable


def en_plazo[T](segundos: float, hace: Callable[[], T]) -> T:
    """What ``hace`` gives, or ``TimeoutError`` if it takes longer. One that hangs is left behind:
    neither the pass nor the end of the program waits for it, and what it gives later is lost."""
    given: list[T] = []
    failed: list[Exception] = []

    def run() -> None:
        try:
            given.append(hace())
        except Exception as error:
            failed.append(error)

    working = threading.Thread(target=run, daemon=True)
    working.start()
    working.join(segundos)
    if failed:
        raise failed[0]
    if not given:
        raise TimeoutError(f"no acaba en {segundos:g} s")
    return given[0]


__all__ = ["en_plazo"]
