"""The tool of the owner (02 §7.8.2; F5-E7a), against the functions of PostgreSQL and with their
role.

Rules, as "OW n | what failed":
  OW1 ``estado`` only reads, and each thing that waits for the owner comes with the order that
      answers it, which is accepted as it is written;
  OW2 nothing is asked for without the name typed, and before it the account and what is going to
      be asked for are shown;
  OW3 each order is one call to its function, with what was shown; repeated with its identity it is
      the same petition;
  OW4 what the base refuses, or what cannot even be sent, is said and leaves nothing;
  OW5 an answer that is lost is not a refusal: it is said how to repeat it.
"""

from __future__ import annotations

import json
import re
import shlex
import uuid
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from itertools import takewhile
from typing import Any

import psycopg
import pytest

from kbot.ledger.accounts import MONEDA
from kbot.propietario import Consola, main
from tests.db import test_riesgo_db as riesgo
from tests.db.test_actuaciones_db import Guardia
from tests.db.test_actuaciones_db import guardia as guardia
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import moment
from tests.db.test_broker_db import Mesa
from tests.db.test_declaraciones_db import MIN, Vieja, whole
from tests.db.test_declaraciones_db import vieja as vieja
from tests.db.test_resolucion_db import desk as desk
from tests.db.test_resolucion_db import unbounded
from tests.db.test_resultados import call, check
from tests.db.test_simulado_db import held, midnight, name, paused

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
HORA = timedelta(hours=1)
ACTIONS = "SELECT audit_id, kind, restored FROM trading.owner_actions WHERE paper_account_id = %s"


class Herramienta:
    """The tool, with a console that keeps what it says and types what it is given."""

    def __init__(self, connect: Connect) -> None:
        self.connect = connect
        self.said: list[str] = []

    def conecta(self) -> psycopg.Connection:
        conn = self.connect("postgres")
        conn.execute("SET ROLE kbot_owner")
        return conn

    def corre(self, *argv: Any, typed: str | None = None) -> int:
        """What it gives back; ``typed`` is what is typed, and without it there is no terminal."""
        self.said = []
        console = Consola(self.said.append, lambda _: typed or "", lambda: typed is not None)
        return main([str(x) for x in argv], self.conecta, console)

    def hace(self, account: str, *argv: Any) -> str:
        """An order that is confirmed and done: what it answers."""
        code = self.corre(*argv, "--confirmo", account)
        check("OW3", code == 0, f"{argv}: {code}, {self.said}")
        return self.said[-1].removeprefix("hecho: ")

    def niega(self, account: str, why: str, *argv: Any) -> None:
        code = self.corre(*argv, "--confirmo", account)
        check("OW4", code == 2, f"{argv}: {code}, {self.said}")
        check("OW4", why in " ".join(self.said[-2:]), f"{argv}, refused otherwise: {self.said}")

    def espera(self, account: str) -> list[list[str]]:
        """The orders that ``estado`` says that answer what waits for the owner."""
        check("OW1", self.corre("estado", account) == 0, f"{self.said}")
        where = next(i for i, x in enumerate(self.said) if x.startswith("  espera al propietario"))
        lines = list(takewhile(lambda x: x.startswith("    "), self.said[where + 1 :]))
        many = self.said[where].rpartition(": ")[2]
        check("OW1", many == str(len(lines) or "nada"), f"it says {many}: {lines}")
        known = [x for x in lines if not x.startswith("    no se sabe")]
        return [shlex.split(x.rpartition(": ")[2]) for x in known]

    def audit(self) -> str:
        """The identity that it shows before it asks."""
        found = [x for line in self.said for x in re.findall(r"--audit (\S+)$", line)]
        check("OW3", len(found) == 1, f"its identity is not shown: {self.said}")
        return str(found[0])


@pytest.fixture
def tool(connect: Connect) -> Herramienta:
    return Herramienta(connect)


def named(conn: psycopg.Connection, paper: int) -> str:
    """The account, with a name that the tool would open."""
    given = name()
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(
            "UPDATE trading.paper_accounts SET name = %s WHERE paper_account_id = %s",
            (given, paper),
        )
    return given


