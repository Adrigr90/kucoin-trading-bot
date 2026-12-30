"""The turns of an account, given again one by one (02 §7.8.6, «Se repite la historia»), in the
PostgreSQL 18 of the CI.

**The case** is ``Historia`` (``mundo.py``): the four programs over a base with a simulated clock,
with every class of turn.

Rules, as "RPn | what failed":
  RP1 each turn of the history, given again from the rows of before, writes the same rows;
  RP2 what a turn wrote cannot be another thing: one row changed, less or more is seen;
  RP3 at the end no row is left unexplained, and the base keeps all of its keys;
  RP4 the history goes through every class of turn, and through what two in a row may be: one that
      did not would prove nothing;
  RP5 an evaluation without its photo is told apart, and what can be said of it is checked.
  RP6 a workshop is of one disposable base, and it is known before anything of it changes.
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from kbot.capa.parametros import propuesta
from kbot.procesos.configuracion import Configuracion, leer
from tests.db import mundo
from tests.db.mundo import Historia
from tests.db.simulada import REPO, base
from tests.db.test_resultados import check
from tools.reproduccion.reloj import RelojError
from tools.reproduccion.transiciones import (
    MEDIDAS,
    Captura,
    NoReconocida,
    Resultado,
    Tabla,
    Taller,
    Turno,
)

pytestmark = pytest.mark.db

# Each class of turn, with how many there are at least: those of the case of ``Historia``.
CLASES = {
    "apertura": 1, "pausa": 3, "accion": 1, "renuncia": 1, "declaracion": 1, "resolucion": 1,
    "arranque": 3, "sesion": 3, "puente": 10, "evaluacion": 10, "decision": 10, "consumo": 10,
    "paso": 500, "supervision": 500, "caducidad": 1, "suelta": 1, "actuacion": 1, "integracion": 1,
}  # fmt: skip
# What must be in the history between its turns, for the repetition to be proved with it.
PASO = "SELECT * FROM market.feed_turns WHERE kind = 'paso'"
SIN_CARGAR = f"""
    SELECT count(*) > 0 FROM trading.bridge_evaluations e
    JOIN trading.signals s ON e.body::jsonb -> 'sin_cargar' ? s.signal_id::text
    JOIN trading.bridge_signal_states b USING (signal_id)
    WHERE s.code_commit {{}} '{mundo.OTRO_COMMIT}'"""
VISTOS = {
    "a step without work enough, given again with the same batch": f"""
        SELECT count(*) > 0 FROM (
            SELECT FROM ({PASO}) p WHERE exhausted GROUP BY reservation_id, batch_id
            HAVING count(*) > 1) x""",
    "a batch that was left without work, and done later": f"""
        SELECT count(*) > 0 FROM ({PASO}) a JOIN ({PASO}) b USING (reservation_id)
        WHERE a.exhausted AND NOT b.exhausted AND b.turn > a.turn""",
    "consumptions of two sessions of svc-broker": """
        SELECT count(DISTINCT s.run_id) > 1 FROM trading.consumptions c
        JOIN LATERAL (SELECT run_id FROM ops.sessions
            WHERE service = 'svc-broker' AND turn < c.turn ORDER BY turn DESC LIMIT 1) s ON true""",
    "a signal without its candles, that a later evaluation read": SIN_CARGAR.format("<>"),
    "one of a version that svc-risk did not know, and then did": SIN_CARGAR.format("="),
    "a turn of svc-risk between two steps of a life": f"""
        SELECT count(*) > 0 FROM (
            SELECT turn, lead(turn) OVER (PARTITION BY reservation_id ORDER BY turn) AS later
            FROM ({PASO}) p) a
        JOIN trading.risk_evaluations e ON e.turn > a.turn AND e.turn < a.later""",
}
SEMILLA = 9
ALTERADOS = 3  # of each class, how many are given again with something else in their rows


@dataclass
class Repetida:
    """What came out of the whole repetition."""

    como: dict[str, Counter[str]]
    malas: list[Resultado]
    alteradas: list[tuple[int, str, str]]  # turn, class and what was changed: not seen
    probadas: Counter[str]
    final: list[str]


def otra(value: Any) -> Any:
    """Another value of the same type; None if it has none, or if it is of chance."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int | Decimal):
        return value + 1
    if isinstance(value, datetime):
        return value + timedelta(microseconds=1)
    if isinstance(value, str):
        return f"{value} "
    if isinstance(value, dict):
        return {**value, "otra": 1}
    if isinstance(value, list):
        return [*value, 1]
    if isinstance(value, UUID) and value.version not in (4, 7):
        return UUID(int=value.int ^ 1)
    return None


