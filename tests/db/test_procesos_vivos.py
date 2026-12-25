"""The services as they run in the server: each one a process, with its role, over PostgreSQL (02
§7.7.11; F5-E6). The test is the recorder, with a batch each second, and the watchdog, with its
beats, but where ``svc-watchdog`` itself runs. They are killed, lose their connection and are
stopped.

The rules, as "PRn | what failed", are those of 02 §7.7.11."""

from __future__ import annotations

import copy
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.db.roles import DATABASE
from kbot.procesos.comun import Sesion, abrir
from kbot.strategies.rules import Signal
from kbot.strategies.trend import Trend
from kbot.strategies.version import risk_version_of
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_ciclo_db import Mesa, deep_book
from tests.db.test_intenciones_db import Connect
from tests.db.test_puente_db import Puente
from tests.db.test_resultados import call, check

pytestmark = pytest.mark.db

REPO = Path(__file__).resolve().parents[2]
SEC = timedelta(seconds=1)
HORA = timedelta(hours=1)
CARD = Trend()
SIN_COBERTURA = """
SELECT i.intent_id FROM trading.intents i
WHERE i.paper_account_id = %s AND i.kind = 'entrada' AND NOT EXISTS (
    SELECT 1 FROM market.feed_coverage c WHERE c.interest_id = i.interest_id
)
"""


class Grabador(threading.Thread):
    """The recorder and the watchdog, that go on whatever happens to the others."""

    def __init__(self, mesa: Mesa, conn: psycopg.Connection, vigia: Sesion) -> None:
        super().__init__(daemon=True)
        self.mesa, self.vigia = copy.copy(mesa), vigia
        self.mesa.conn = conn
        self.feed = copy.copy(mesa.feed)
        self.feed.conn = conn
        self.parado = threading.Event()
        self.callado = threading.Event()  # the watchdog says nothing
        self.precio = "100"
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            while not self.parado.wait(0.4):
                deep_book(self.feed, str(Decimal(self.precio) - Decimal("0.1")), self.precio)
                asked = self.mesa.conn.execute(SIN_COBERTURA, (self.mesa.paper,)).fetchall()
                if asked:
                    self.mesa.cover(*({"intent_id": i} for (i,) in asked))
                if not self.callado.is_set():
                    self.vigia.latir("sana")
        except BaseException as error:
            self.error = error