def test_an_account_from_its_opening_to_its_first_entries(
    tool: Herramienta, admin: psycopg.Connection
) -> None:
    new = name()
    check("OW4", tool.corre("estado", new) == 2, f"the state of nobody: {tool.said}")
    given = ("abrir", new, "--capital", "10000")
    check("OW2", tool.corre(*given) == 2, f"without a terminal: {tool.said}")
    check("OW2", f"--confirmo {new}" in tool.said[-1], f"what is lacking: {tool.said}")
    check("OW2", tool.corre(*given, typed="otra") == 1, f"with another name: {tool.said}")
    check("OW2", tool.corre(*given, "--confirmo", "otra", typed=new) == 1, "another --confirmo")
    count = "SELECT count(*) FROM trading.paper_accounts WHERE name = %s"
    check("OW2", call(admin, count, new) == 0, "opened without its confirmation")
    check("OW2", tool.corre(*given, typed=f" {new} ") == 0, f"with its name: {tool.said}")
    shown = any(f"10000 {MONEDA} " in f"{x} " for x in tool.said[:-1])
    check("OW2", shown, f"not shown: {tool.said}")
    paper = int(tool.said[-1].removeprefix("hecho: "))
    row = admin.execute(
        "SELECT name, capital FROM trading.paper_accounts WHERE paper_account_id = %s", (paper,)
    ).fetchone()
    check("OW3", row == (new, Decimal(10000)), f"it opened {row}")
    check("OW3", tool.hace(new, *given) == str(paper), "opened twice")
    for other in ("10001", "9999.99", "1000"):
        tool.niega(new, f"cuentan desde 10000 {MONEDA}", "abrir", new, "--capital", other)
        fresh = name()
        tool.niega(fresh, f"cuentan desde 10000 {MONEDA}", "abrir", fresh, "--capital", other)
        check("OW2", call(admin, count, fresh) == 0, f"it was opened with {other}")

    check("OW1", tool.espera(new) == [["quitar-pausa", new, "--causa", "…"]], f"{tool.said}")
    moved = "ya estaba así, no ha cambiado nada"
    for order, raised, answer in (
        ("pausar", True, moved), ("quitar-pausa", False, "ha cambiado"),
        ("quitar-pausa", False, moved), ("pausar", True, "ha cambiado"),
    ):  # fmt: skip
        got = tool.hace(new, order, new, "--causa", "prueba")
        check("OW3", got == answer, f"{order}: {got}")
        check("OW2", any(f"cuenta {new} " in x for x in tool.said), f"not shown: {tool.said}")
        check("OW3", paused(admin, paper)[-1] is raised, f"{order}: {paused(admin, paper)}")
    check("OW3", paused(admin, paper) == [True, False, True], "it wrote what changes nothing")


@pytest.mark.parametrize("bad", ["Simulada", "simulada_1", "-a", "a b", "a" * 42, ""])
def test_a_name_that_is_not_one(tool: Herramienta, bad: str) -> None:
    code = tool.corre("abrir", "--capital", "1", f"--confirmo={bad}", "--", bad)
    check("OW4", code == 2 and "el nombre" in tool.said[-1], f"{code}, {tool.said}")


def test_the_state_only_reads(tool: Herramienta, admin: psycopg.Connection) -> None:
    new = name()
    tool.hace(new, "abrir", new, "--capital", "10000")
    before = call(admin, "SELECT pg_current_xact_id()::text::bigint")
    check("OW1", tool.corre("estado") == 0, f"{tool.said}")
    check("OW1", any(f"cuenta {new} " in x for x in tool.said), "an account is not said")
    check("OW1", "nadie ha evaluado la cuenta todavía" in " ".join(tool.said), f"{tool.said}")
    after = call(admin, "SELECT pg_current_xact_id()::text::bigint")
    check("OW1", after == before + 1, f"it wrote: {after - before} transactions")


