"""What the services have in common (02 §7.7.2): the sessions one after another, and what fails."""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from kbot.capa.cuenta import CuentaOcupada, SinAcuerdo
from kbot.procesos.comun import (
    LISTO,
    VIVO,
    Averias,
    ConexionPerdida,
    RelojReal,
    Systemd,
    mantener,
    nombre,
    todas,
)
from tests.unit.procesos.reloj import RelojFalso

LOST = psycopg.OperationalError("the connection is lost")
ENDED = (
    psycopg.errors.TransactionTimeout("terminating connection due to transaction timeout"),
    psycopg.errors.IdleInTransactionSessionTimeout("terminating connection due to idle"),
)


class Sesiones:
    """Each session: how long it lasts before it is lost, or an error as it begins."""

    def __init__(self, reloj: RelojFalso, *plan: Any) -> None:
        self.reloj, self.plan, self.inicios = reloj, list(plan), []

    @contextmanager
    def __call__(self) -> Iterator[Any]:
        self.inicios.append(round(self.reloj.t, 3))
        given = self.plan.pop(0) if self.plan else 1e9
        if isinstance(given, Exception):
            raise given
        yield type("Sesion", (), {"cuenta": 1, "run_id": "r", "dura": given})

    def servir(self, sesion: Any) -> None:
        self.reloj.t += min(sesion.dura, self.reloj.fin - self.reloj.t)
        if not self.reloj.parado():
            raise ConexionPerdida("lost")


def test_after_a_lost_session_another_one_each_time_later() -> None:
    reloj, said = RelojFalso(fin=1000.0), []
    many = Sesiones(reloj, 5.0, LOST, *ENDED, LOST, LOST, LOST, 61.0, 2.0)
    try:
        mantener(many, many.servir, reloj, said.append)
    except psycopg.Error as error:
        raise AssertionError(f"PR1 | the service ends with its session: {error}") from error
    waits = [6, 8, 12, 20, 36, 66, 96, 158, 162]  # 1, 2, 4, 8, 16, 30 and 30; and after 61 s, 1
    assert many.inicios == [0, *waits], f"PR1 | {many.inicios}"
    assert said == [VIVO] * 9, "PR1 | systemd would kill what only waits for the base"


def test_what_is_no_loss_of_the_session_ends_the_service() -> None:
    """Another copy that runs, or an error of the code: systemd starts it again, and tells it."""
    reloj = RelojFalso(fin=100.0)
    many = Sesiones(reloj, psycopg.errors.RaiseException("otra_copia: svc-risk"))
    with pytest.raises(psycopg.errors.RaiseException):
        mantener(many, many.servir, reloj, lambda _: None)


class Avisos:
    def __init__(self, reloj: RelojFalso) -> None:
        self.dichas: list[Any] = []
        self.falla: Exception | None = None
        self.perdida = False
        self.averias = Averias(reloj, self.alertar, lambda: self.perdida)

    def alertar(self, clave: str, dicho: dict[str, Any], par: Any) -> None:
        if self.falla is not None:
            raise self.falla
        self.dichas.append((clave, dicho, par))


def broken(error: Exception) -> Any:
    def work() -> None:
        raise error

    return work


def test_what_fails_is_told_once_and_tried_later() -> None:
    reloj = RelojFalso()
    a = Avisos(reloj)
    par = ("SPOT", "BTC-USDT")
    assert a.averias.intentar("vida:1", 60.0, broken(ValueError("at 12:30\nand more")), par) is None
    assert a.averias.espera("vida:1") and not a.averias.espera("vida:2"), "PR10 | its time"
    said = {"gravedad": "critica", "que": "vida:1", "error": "ValueError: at 12:30\nand more"}
    assert a.dichas == [("vida:1:ValueError: at #:#", said, par)], f"PR10 | {a.dichas}"
    reloj.t = 60.0
    assert not a.averias.espera("vida:1"), "PR10 | it does not try again"
    a.averias.intentar("vida:1", 60.0, broken(ValueError("at 12:31")))
    assert len(a.dichas) == 1, "PR10 | the same error, told twice"
    a.averias.intentar("vida:1", 60.0, broken(KeyError("x")))
    a.averias.intentar("vida:2", 60.0, broken(ValueError("at 12:31")))
    assert [d[0].split(":")[1] for d in a.dichas] == ["1", "1", "2"], "PR10 | another one"
    assert a.averias.intentar("vida:1", 60.0, lambda: 7) == 7, "PR10 | what it gives"
    assert not a.averias.espera("vida:1"), "PR10 | it went well, and it still waits"


