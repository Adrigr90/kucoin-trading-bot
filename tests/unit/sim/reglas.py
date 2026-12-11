"""A refusal checked by its rule, for ``tools/mutantes_sim.py``: when nothing is
refused, or something else refuses it, the test fails with an ``AssertionError`` that names
the rule, not with a harness error that measures nothing."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass
class Rechazo:
    value: BaseException | None = None


@contextmanager
def rechaza(
    regla: str,
    exc: type[BaseException] | tuple[type[BaseException], ...],
    match: str | None = None,
) -> Iterator[Rechazo]:
    caught = Rechazo()
    try:
        yield caught
    except Exception as error:
        if not isinstance(error, exc) or (match is not None and not re.search(match, str(error))):
            raise AssertionError(
                f"{regla} | rechazado por otro motivo: {type(error).__name__}: {error}"
            ) from error
        caught.value = error
        return
    raise AssertionError(f"{regla} | no se rechaza")
