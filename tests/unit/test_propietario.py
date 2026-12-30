"""The tool of the owner (02 §7.8.2) without a base: what it does not even send, and what it does
with a record that it does not understand. The rules OW1 to OW5 are those of
``tests/db/test_propietario_db.py``."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from kbot import propietario
from kbot.propietario import Consola, main
from kbot.watchdog.resumen import NoDisponible, Resumen

AT = datetime(2027, 1, 5, 12, tzinfo=UTC)
CUENTA = (7, "simulada-1", Decimal(10000), AT)


class Base:
    """A connection that answers with what it has for each text, and keeps what it is told."""

    def __init__(self, answers: dict[str, list[Any]] | None = None) -> None:
        self.answers = {propietario.CUENTA: [CUENTA]} | (answers or {})
        self.told: list[tuple[str, Any]] = []
        self.rows: list[Any] = []

    def __enter__(self) -> Base:
        return self

    def __exit__(self, *_: object) -> None: ...

    def transaction(self) -> Base:
        return self

    def execute(self, sql: str, args: Any = None) -> Base:
        self.told.append((sql, args))
        self.rows = next((v for k, v in self.answers.items() if sql.startswith(k)), [])
        return self

    def fetchall(self) -> list[Any]:
        return self.rows

    def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None


def run(base: Any, *argv: str, typed: str | None = None) -> tuple[int, list[str]]:
    said: list[str] = []
    console = Consola(said.append, lambda _: typed or "", lambda: typed is not None)
    return main(argv, lambda: base, console), said


@pytest.mark.parametrize(
    "argv",
    [
        ("conservar", "--desde", "2027-01-05T00:00:00"),  # without its zone
        ("declarar", "simulada-1", "p", "tasa", "ayer", "--motivo", "x"),
        ("abrir", "simulada-1", "--capital", "NaN"),
        ("abrir", "simulada-1", "--capital", "mil"),
        ("abrir", "simulada-1"),
        ("pausar", "simulada-1"),
        ("accion", "simulada-1", "vender"),
        ("evento", "simulada-1", "no-es-un-uuid", "--causa", "x"),
        (),
    ],
)
def test_what_is_not_an_order_never_reaches_the_base(argv: tuple[str, ...]) -> None:
    base = Base()
    with pytest.raises(SystemExit) as error:
        run(base, *argv, typed="simulada-1")
    assert error.value.code == 2, "OW4 | it is not said as what cannot be"
    assert base.told == [], f"OW4 | it reached the base: {base.told}"


@pytest.mark.parametrize("typed", ["", "simulada", "SIMULADA-1", "s"])
def test_without_the_name_nothing_is_taken_nor_sent(typed: str) -> None:
    base = Base({propietario.PARADA: [(True,)]})
    code, said = run(base, "pausar", "simulada-1", "--causa", "x", typed=typed)
    assert (code, said[-1]) == (1, "no se ha confirmado: no se ha pedido nada"), f"OW2 | {said}"
    sent = [sql for sql, _ in base.told if sql in (propietario.TOMAR, propietario.PARADA)]
    assert sent == [], f"OW2 | it sent {sent}"


def test_the_account_is_taken_before_what_it_asks_for() -> None:
    base = Base({propietario.PARADA: [(True,)], propietario.TOMAR: [(AT,)]})
    code, said = run(base, "pausar", "simulada-1", "--causa", "x", typed="simulada-1")
    assert (code, said[-1]) == (0, "hecho: ha cambiado"), f"OW3 | {said}"
    want = [(propietario.TOMAR, (7,)), (propietario.PARADA, (7, True, "x"))]
    assert base.told[-2:] == want, f"OW3 | it sent {base.told[-2:]}"


def test_a_record_of_another_version_does_not_hide_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The only tool of the owner says what it can, and that it does not know the rest."""

    def unread(_: Any) -> Any:
        return {}["daily_limit_until"]

    monkeypatch.setattr(Resumen, "estado", unread)
    monkeypatch.setattr(Resumen, "_paradas", unread)
    event = "0b0f0f0e-0000-4000-8000-000000000001"
    code, said = run(Base({propietario.FALLIDOS: [(event, "clave")]}), "estado", "simulada-1")
    assert code == 0, f"OW1 | {said}"
    assert "  estado: no se entiende lo que hay escrito: KeyError('daily_limit_until')" in said, (
        f"OW1 | {said}"
    )
    assert "  espera al propietario: 2" in said, f"OW1 | {said}"
    assert any(x.startswith("    no se sabe qué bloqueos hay") for x in said), f"OW1 | {said}"
    assert f"    evento fallido clave: evento simulada-1 {event} --causa …" in said, f"OW1 | {said}"


def test_the_blocks_of_an_account_that_nobody_evaluated(monkeypatch: pytest.MonkeyPatch) -> None:
    def nobody(_: Any) -> Any:
        raise NoDisponible("nadie ha evaluado la cuenta todavía")

    monkeypatch.setattr(Resumen, "_paradas", lambda _: {"pausa_propietario": "desde"})
    monkeypatch.setattr(Resumen, "_ultima", nobody)
    _, said = run(Base(), "estado")
    line = "    pausa_propietario: quitar-pausa simulada-1 --causa …"
    assert line in said, f"OW1 | {said}"


@pytest.mark.parametrize(
    ("state", "code", "last"),
    [
        (None, 3, "se ha cortado, y no se sabe si se hizo. Repite la orden con los mismos datos"),
        ("55P03", 2, "la base no lo admite: x"),
    ],
)
def test_a_lost_answer_is_not_a_refusal(state: str | None, code: int, last: str) -> None:
    class Falla(psycopg.OperationalError):
        sqlstate = state

    class Cae(Base):
        def execute(self, sql: str, args: Any = None) -> Base:
            if sql == propietario.PARADA:
                raise Falla("x")
            return super().execute(sql, args)

    got = run(Cae(), "pausar", "simulada-1", "--causa", "x", "--confirmo", "simulada-1")
    assert (got[0], got[1][-1]) == (code, last), f"OW5 | {got}"


def test_a_base_that_is_not_there_asked_for_nothing() -> None:
    def nowhere() -> Any:
        raise psycopg.OperationalError("connection refused")

    said: list[str] = []
    assert main(["estado"], nowhere, Consola(said.append)) == 2, "OW4 | it is not said"
    assert said == ["la base no responde, y no se ha pedido nada: connection refused"], (
        f"OW4 | {said}"
    )