class Vivos:
    """The account, its configuration and the processes that a test starts."""

    def __init__(self, admin: psycopg.Connection, connect: Connect, root: Path, host: str) -> None:
        self.conn, self.connect, self.root, self.host = admin, connect, root, host
        with connect("kbot_risk") as service:
            self.mesa = Mesa(admin, service, root)
        self.mesa.ring = timedelta(minutes=1)
        commit = subprocess.check_output(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True
        ).strip()
        self.commit, self.version = commit, risk_version_of(REPO, f"{commit}+{CARD.params_hash()}")
        name = "vivos"
        self.mesa.propose(
            name, tau_exec_seconds=12, t_max_seconds={CARD.family: {self.version: 86_400}}
        )
        (conjunto,) = (root / name).glob("parametros_*.json")
        files = {
            "conjunto": conjunto,
            "aprobados": root / "aprobados.json",
            "registro": root / name / "registro.json",
            "captura": root / name / "captura",
        }
        said = json.loads((REPO / "config" / "procesos.json").read_text(encoding="utf-8"))
        said["riesgo"] = {k: str(v) for k, v in files.items()}
        self.config = root / "procesos.json"
        self.config.write_text(json.dumps(said), encoding="utf-8")
        self.registro = root / "watchdog"
        self.registro.mkdir()
        self.procesos: list[subprocess.Popen[bytes]] = []
        self.grabador: Grabador

    @property
    def paper(self) -> int:
        return self.mesa.paper

    def arranca(self, servicio: str) -> subprocess.Popen[bytes]:
        command = [sys.executable, "-m", "kbot.procesos", servicio, "--cuenta", str(self.paper),
                   "--repositorio", str(REPO), "--configuracion", str(self.config),
                   "--registro", str(self.registro)]  # fmt: skip
        with (self.root / f"{servicio}-{len(self.procesos)}.log").open("wb") as out:
            done = subprocess.Popen(
                command, stdout=out, stderr=out, env=self.entorno(servicio), cwd=self.root
            )
        self.procesos.append(done)
        return done

    def entorno(self, servicio: str) -> dict[str, str]:
        role = {"riesgo": "kbot_risk", "broker": "kbot_broker", "watchdog": "kbot_watchdog"}
        return os.environ | {
            "KBOT_PROCESO_DSN": f"host={self.host} dbname={DATABASE} user={role[servicio]}",
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONUNBUFFERED": "1",
        }

    def con_watchdog(self) -> None:
        """``svc-watchdog`` itself beats from now on, and not the test."""
        self.grabador.callado.set()
        self.grabador.vigia.conn.close()

    def verifica(self) -> tuple[int, str]:
        """What ``python -m kbot.watchdog verificar`` says of the register and the base."""
        done = subprocess.run(
            [sys.executable, "-m", "kbot.watchdog", "--registro", str(self.registro),
             "verificar", "--cuenta", str(self.paper)],
            env=self.entorno("watchdog"), capture_output=True, encoding="utf-8",
        )  # fmt: skip
        return done.returncode, done.stdout + done.stderr

    def dicho(self) -> str:
        """What the processes wrote, for a failure."""
        texts = [p.read_text(encoding="utf-8", errors="replace") for p in self.root.glob("*.log")]
        return "\n".join(text[-3000:] for text in texts)

    def espera(self, rule: str, what: str, found: Callable[[], Any], tope: float = 40.0) -> Any:
        limit = time.monotonic() + tope
        while time.monotonic() < limit:
            if value := found():
                return value
            time.sleep(0.1)
        raise AssertionError(f"{rule} | {what} in {tope} s\n{self.dicho()}")

    # what is seen in the base

    def sesion(self, servicio: str) -> tuple[str, int] | None:
        """The run and the backend of its last session."""
        row = self.conn.execute(
            "SELECT run_id, backend_pid FROM ops.sessions WHERE paper_account_id = %s"
            " AND service = %s ORDER BY started_at DESC LIMIT 1",
            (self.paper, servicio),
        ).fetchone()
        return None if row is None else (row[0], row[1])

    def latido(self, servicio: str, estado: str) -> bool:
        """Whether the last session of the service beats with that state."""
        row = self.conn.execute(
            "SELECT h.run_id, h.state FROM ops.heartbeats h"
            " WHERE h.paper_account_id = %s AND h.service = %s",
            (self.paper, servicio),
        ).fetchone()
        last = self.sesion(servicio)
        return row is not None and last is not None and row == (last[0], estado)

    def sana(self) -> bool:
        return self.latido("svc-risk", "sana") and self.latido("svc-broker", "completa")

    def senal(self, window: float = 5.0) -> dict[str, Any]:
        """An entry of a signal of the trend, as the bridge registers it."""
        known = Puente(self.conn, self.conn, cards=(CARD,), cuenta=self.paper)
        self.conn.execute(
            "INSERT INTO config.strategy_versions (family, params_hash, params, ficha,"
            " approved_on, approval) VALUES (%s, %s, '{}', '§12.3.4', '2026-12-24', 'prueba')"
            " ON CONFLICT DO NOTHING",
            (CARD.family, CARD.params_hash()),
        )
        closed = self.mesa.now().replace(microsecond=0, second=0, minute=0) - HORA
        opened, regime = closed - HORA, ((None, None), (None, None))
        found = Signal(CARD.family, "FUTURES", self.mesa.symbol, CARD.params.signal, opened, 1,
                       closed, opened, (("atr", 1.0),), *regime, ((opened, closed),))  # fmt: skip
        given = known.leida(found, CARD, self.mesa.now(), self.commit)
        version = replace(given.version, params_hash=CARD.params_hash(), riesgo=self.version)
        leida = known.escribe(replace(given, version=version))
        return self.mesa.signal(
            window=window, signal_id=leida.signal_id, strategy_version=self.version
        )

    def posicion(self, entry: dict[str, Any]) -> tuple[Any, ...] | None:
        """The state of the position of an entry, once its lot is settled."""
        row: tuple[Any, ...] | None = self.conn.execute(
            "SELECT r.position_id, c.outcome, c.consumed_at <= i.deadline, s.status, s.seq"
            " FROM trading.intents i JOIN trading.risk_reservations r USING (intent_id)"
            " JOIN trading.consumptions c USING (intent_id)"
            " JOIN trading.position_states s ON s.position_id = r.position_id"
            " WHERE i.intent_id = %s ORDER BY s.seq DESC LIMIT 1",
            (entry["intent_id"],),
        ).fetchone()
        return row