def alterados(
    turno: Turno, tablas: Mapping[str, Tabla], rng: random.Random
) -> Iterator[tuple[str, Turno]]:
    """The turn with one of its rows changed, without one, with one more, and with one recorded
    a day before. What the repetition is given (its number, those of an identity, that of a
    session and the beat that it found) is not changed: the next turns, which rest on it, would
    say it."""
    tables = [t for t, rows in turno.filas.items() if rows]
    for how in ("otra", "menos", "más", "ayer"):
        name = rng.choice(tables)
        rows = [dict(row) for row in turno.filas[name]]
        at = rng.randrange(len(rows))
        said = f"{how} en {name}"
        if how == "menos":
            del rows[at]
        elif how == "más":
            rows.append(dict(rows[at]))
        elif how == "ayer":
            if "recorded_at" not in rows[at]:
                continue
            rows[at]["recorded_at"] -= timedelta(days=1)
        else:
            out = MEDIDAS["*"] | MEDIDAS.get(name, frozenset())
            out |= {"turn", "connection", *tablas[name].generadas}
            if name == "ops.sessions":
                out |= {"after_beat"}  # the base keeps only the last beat: nothing else says it
            column = rng.choice([c for c, v in rows[at].items() if c not in out and otra(v)])
            rows[at][column] = otra(rows[at][column])
            said += f".{column}"
        yield said, replace(turno, filas={**turno.filas, name: rows})


def configuracion(root: Path) -> Configuracion:
    """That of the history: its set of parameters and its strategy."""
    (written,) = root.glob("parametros_*.json")
    approved = root / "aprobados.json"
    card = Historia.ficha()
    return replace(
        leer(REPO / "config" / "procesos.json", REPO),
        aprobados=approved,
        propuesta=propuesta(written, approved, root / "registro.json", root / "captura"),
        propuesta_invalida=None,
        fichas={(card.family, card.params_hash()): card},
        version_riesgo=lambda *_: mundo.VERSION,
    )


def repite(taller: Taller, seed: int) -> Repetida:
    with Historia.sin_trabajo():
        return _repite(taller, random.Random(seed))


def _repite(taller: Taller, rng: random.Random) -> Repetida:
    done = Repetida({}, [], [], Counter(), [])
    taller.cargar()
    for n in range(1, taller.captura.ultimo + 1):
        turno = taller.captura.turno(n)
        name, _ = taller.transicion(turno)
        if done.probadas[name] < ALTERADOS:
            done.probadas[name] += 1
            for what, altered in alterados(turno, taller.tablas, rng):
                if taller.comprobar(altered)[0].como in ("igual", "sin_foto"):
                    done.alteradas.append((n, name, what))
        found = taller.repetir(n)
        done.como.setdefault(found.transicion, Counter())[found.como] += 1
        if found.como not in ("igual", "sin_foto"):
            done.malas.append(found)
    done.final = list(taller.acaba())
    return done


# the history, and its repetition ----------------------------------------------------------------


@dataclass
class Grabada:
    captura: Captura
    configuracion: Configuracion


Connect = Callable[..., psycopg.Connection]


@pytest.fixture(scope="module")
def grabada(
    connect: Connect, pghost: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Grabada]:
    root = tmp_path_factory.mktemp("historia")
    with base(connect, pghost, "historia", Historia.INICIO, deriva=True) as clock:
        name = clock.conn.info.dbname

        with ExitStack() as opened:

            def abre(role: str, cursor: type[psycopg.Cursor[Any]]) -> psycopg.Connection:
                conn = opened.enter_context(connect(role, dbname=name))
                conn.cursor_factory = cursor
                return conn

            history = Historia(clock, abre, root)
            try:
                history.corre()
                history.un_dia_despues()
            finally:
                history.mundo.acaba()
        with connect("postgres", dbname=name) as conn:
            conn.execute("SET default_transaction_read_only = on")
            conn.execute("SET TimeZone TO 'Etc/UTC'")  # as in the server and in the CI
            yield Grabada(Captura(conn), configuracion(root / "conjunto"))


