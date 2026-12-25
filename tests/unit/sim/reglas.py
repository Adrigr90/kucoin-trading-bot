"""A refusal checked by its rule, for ``tools/mutantes_sim.py``: when nothing is
refused, or something else refuses it, the test fails with an ``AssertionError`` that names
the rule, not with a harness error that measures nothing."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from kbot.ledger.book import LedgerError
from kbot.ledger.entries import EntryError
from kbot.sim.ramas import Resolucion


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


@contextmanager
def admite(regla: str) -> Iterator[None]:
    """What the engine books, the ledger takes: a refusal is a failure of the rule of the test.
    It also decorates the functions of the engine that a file of tests calls."""
    try:
        yield
    except (EntryError, LedgerError) as error:
        raise AssertionError(f"{regla} | rechazado: {type(error).__name__}: {error}") from error


def sola(regla: str, resoluciones: Sequence[Resolucion]) -> Resolucion:
    """The only component there is, or the rule of the test."""
    assert len(resoluciones) == 1, f"{regla} | one component: {resoluciones}"
    return resoluciones[0]