@pytest.fixture
def vivos(
    admin: psycopg.Connection, connect: Connect, tmp_path: Path, pghost: str
) -> Iterator[Vivos]:
    found = Vivos(admin, connect, tmp_path, pghost)
    with (
        connect("postgres") as conn,
        abrir(lambda: connect("kbot_watchdog"), found.paper) as vigia,
    ):
        found.grabador = recorder = Grabador(found.mesa, conn, vigia)
        recorder.start()
        try:
            yield found
        finally:
            for process in found.procesos:
                process.kill()
                process.wait()
            recorder.parado.set()
            recorder.join()
    check("PR1", recorder.error is None, f"the recorder of the test: {recorder.error!r}")


def test_an_entry_goes_through_both_processes(vivos: Vivos) -> None:
    """From its registration to its position, before its deadline, and with the account whole."""
    vivos.arranca("riesgo")
    vivos.arranca("broker")
    vivos.espera("PR2", "both are not healthy", vivos.sana)
    entry = vivos.senal()
    found = vivos.espera("PR10", "its lot is not settled", lambda: vivos.posicion(entry))
    check("PR10", found[1:4] == ("consumida", True, "abierta"), f"{found}")
    vivos.espera("PR4", "the account is half settled", lambda: not call(
        vivos.conn, "SELECT trading.is_half_settled(%s)", vivos.paper))  # fmt: skip
    vivos.espera("PR4", "they are not healthy after it", vivos.sana)


def test_after_a_death_another_one_goes_on(vivos: Vivos) -> None:
    """The start is proved again, and what was asked for meanwhile has its decision."""
    first, broker = vivos.arranca("riesgo"), vivos.arranca("broker")
    vivos.espera("PR2", "both are not healthy", vivos.sana)
    before = vivos.sesion("svc-risk"), vivos.sesion("svc-broker")
    first.kill()
    broker.kill()
    entry = vivos.senal(window=60)
    vivos.grabador.callado.set()  # the watchdog of before says nothing to the one of now
    vivos.arranca("riesgo")
    vivos.arranca("broker")
    vivos.espera("PR1", "svc-broker does not come back",
                 lambda: vivos.latido("svc-broker", "completa"))  # fmt: skip
    vivos.espera("PR1", "svc-risk has no other session",
                 lambda: vivos.sesion("svc-risk") != before[0])  # fmt: skip
    time.sleep(3)
    check("PR2", vivos.posicion(entry) is None, "an entry without a beat of the new session")
    vivos.grabador.callado.clear()
    found = vivos.espera("PR1", "its lot is not settled", lambda: vivos.posicion(entry))
    check("PR10", found[1:4] == ("consumida", True, "abierta"), f"{found}")
    vivos.espera("PR1", "they are not healthy after it", vivos.sana)
    check("PR1", vivos.sesion("svc-broker") != before[1], "the session of the dead one")


def test_one_copy_of_each_and_another_session_after_a_cut(vivos: Vivos) -> None:
    broker = vivos.arranca("broker")
    vivos.espera("PR1", "it does not beat", lambda: vivos.latido("svc-broker", "completa"))
    second = vivos.arranca("broker")
    check("PR1", second.wait(20) == 1, "a second copy goes on")
    check("PR1", "otra_copia" in vivos.dicho(), f"why it ended: {vivos.dicho()}")
    first = vivos.sesion("svc-broker")
    assert first is not None
    vivos.conn.execute("SELECT pg_terminate_backend(%s)", (first[1],))

    def another() -> bool:
        return vivos.sesion("svc-broker") != first and vivos.latido("svc-broker", "completa")

    vivos.espera("PR1", "it has no other session after the cut", another)
    check("PR1", broker.poll() is None, "it ended with its connection")