@pytest.mark.parametrize("error", [CuentaOcupada("5 s"), SinAcuerdo("5 attempts")])
def test_an_account_that_is_taken_is_no_failure(error: Exception) -> None:
    a = Avisos(RelojFalso())
    assert a.averias.intentar("cuenta", 60.0, broken(error)) is None
    assert not a.dichas and not a.averias.espera("cuenta"), "PR10 | it is told, or it waits"


def ends(a: Avisos, work: Any) -> bool:
    """Whether what fails ends the session."""
    try:
        a.averias.intentar("x", 1.0, work)
    except ConexionPerdida:
        return True
    return False


def test_a_lost_connection_ends_the_session_whatever_it_was_doing() -> None:
    a = Avisos(RelojFalso())
    assert ends(a, broken(ConexionPerdida("lost"))), "PR1 | a session that is over goes on"
    a.perdida = True
    assert ends(a, broken(LOST)), "PR1 | it goes on without a connection"
    assert not a.dichas, "PR1 | told by a connection that is lost"

    # and if it is lost while it is told
    b = Avisos(RelojFalso())

    def lose() -> None:
        b.falla = LOST
        raise ValueError("x")

    b.averias.perdida = lambda: b.falla is not None and bool(b.dichas or b.averias.hasta)
    assert ends(b, lose), "PR1 | it goes on, with the connection lost as it told it"


def test_an_alert_that_cannot_be_written_is_written_later() -> None:
    a = Avisos(RelojFalso())
    a.falla = ValueError("no")
    assert a.averias.intentar("x", 1.0, broken(KeyError("k"))) is None
    a.falla = None
    a.averias.intentar("x", 1.0, broken(KeyError("k")))
    assert len(a.dichas) == 1, "PR10 | lost"


def test_each_one_is_done_after_one_that_fails() -> None:
    done = []

    def work(n: int) -> None:
        done.append(n)
        if n in (2, 3):
            raise ValueError(str(n))

    with pytest.raises(ValueError, match="2"):
        todas([1, 2, 3, 4], work)
    assert done == [1, 2, 3, 4], "PR10 | one that fails stops the others"


def test_the_name_of_an_error_is_the_same_with_other_numbers() -> None:
    assert (
        nombre(ValueError("at 1.5\nmore")) == nombre(ValueError("at 12.75")) == "ValueError: at #.#"
    )
    assert nombre(ValueError()) == "ValueError: " and len(nombre(ValueError("x" * 999))) == 200


@pytest.mark.skipif(os.name == "nt", reason="there is no socket of systemd")
def test_systemd_hears_that_it_is_alive_once_in_a_while(tmp_path: Any) -> None:
    where = str(tmp_path / "notify")
    reloj = RelojFalso()
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as end:
        end.bind(where)
        end.settimeout(5)
        tell = Systemd(reloj, where)
        for t, text in ((0.0, VIVO), (1.0, VIVO), (1.0, LISTO), (5.0, VIVO), (6.0, VIVO)):
            reloj.t = t
            tell(text)
        end.setblocking(False)
        heard = []
        while True:
            try:
                heard.append(end.recv(100).decode())
            except BlockingIOError:
                break
    assert heard == [VIVO, LISTO, VIVO], f"PR10 | {heard}"


def test_without_systemd_nothing_is_said_and_the_real_clock_stops_at_once() -> None:
    Systemd(RelojFalso(), None)(LISTO)
    reloj = RelojReal()
    before = reloj.tic()
    reloj.parada.set()
    reloj.dormir(30.0)
    assert reloj.parado() and reloj.tic() - before < 5, "PR10 | it does not stop"
    assert abs((reloj.ahora() - datetime.now(UTC)).total_seconds()) < 5