def test_what_waits_for_the_owner_is_answered_as_it_is_said(
    guardia: Guardia, tool: Herramienta
) -> None:
    """An action of the watchdog in conflict, a failed event and the general stop."""
    conn, paper = guardia.mesa.conn, guardia.paper
    account = named(conn, paper)
    check("OW1", tool.espera(account) == [], f"a quiet account: {tool.said}")
    action = guardia.pierde()
    to = riesgo.consumer()
    failed = riesgo.emit(conn, to, f"prueba:{to}:mal", paper=paper, risk=True)
    riesgo.claim(conn, to)
    riesgo.ended(conn, failed, 1, "fallido", "x")
    other = riesgo.emit(conn, to, f"prueba:{to}:de otra", paper=riesgo.opened(conn), risk=True)
    riesgo.claim(conn, to)
    riesgo.ended(conn, other, 1, "fallido", "x")
    with guardia.rota():
        guardia.evalua()
    found = tool.espera(account)
    want = [
        ["accion", account, "reanudar_parada"],
        ["evento", account, str(failed), "--causa", "…"],
        ["actuacion", account, action, "--causa", "…"],
    ]
    check("OW1", found == want, f"what waits is {found}")
    tool.niega(account, "ningún evento", "evento", account, other, "--causa", "visto")
    gone = [tool.hace(account, *(x if x != "…" else "visto" for x in order)) for order in found]
    check("OW3", gone[1:] == ["ha cambiado"] * 2, f"their answers: {gone}")
    check("OW3", tool.espera(account) == want[:1], f"what still waits: {tool.said}")
    said = [x for x in tool.said if x.startswith("    acción reanudar_parada, --audit ")]
    check("OW1", len(said) == 1 and gone[0] in said[0], f"what was asked for: {tool.said}")
    guardia.evalua()
    check("OW3", tool.espera(account) == [], f"svc-risk applied it, and it waits: {tool.said}")
    check("OW1", not any("sin respuesta" in x for x in tool.said), f"{tool.said}")


def test_an_action_is_asked_for_once(guardia: Guardia, tool: Herramienta) -> None:
    conn, paper = guardia.mesa.conn, guardia.paper
    account = named(conn, paper)
    order = ("accion", account, "reiniciar_pico")
    audit = tool.hace(account, *order)
    check("OW3", tool.audit() == audit, f"another identity: {tool.said}")
    check("OW3", tool.hace(account, *order, "--audit", audit) == audit, "repeated")
    tool.niega(account, "conflicto_idempotencia", "accion", account, "reanudar_parada",
               "--audit", audit)  # fmt: skip
    rows = conn.execute(ACTIONS, (paper,)).fetchall()
    check("OW3", rows == [(audit, "reiniciar_pico", None)], f"it asked for {rows}")

    seq, text = conn.execute(
        "SELECT seq, state FROM trading.risk_states WHERE paper_account_id = %s ORDER BY seq",
        (paper,),
    ).fetchall()[0]
    order = ("accion", account, "restablecer_estado")
    tool.niega(account, "--fila", *order)
    tool.niega(account, "--fila", "accion", account, "reiniciar_pico", "--fila", seq)
    tool.niega(account, "ningún estado", *order, "--fila", 10**6)
    audit = tool.hace(account, *order, "--fila", seq)
    check("OW2", any(text in line for line in tool.said), "the state is not shown")
    rows = conn.execute(ACTIONS + " AND audit_id = %s", (paper, audit)).fetchall()
    check("OW3", rows == [(audit, "restablecer_estado", text)], f"it asked for {rows}")


def test_the_bound_that_is_given_up_is_the_one_shown(
    desk: Mesa, feed_partitions: None, tool: Herramienta
) -> None:
    life = unbounded(desk)
    account = named(desk.conn, desk.paper)
    [order] = tool.espera(account)
    check("OW1", order == ["renunciar", account, life.result, "--motivo", "…"], f"{order}")
    tool.niega(account, "ningún resultado", "renunciar", account, uuid.uuid4(), "--motivo", "x")
    worst, ends = life.ends()
    revision = life.petition()["revision"]
    view = json.loads(tool.hace(account, *order))
    shown = "\n".join(tool.said)
    for what in (f"revisión {revision}", f"conocido: {worst}", f"sin final: {ends}"):
        check("OW2", what in shown, f"it does not show «{what}»: {shown}")
    audit = tool.audit()
    row = desk.conn.execute(
        "SELECT result_id::text, revision, reason, worst_known::text, open_ends"
        " FROM trading.result_resolutions WHERE audit_id = %s",
        (audit,),
    ).fetchone()
    check("OW3", row == (life.result, revision, "…", worst, ends), f"it asked for {row}")
    check("OW3", view["audit_id"] == audit, f"its answer: {view}")
    life.after_a_batch(price="111", mark="110", book=("109.9", "110"))  # what is known may move
    again = json.loads(tool.hace(account, *order, "--audit", audit))
    check("OW3", again["audit_id"] == audit, f"repeated, it is {again}")
    tool.niega(account, "conflicto_idempotencia", *order[:-1], "otro", "--audit", audit)