def test_a_process_that_hangs_with_the_account_lets_it_go(vivos: Vivos, connect: Connect) -> None:
    """§7.7.2: PostgreSQL ends its transaction, and the other one goes on."""
    vivos.arranca("broker")
    vivos.espera("PR1", "it does not beat", lambda: vivos.latido("svc-broker", "completa"))
    # the first beat of an account needs it, and the recorder of the test ends if it cannot
    vivos.espera("PR1", "the test does not beat", lambda: vivos.latido("svc-watchdog", "sana"))
    count = "SELECT count(*) FROM trading.stop_watermarks WHERE paper_account_id = %s"
    with connect("kbot_risk", autocommit=False) as hung:
        hung.execute("SELECT trading.lock_account(%s, 'riesgo')", (vivos.paper,))
        began, marks = time.monotonic(), call(vivos.conn, count, vivos.paper)
        vivos.espera("PR1", "the broker does not go on",
                     lambda: call(vivos.conn, count, vivos.paper) > marks + 1)  # fmt: skip
        lasted = time.monotonic() - began
        check("PR1", 15 < lasted < 35, f"it waited {lasted:.1f} s, and the limit is of 20 s")
        # a broken socket where the reason is not read, as in Windows
        with pytest.raises((psycopg.OperationalError, psycopg.errors.TransactionTimeout)):
            hung.execute("SELECT 1")


def test_a_loss_that_only_the_watchdog_was_there_to_see(vivos: Vivos) -> None:
    """With the three processes: ``svc-risk`` is dead when the stop of a life is crossed far below
    it. The watchdog raises the halt, dies too, and what it saw is in the state of the F4 before
    anything else (PR5 and PR6)."""
    vivos.con_watchdog()
    watchdog, risk = vivos.arranca("watchdog"), vivos.arranca("riesgo")
    vivos.arranca("broker")

    def beats() -> bool:
        return vivos.latido("svc-watchdog", "sana")

    vivos.espera("PR2", "they are not healthy", lambda: vivos.sana() and beats())
    entry = vivos.senal()
    vivos.espera("PR10", "its lot is not settled", lambda: vivos.posicion(entry))
    vivos.espera("PR4", "it is not evaluated with it", vivos.sana)
    risk.kill()
    vivos.grabador.precio = "60"

    def states() -> list[str]:
        return [state for (state,) in vivos.conn.execute(
            "SELECT s.state FROM ops.watchdog_action_states s JOIN ops.watchdog_actions a"
            " USING (action_id) WHERE a.paper_account_id = %s ORDER BY a.seq, s.step",
            (vivos.paper,)).fetchall()]  # fmt: skip

    vivos.espera("PR6", "there is no action", states, tope=70)
    check("PR5", states() == ["aplicada"], f"{states()}")
    check("PR5", vivos.mesa.halts() == ["watchdog"], f"{vivos.mesa.halts()}")
    watchdog.kill()
    watchdog.wait()
    vivos.arranca("riesgo")
    vivos.arranca("watchdog")
    vivos.espera("PR5", "it is not taken in", lambda: states()[:2] == ["aplicada", "integrada"],
                 tope=70)  # fmt: skip
    state = json.loads(vivos.mesa.stored()[5])
    check("PR6", state["daily_limit_until"] is not None, "the limit is not in the state")
    vivos.espera("PR11", "it does not beat again", beats)
    code, said = vivos.verifica()
    check("PR8", code == 0, f"the register: {said}")


@pytest.mark.skipif(sys.platform == "win32", reason="there is no SIGTERM")
def test_told_to_stop_it_ends_well(vivos: Vivos) -> None:
    vivos.con_watchdog()
    three = [vivos.arranca(name) for name in ("watchdog", "riesgo", "broker")]
    vivos.espera("PR1", "they are not healthy", vivos.sana)
    for process in three:
        process.send_signal(signal.SIGTERM)
    check("PR1", [p.wait(30) for p in three] == [0, 0, 0], vivos.dicho())
    check("PR11", vivos.verifica()[0] == 0, f"{vivos.verifica()}")


def test_without_its_configuration_it_does_not_start(vivos: Vivos) -> None:
    said = json.loads(vivos.config.read_text(encoding="utf-8"))
    del said["simulador"]["lambda_ms"]
    vivos.config.write_text(json.dumps(said), encoding="utf-8")
    check("PR2", vivos.arranca("broker").wait(20) == 2, "it starts without a latency")
    check("PR2", vivos.sesion("svc-broker") is None, "with a session")