@pytest.fixture(scope="module")
def repetida(connect: Connect, pghost: str, grabada: Grabada) -> Iterator[Repetida]:
    given = grabada.captura, grabada.configuracion
    with (
        base(connect, pghost, "trabajo", Historia.INICIO) as clock,
        connect("postgres", dbname=clock.conn.info.dbname) as mano,
    ):
        yield repite(Taller(clock.conn, mano, clock, *given), SEMILLA)


def _huella(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    """What a workshop changes first of a base: its schemas, its functions and its rows."""
    return conn.execute(
        "SELECT (SELECT array_agg(nspname::text ORDER BY nspname) FROM pg_namespace"
        "  WHERE nspname !~ '^pg_'),"
        " (SELECT md5(string_agg(oid::regprocedure || coalesce(proconfig::text, ''), '|'"
        "  ORDER BY oid)) FROM pg_proc),"
        " (SELECT array_agg(v::text) FROM config.strategy_versions v),"
        " (SELECT count(*) FROM pg_class)"
    ).fetchall()


def test_a_workshop_is_of_one_disposable_base(
    connect: Connect, pghost: str, grabada: Grabada
) -> None:
    """F5K2-12: the connection that is not of the base of the others is refused before anything is
    written, also when its base has the same schema, and is a disposable one too."""
    with (
        base(connect, pghost, "taller", Historia.INICIO) as clock,
        base(connect, pghost, "ajena", Historia.INICIO) as other,
        connect("postgres", dbname=clock.conn.info.dbname) as mano,
    ):
        other.conn.execute(
            "INSERT INTO config.strategy_versions (family, params_hash, params, ficha,"
            " approved_on, approval) VALUES (%s, %s, '{}', '§12.3.4', '2025-01-01', 'x')",
            (Historia.ficha().family, "0" * 64),
        )
        captured = grabada.captura, grabada.configuracion
        right: dict[str, Any] = {"conn": clock.conn, "mano": mano, "reloj": clock}
        wrong: dict[str, Any] = {"conn": other.conn, "mano": other.conn, "reloj": other}
        before = _huella(clock.conn), _huella(other.conn)
        for marked, error in ((True, NoReconocida), (False, RelojError)):
            if not marked:
                name = sql.Identifier(other.conn.info.dbname)
                other.conn.execute(sql.SQL("COMMENT ON DATABASE {} IS NULL").format(name))
            for which in right:
                given = right | {which: wrong[which]}
                with pytest.raises(error):
                    Taller(given["conn"], given["mano"], given["reloj"], *captured)
                now = _huella(clock.conn), _huella(other.conn)
                check("RP6", now == before, f"something changed with another {which}")
        Taller(clock.conn, mano, clock, *captured)


def test_the_history_goes_through_everything(grabada: Grabada, repetida: Repetida) -> None:
    said = {name: sum(found.values()) for name, found in repetida.como.items()}
    few = {name: said.get(name, 0) for name, n in CLASES.items() if said.get(name, 0) < n}
    check("RP4", not few, f"classes with too few turns: {few}")
    check("RP4", not said.keys() - CLASES.keys(), f"classes that nobody expected: {said}")
    for what, query in VISTOS.items():
        [(seen,)] = grabada.captura.conn.execute(query).fetchall()
        check("RP4", seen, f"it has not happened: {what}")


def test_each_turn_writes_the_same_again(repetida: Repetida) -> None:
    bad = [(r.turno, r.transicion, r.como, r.motivo, r.diferencias[:3]) for r in repetida.malas]
    check("RP1", not bad, f"{len(bad)} turns, the first ones {bad[:3]}")


def test_what_was_changed_is_seen(repetida: Repetida) -> None:
    check("RP2", not repetida.alteradas, f"nobody saw {repetida.alteradas[:5]}")
    check("RP2", repetida.probadas.keys() == CLASES.keys(), f"only tried {repetida.probadas}")


def test_nothing_is_left_unexplained(repetida: Repetida) -> None:
    check("RP3", not repetida.final, f"{repetida.final[:5]}")


def test_an_evaluation_without_its_photo_is_told_apart(repetida: Repetida) -> None:
    told = {name for name, found in repetida.como.items() if found["sin_foto"]}
    check("RP5", told == {"evaluacion"}, f"without a photo: {told}")
    check("RP5", repetida.como["evaluacion"]["igual"] > 0, "none has its photo")
