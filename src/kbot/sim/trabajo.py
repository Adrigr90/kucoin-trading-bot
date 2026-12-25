"""The limit of work of a replay (02 §7.2.12, point 13).

The cost of a result is that of its worlds, each with its components and their branches: the
product has no useful bound. So the work is counted, in events played (never in time: the same
data gives the same count on any machine), and shared by all that is nested: the branches inside
a component, the lines that go on by themselves and the worlds. When it runs out, nothing of
what was being worked out is used.

One for each time that an event or a memory is applied to a position, also when what is booked is
played again (F5E2C-09), and one for each that a line takes and leaves out. It is always paid
before it is done.
"""

from __future__ import annotations

from dataclasses import dataclass

# Events played for one result: some 2 s on the server, and 12 s with the dearest life that
# ``tools.medir_trabajo`` makes up (02 §7.5.19).
B_TRABAJO = 5_000


class SinTrabajo(Exception):
    """The work of a result has run out."""


@dataclass
class Trabajo:
    """What is left. One for each result: it is spent, never given back."""

    limite: int
    hecho: int = 0

    def __post_init__(self) -> None:
        if self.limite < 1:
            raise ValueError("the limit of work is at least 1")

    def gastar(self, sucesos: int) -> None:
        self.hecho += sucesos
        if self.hecho > self.limite:
            raise SinTrabajo(f"more than {self.limite} events played")


__all__ = ["B_TRABAJO", "SinTrabajo", "Trabajo"]