def test_what_never_came_is_declared(vieja: Vieja, tool: Herramienta) -> None:
    conn = vieja.desk.conn
    account = named(conn, vieja.desk.paper)
    minute = whole(vieja.since) + MIN
    order = ("declarar", account, vieja.position, "minuto_vacio", moment(minute), "--motivo", "no")
    view = json.loads(tool.hace(account, *order))
    audit = tool.audit()
    check("OW3", view["audit_id"] == audit, f"its answer: {view}")
    kept = [row[:4] for row in vieja.kept()]
    check("OW3", kept == [("minuto_vacio", minute, None, "no")], f"it declared {kept}")
    again = json.loads(tool.hace(account, *order, "--audit", audit))
    check("OW3", again == view and len(vieja.kept()) == 1, f"repeated, it is {again}")
    tool.niega(account, "ya_declarado", *order)
    tool.niega(account, "--valor", *order, "--valor", "0.0001")
    tool.niega(account, "--valor", *order[:3], "tasa", *order[4:])
    recent = moment(whole(vieja.desk.now()) - MIN)
    tool.niega(account, "en_plazo", *order[:4], recent, *order[5:])
    settled = whole(vieja.since).replace(minute=0) + 8 * HORA
    vieja.desk.announce(vieja.symbol, settled, vieja.since - MIN)
    rate = (*order[:3], "tasa", moment(settled), "--valor", "0.00012", *order[5:])
    view = json.loads(tool.hace(account, *rate))
    check("OW3", Decimal(view["value"]) == Decimal("0.00012"), f"its answer: {view}")
    kept = [row[:3] for row in vieja.kept() if row[0] == "tasa"]
    check("OW3", kept == [("tasa", settled, "0.00012")], f"it declared {kept}")


def test_the_feed_is_kept_and_let_go(tool: Herramienta, admin: psycopg.Connection) -> None:
    since = midnight(2)
    given = ("conservar", "--desde", since.isoformat())
    check("OW2", tool.corre(*given) == 2, "without a terminal")
    hold = tool.said[-1].rpartition(" ")[2]
    check("OW2", len(hold) == 8, f"what has to be typed: {tool.said}")
    full = uuid.uuid4()
    short, given = str(full)[:8], (*given, "--retencion", full)
    check("OW3", tool.hace(short, *given) == "ha cambiado", f"{tool.said}")
    check("OW3", [row[1] for row in held(admin, full)][:1] == [since], f"{held(admin, full)}")
    check("OW3", tool.hace(short, *given).startswith("ya estaba"), "kept twice")
    tool.corre("estado")
    check("OW1", any(str(full) in x for x in tool.said), f"it is not said: {tool.said}")
    check("OW3", tool.hace(short, "dejar-de-conservar", full) == "ha cambiado", "let go")
    tool.corre("estado")
    check("OW1", not any(str(full) in x for x in tool.said), "one let go is still said")


class Cortada:
    """The connection that is lost once the petition has been sent."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> Cortada:
        return self

    def __exit__(self, *_: object) -> None:
        self.conn.close()

    def __getattr__(self, what: str) -> Any:
        return getattr(self.conn, what)

    def execute(self, sql: Any, args: Any = None) -> Any:
        found = self.conn.execute(sql, args)
        if "record_owner_action" in str(sql):
            self.conn.execute("COMMIT")
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return found


def test_an_answer_that_is_lost(guardia: Guardia, tool: Herramienta) -> None:
    conn, paper = guardia.mesa.conn, guardia.paper
    account = named(conn, paper)
    order = ["accion", account, "reiniciar_pico", "--confirmo", account]
    said: list[str] = []
    console = Consola(said.append, lambda _: "", lambda: False)
    code = main(order, lambda: Cortada(tool.conecta()), console)  # type: ignore[arg-type,return-value]
    check("OW5", code == 3, f"{code}: {said}")
    again = shlex.split(said[-1].partition("con ")[2])
    check("OW5", again[:1] == ["--audit"], f"how to repeat it: {said}")
    check("OW5", tool.corre(*order, *again) == 0, f"{tool.said}")
    rows = conn.execute(ACTIONS, (paper,)).fetchall()
    check("OW5", rows == [(again[1], "reiniciar_pico", None)], f"it was asked for {rows}")
