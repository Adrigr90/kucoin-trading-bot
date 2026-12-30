"""The transitions of an account, given again one by one and in their order (``02`` §7.8.6, F5E7-02
and F5E7-05).

The work base (``taller``) has a simulated clock, the market, the configuration and the parameters
of the captured one, and the account without its history. For each turn, in its order:

1. what it wrote says which function of the product gave it, and with what. The clock is put at the
   hour in which it took the account, and that function is called again, inside a transaction;
2. what it writes is compared with the rows of that turn: the same ones, with all their columns but
   those of a closed list (``MEDIDAS``), which are hours of measuring;
3. it is undone, and the rows of the capture are put in its place. They are where the next one
   starts from: nothing is taken for granted before it has been decided again.

**No rule is written here:** everything is decided by the product. What a process brought is taken
from what the turn recorded, and nothing from its memory. A random identifier is given again by a
function, or a module, of the same name, which gives those of the turn in their order."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import pairwise
from types import SimpleNamespace
from typing import Any, Final
from unittest import mock

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from kbot.capa import actuaciones, broker, riesgo
from kbot.capa import puente as puentes
from kbot.capa.alimento import Corte
from kbot.capa.cuenta import en_cuenta
from kbot.db.roles import OWNER
from kbot.procesos.broker import Agotada
from kbot.procesos.comun import CADUCAR, SESION, Sesion
from kbot.procesos.configuracion import Configuracion
from kbot.procesos.tareas_broker import TareasBroker, Visto
from kbot.procesos.tareas_riesgo import TareasRiesgo
from tools.reproduccion.reloj import EPOCA, ESQUEMA, MICRO, RelojBase, solo_desechable

ROLES: Final = {
    "svc-risk": "kbot_risk",
    "svc-broker": "kbot_broker",
    "svc-watchdog": "kbot_watchdog",
}
CUENTA: Final = ("trading", "ledger", "ops")
SIEMPRE: Final = datetime(9999, 1, 1, tzinfo=UTC)
TURNOS: Final = "market.feed_turns"
# Of the account and without a number: their rows are of the turn in which they were recorded, for
# nobody writes them without the account (``feed_interest_set``, ``feed_hold_open``).
POR_HORA: Final = {"market.feed_interest": "recorded_at", "market.feed_holds": "recorded_at"}
# Those of a table with turns that may have none (§7.8.6): what is written without the account, and
# the product reads as it was then; and the objections, which look at lives already released.
SUELTAS: Final = {
    "ops.sessions": "started_at",
    "ops.events": "recorded_at",
    "trading.result_objections": "recorded_at",
}
# Where ``trading.is_up_to_date`` looks for something of after a batch, without saying until when.
# At its turn there was nothing: what came later is not there while it is given again.
AL_DIA: Final[Mapping[str, str]] = {
    "market.candles": "recorded_at",
    "market.data_quality_minute": "recorded_at",
    "market.feed_rest_checks": "conocido",
    "market.funding_rates": "recorded_at",
    "market.late_ws_candles": "recorded_at",
    "market.minute_status": "recorded_at",
    "market.quiet_minutes": "recorded_at",
    "market.trading_seen_late": "recorded_at",
    "market.ws_candles": "recorded_at",
}
# The holds of the owner are of no life, nor of any turn (§7.3.7).
DEL_PROPIETARIO: Final = """hold_id IN (
    SELECT o.hold_id FROM market.feed_holds o WHERE o.kind = 'abierta' AND o.interest_id IS NULL
)"""
# An objection is to a life already released, of something that its result rests on, and it goes
# with its alert (§7.6.6).
OBJECIONES: Final = """
WITH dicha AS (
    SELECT o.*, 'objecion:' || o.result_id || ':' || o.supposed || ':'
        || extract(epoch FROM o.moment)::int8 AS clave
    FROM trading.result_objections o
), avisada AS (
    SELECT e.dedupe_key AS clave FROM ops.events e
    WHERE e.kind = 'alerta' AND e.dedupe_key LIKE 'objecion:%'
)
SELECT d.clave || ': su vida no estaba soltada' FROM dicha d
WHERE NOT EXISTS (
    SELECT 1 FROM trading.life_releases l
    WHERE l.result_id = d.result_id AND l.released_at <= d.recorded_at
)
UNION ALL
SELECT d.clave || ': su resultado no se apoya en eso' FROM dicha d
WHERE NOT EXISTS (
    SELECT 1 FROM trading.sim_evidence v,
        jsonb_array_elements(v.evidence::jsonb #> '{final,supuestos}') x
    WHERE v.result_id = d.result_id AND x ->> 'supuesto' = d.supposed
      AND (x ->> 'minuto')::timestamptz = d.moment
      AND v.revision = (
          SELECT max(w.revision) FROM trading.sim_evidence w WHERE w.result_id = d.result_id
      )
)
UNION ALL
SELECT coalesce(d.clave, a.clave) || ': la objeción o su alerta, y no las dos'
FROM dicha d FULL JOIN avisada a ON a.clave = d.clave
WHERE d.clave IS NULL OR a.clave IS NULL
"""
# Whole from the beginning: of no account.
ENTERAS: Final = ("trading.fee_observations", "trading.fee_observation_pairs", "trading.signals")
# The control of each life that is still alive, and of those of the turn: what a turn may change.
PASOS: Final = """
SELECT {} FROM trading.life_steps s WHERE s.reservation_id = ANY(%s) OR NOT EXISTS (
    SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = s.reservation_id
)
"""
# The hours of measuring, and what is only of a connection.
MEDIDAS: Final[Mapping[str, frozenset[str]]] = {
    "*": frozenset({"recorded_at"}),
    "ops.sessions": frozenset({"backend_pid"}),
    "trading.crossings": frozenset({"transaction"}),
    "trading.step_times": frozenset({"transaction"}),
}
# Those of a step, in the order in which they passed; the account is taken between both.
ANTES: Final = (("no_visto_at", "visto_at"), ("pide_at", "toma_at"))
DESPUES: Final = ("toma_at", "calculado_at", "escrito_at")
IDENTIFICADORES: Final = f"""
CREATE FUNCTION {ESQUEMA}.uuidv7() RETURNS uuid LANGUAGE plpgsql VOLATILE
    SET search_path = pg_catalog
AS $$
DECLARE
    v_left text := coalesce(current_setting('reproduccion.ids', true), '');
BEGIN
    IF v_left = '' THEN
        RETURN uuidv7();
    END IF;
    PERFORM set_config('reproduccion.ids', substr(v_left, 38), true);
    RETURN left(v_left, 36)::uuid;
END
$$
"""
# Those that look at the clock again after the account is taken, to decide (§7.8.6).
OTRA_HORA: Final[Mapping[str, str]] = {
    "consumo": "trading.consume(int8, text, int8)",
    "fin": "trading.release_reservation(int8, uuid, text, text)",
    "caducidad": "trading.expire_reservation(int8, uuid)",
    "escrito": "trading.record_times(int8, uuid, int8, jsonb)",
}
# The clock of one of them alone, before that of the base: the hours that it read, one after
# another, and the last one from then on. Without any, that of the turn.
# The rows are compared by what is read of them, and an hour is read with the zone of its session.
EN_UTC: Final = "SET TimeZone TO 'UTC'"
SU_RELOJ: Final = """
CREATE FUNCTION {0}.clock_timestamp() RETURNS timestamptz LANGUAGE plpgsql VOLATILE
    SET search_path = pg_catalog
AS $$
DECLARE
    v_left text := coalesce(current_setting({1}, true), '');
BEGIN
    IF v_left = '' THEN
        RETURN {2}.clock_timestamp();
    END IF;
    IF strpos(v_left, ',') > 0 THEN
        PERFORM set_config({1}, substr(v_left, strpos(v_left, ',') + 1), true);
    END IF;
    RETURN timestamptz 'epoch' + split_part(v_left, ',', 1)::int8 * interval '1 microsecond';
END
$$
"""
CON_TURNO: Final = """
SELECT n.nspname || '.' || c.relname,
       array_agg(a.attname::text ORDER BY a.attnum),
       array_agg(a.attname::text ORDER BY a.attnum) FILTER (WHERE a.attidentity <> ''),
       bool_or(a.attname = 'turn'), bool_or(a.attname = 'paper_account_id')
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
    AND NOT a.attisdropped AND a.attgenerated = ''  -- one that is made says nothing else
WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition
  AND n.nspname IN ('trading', 'ledger', 'ops', 'market', 'config')
GROUP BY 1 ORDER BY 1
"""
PARTICIONES: Final = """
SELECT n.nspname, p.relname, c.relname, pg_get_expr(c.relpartbound, c.oid)
FROM pg_catalog.pg_inherits i
JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
JOIN pg_catalog.pg_class p ON p.oid = i.inhparent
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relispartition AND c.relkind IN ('r', 'p') ORDER BY 1, 2, 3
"""
CLAVES: Final = """
SELECT k.conname, k.conrelid::regclass::text, k.confrelid::regclass::text,
       (SELECT array_agg(a.attname::text ORDER BY array_position(k.conkey, a.attnum))
        FROM pg_catalog.pg_attribute a WHERE a.attrelid = k.conrelid AND a.attnum = ANY(k.conkey)),
       (SELECT array_agg(a.attname::text ORDER BY array_position(k.confkey, a.attnum))
        FROM pg_catalog.pg_attribute a
        WHERE a.attrelid = k.confrelid AND a.attnum = ANY(k.confkey))
FROM pg_catalog.pg_constraint k
WHERE k.contype = 'f' AND k.conparentid = 0
"""
type Fila = dict[str, Any]


class NoReconocida(Exception):
    """No function of the product writes these rows, or something of them is missing."""


@dataclass(frozen=True)
class Tabla:
    nombre: str
    columnas: tuple[str, ...]
    generadas: tuple[str, ...]  # those of an identity
    con_turno: bool
    con_cuenta: bool

    @property
    def sql(self) -> sql.Composable:
        return sql.Identifier(*self.nombre.split("."))

    def lista(self) -> sql.Composable:
        return sql.SQL(", ").join(map(sql.Identifier, self.columnas))


def tablas(conn: psycopg.Connection) -> dict[str, Tabla]:
    return {
        name: Tabla(name, tuple(columns), tuple(made or ()), turn, account)
        for name, columns, made, turn, account in conn.execute(CON_TURNO).fetchall()
    }


def claves(conn: psycopg.Connection) -> Iterator[str]:
    """The foreign keys that some row does not keep."""
    for name, child, parent, columns, others in conn.execute(CLAVES).fetchall():
        same = sql.SQL(" AND ").join(
            sql.SQL("p.{} = c.{}").format(sql.Identifier(b), sql.Identifier(a))
            for a, b in zip(columns, others, strict=True)
        )
        whole = sql.SQL(" AND ").join(
            sql.SQL("c.{} IS NOT NULL").format(sql.Identifier(a)) for a in columns
        )
        query = sql.SQL(
            "SELECT 1 FROM {} c WHERE {} AND NOT EXISTS (SELECT 1 FROM {} p WHERE {}) LIMIT 1"
        ).format(sql.SQL(child), whole, sql.SQL(parent), same)
        if conn.execute(query).fetchone():
            yield f"{child}: una fila sin la suya de {parent} ({name})"


@dataclass(frozen=True)
class Turno:
    """What a turn wrote, as the capture has it."""

    numero: int
    clase: str
    run_id: str | None
    at: datetime
    hasta: datetime | None  # the hour of the next one, if there is any
    filas: Mapping[str, Sequence[Fila]]

    @property
    def sesion(self) -> str:
        if self.run_id is None:
            raise NoReconocida("un turno de un servicio sin su sesión")
        return self.run_id

    def una(self, tabla: str) -> Fila | None:
        """Its only row of a table, if it has any."""
        found = self.filas.get(tabla, ())
        if len(found) > 1:
            raise NoReconocida(f"{len(found)} filas de {tabla}")
        return found[0] if found else None

    def clase_de(self, kind: str) -> Fila | None:
        """Its row of ``feed_turns`` of that kind."""
        found = [f for f in self.filas.get(TURNOS, ()) if f["kind"] == kind]
        if len(found) > 1:
            raise NoReconocida(f"{len(found)} filas de clase {kind}")
        return found[0] if found else None


class Captura:
    """The base whose history is given again. It is only read."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        conn.execute(EN_UTC)
        self.tablas = tablas(conn)
        accounts = conn.execute("SELECT paper_account_id FROM trading.paper_accounts").fetchall()
        if len(accounts) != 1:
            raise NoReconocida(f"la captura tiene {len(accounts)} cuentas, y no una")
        self.cuenta: int = accounts[0][0]
        self.donde: dict[int, list[str]] = {}
        for t in self.tablas.values():
            if t.con_turno:
                query = sql.SQL("SELECT DISTINCT turn FROM {} WHERE turn IS NOT NULL")
                for (turn,) in conn.execute(query.format(t.sql)).fetchall():
                    self.donde.setdefault(turn, []).append(t.nombre)
        self.horas: dict[int, datetime] = dict(
            conn.execute("SELECT turn, at FROM market.feed_turns WHERE kind = 'turno'").fetchall()
        )
        self.sesiones: dict[str, str] = dict(
            conn.execute("SELECT run_id, service FROM ops.sessions").fetchall()
        )

        # there is one at a time, and each one begins in a turn
        self.brokers: list[tuple[int, str]] = conn.execute(
            "SELECT turn, run_id FROM ops.sessions WHERE turn IS NOT NULL"
        ).fetchall()

    @property
    def ultimo(self) -> int:
        query = "SELECT last FROM trading.account_turns WHERE paper_account_id = %s"
        return int(self.conn.execute(query, (self.cuenta,)).fetchall()[0][0])

    def filas(self, tabla: str, donde: sql.Composable, args: Sequence[Any]) -> list[Fila]:
        """As the driver gives them; a jsonb goes back as it came."""
        t = self.tablas[tabla]
        query = sql.SQL("SELECT {} FROM {} WHERE {}").format(t.lista(), t.sql, donde)
        return [dict(zip(t.columnas, row, strict=True)) for row in self.conn.execute(query, args)]

    def turno(self, n: int) -> Turno:
        rows = {t: self.filas(t, sql.SQL("turn = %s"), (n,)) for t in self.donde.get(n, ())}
        first = next((f for f in rows.get(TURNOS, ()) if f["kind"] == "turno"), None)
        mark = next(iter(rows.get(TURNOS, ())), None)
        if mark is None:
            raise NoReconocida("no dice quién tomó la cuenta")
        until = self.siguiente(n)
        for name in POR_HORA:
            if found := self.filas(name, *_por_hora(name, mark["at"], until)):
                rows[name] = found
        said = first or mark
        run = said["run_id"]
        if run is None and said["class"] == "broker":  # a step and a supervision only say the class
            run = max((t, r) for t, r in self.brokers if t <= n)[1]
        return Turno(n, said["class"], run, said["at"], until, rows)

    def sin_explicar(self) -> Iterator[str]:
        """What is of no turn from the first one to the last one said by the account."""
        last = self.ultimo
        for t in self.tablas.values():
            if not t.con_turno:
                continue
            query = sql.SQL("SELECT turn FROM {} WHERE turn NOT BETWEEN 1 AND %s OR (turn IS NULL"
                            " AND %s) LIMIT 1").format(t.sql)  # fmt: skip
            for (turn,) in self.conn.execute(query, (last, t.nombre not in SUELTAS)):
                yield f"{t.nombre}: una fila " + ("sin turno" if turn is None else f"del {turn}")

    def siguiente(self, n: int) -> datetime | None:
        """The hour of the next turn: until it, whatever is written with the account is of this."""
        rows = self.conn.execute(
            "SELECT min(at) FROM market.feed_turns WHERE turn = %s", (n + 1,)
        ).fetchall()
        at: datetime | None = rows[0][0]
        return at


class Conexion:
    """The connection that the product is given: that of the work base, whose transaction is
    already open. Its own transactions are savepoints of it."""

    autocommit = True
    closed = False

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn, self.dentro = conn, 0

    @property
    def info(self) -> Any:
        inside = TransactionStatus.INTRANS if self.dentro else TransactionStatus.IDLE
        return SimpleNamespace(transaction_status=inside)

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        self.dentro += 1
        try:
            with self.conn.transaction() as given:
                yield given
        finally:
            self.dentro -= 1

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(query, str) and query.startswith("SET TRANSACTION"):
            return self.conn.cursor()  # that of the whole turn is said already
        return self.conn.execute(query, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.conn, name)


class _Riesgo(TareasRiesgo):
    """With the beat that the turn says that it saw."""

    latido: tuple[int, datetime] | None = None

    def _latido(self) -> tuple[int, datetime] | None:
        return self.latido


class _Broker(TareasBroker):
    """With the hours of the step that its process measured. An alert of its path is of the same
    turn, and whether there is one comes out of them (§7.7.10)."""

    medidas: Mapping[str, Fila] = {}  # by life

    def _tiempos(
        self, conn: Any, done: broker.Hecho, lote: Corte, seen: Visto, asks: datetime
    ) -> None:
        row = self.medidas[done.vida]
        seen = Visto(lote.lote, row["no_visto_at"], row["visto_at"])
        done = replace(done, calculado=row["calculado_at"])
        super()._tiempos(conn, done, lote, seen, row["pide_at"])


@dataclass(frozen=True)
class Diferencia:
    tabla: str
    que: str


@dataclass(frozen=True)
class Resultado:
    """What became of a turn."""

    turno: int
    transicion: str
    como: str  # igual, distinta, sin_foto or no_comprobada
    diferencias: tuple[Diferencia, ...] = ()
    motivo: str | None = None


@dataclass
class Taller:
    """The work base. ``conn`` and ``mano`` are of its administrator: the turns are given with the
    first and the rows put with the second, since the setting with which they are put makes the
    server forget every plan of its session."""

    conn: psycopg.Connection
    mano: psycopg.Connection
    reloj: RelojBase
    captura: Captura
    configuracion: Configuracion
    puestos: dict[str, datetime] = field(default_factory=dict)  # up to when each loose table is
    procesos: dict[str, Any] = field(default_factory=dict)  # what each session keeps
    tablas: dict[str, Tabla] = field(init=False)
    escritas: sql.Composed = field(init=False)  # the tables where a turn wrote

    def __post_init__(self) -> None:
        self._una_sola_base()
        for conn in (self.conn, self.mano):
            conn.execute(EN_UTC)
        # The same few statements go in every turn, over tables of forty days of partitions, and
        # planning them costs far more than running them. Which plan is used changes no result.
        # psycopg forgets what it prepared at each rollback, in case what the transaction created
        # was looked at: a turn creates nothing, and all of them end in one.
        self.conn.prepare_threshold = 1
        self.conn._prepared.clear = lambda: False  # type: ignore[method-assign]
        self.conn.execute("SET plan_cache_mode = force_generic_plan")
        self.conn.execute(sql.SQL("SET search_path = {}, pg_catalog, public").format(
            sql.Identifier(ESQUEMA)))  # fmt: skip
        self.conn.execute(IDENTIFICADORES)
        for key, signature in OTRA_HORA.items():
            self._su_reloj(f"{ESQUEMA}_{key}", f"{ESQUEMA}.{key}", signature)
        self.tablas = tablas(self.conn)
        if self.tablas != self.captura.tablas:
            raise NoReconocida("la captura no es de este esquema")
        self.escritas = sql.SQL(" UNION ALL ").join(
            sql.SQL("SELECT {} WHERE EXISTS (SELECT 1 FROM {} WHERE turn = %(turno)s)").format(
                sql.Literal(t.nombre), t.sql
            )
            for t in self.tablas.values()
            if t.con_turno
        )

    def _una_sola_base(self) -> None:
        """Before anything is changed: what is written by any of the three connections goes to one
        base, and it is a disposable one. A copy of the base has its same schema, and another
        server can have the same names: each session is looked for among those that the first one
        sees in its own base."""
        for conn in (self.conn, self.mano, self.reloj.conn):
            solo_desechable(conn)
            [(pid, began)] = conn.execute(
                "SELECT pid, backend_start::text FROM pg_catalog.pg_stat_activity"
                " WHERE pid = pg_catalog.pg_backend_pid()"
            ).fetchall()
            here = self.conn.execute(
                "SELECT 1 FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_database d"
                " ON d.oid = a.datid WHERE d.datname = pg_catalog.current_database()"
                " AND a.pid = %s AND a.backend_start::text = %s",
                (pid, began),
            ).fetchall()
            if not here:
                raise NoReconocida("las conexiones del taller no son de la misma base")

    def _su_reloj(self, schema: str, setting: str, signature: str) -> None:
        name = sql.Identifier(schema)
        self.conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        self.conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO PUBLIC").format(name))
        self.conn.execute(
            sql.SQL(SU_RELOJ).format(name, sql.Literal(setting), sql.Identifier(ESQUEMA))
        )
        [(path,)] = self.conn.execute(
            "SELECT substr(c, 13) FROM pg_proc p, unnest(p.proconfig) c"
            " WHERE p.oid = %s::regprocedure AND c LIKE 'search_path=%%'",
            (signature,),
        ).fetchall()
        self.conn.execute(f"ALTER FUNCTION {signature} SET search_path = {schema}, {path}")

    # -- what is put ------------------------------------------------------------------------------

    @contextmanager
    def _a_mano(self) -> Iterator[None]:
        """Rows as they are, without what they would set off."""
        with self.mano.transaction():
            self.mano.execute("SET LOCAL session_replication_role = replica")
            yield

    def cargar(self) -> None:
        """Everything that is of no account, whole."""
        have = {row[2] for row in self.conn.execute(PARTICIONES).fetchall()}
        self.conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(OWNER)))
        for schema, parent, name, bound in self.captura.conn.execute(PARTICIONES).fetchall():
            if name not in have:
                self.conn.execute(
                    sql.SQL("CREATE TABLE {} PARTITION OF {} ").format(
                        sql.Identifier(schema, name), sql.Identifier(schema, parent)
                    )
                    + sql.SQL(bound)
                )
        self.conn.execute("RESET ROLE")
        for t in self.tablas.values():
            schema = t.nombre.split(".")[0]
            of_account = schema in CUENTA and t.nombre not in ENTERAS
            if of_account or t.con_turno or t.nombre in POR_HORA:
                continue
            with self._a_mano():
                self.mano.execute(sql.SQL("DELETE FROM {}").format(t.sql))
                self._copia(t, sql.SQL("true"))
        for t in self.tablas.values():
            if t.con_turno:
                self.conn.execute(sql.SQL("CREATE INDEX ON {} (turn)").format(t.sql))
        self.conn.execute("ANALYZE")

    def _copia(self, t: Tabla, donde: sql.Composable) -> None:
        out = sql.SQL("COPY (SELECT {} FROM {} WHERE {}) TO STDOUT").format(t.lista(), t.sql, donde)
        into = sql.SQL("COPY {} ({}) FROM STDIN").format(t.sql, t.lista())
        with (
            self.captura.conn.cursor() as source,
            self.mano.cursor() as target,
            source.copy(out) as read,
            target.copy(into) as write,
        ):
            for data in read:
                write.write(data)

    def _sueltas(self, at: datetime) -> None:
        """What others had written without the account until that hour."""
        for name, column in SUELTAS.items():
            t, since = self.tablas[name], self.puestos.get(name)
            where = sql.SQL("turn IS NULL AND {} < {}").format(
                sql.Identifier(column), sql.Literal(at)
            )
            if since is not None:
                where += sql.SQL(" AND {} >= {}").format(sql.Identifier(column), sql.Literal(since))
            with self._a_mano():
                self._copia(t, where)
            self.puestos[name] = at
        holds = "market.feed_holds"
        whole = sql.SQL("recorded_at < {} AND ").format(sql.Literal(at)) + sql.SQL(DEL_PROPIETARIO)
        if (since := self.puestos.get(holds)) is not None:
            whole += sql.SQL(" AND recorded_at >= {}").format(sql.Literal(since))
        with self._a_mano():
            self._copia(self.tablas[holds], whole)
        self.puestos[holds] = at

    def poner(self, turno: Turno, pasos: Sequence[Fila]) -> None:
        """The rows of the capture, in the place of those of the repetition."""
        with self._a_mano():
            for name, rows in turno.filas.items():
                t = self.tablas[name]
                query = sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
                    t.sql, t.lista(), sql.SQL(", ").join([sql.Placeholder()] * len(t.columnas))
                )
                with self.mano.cursor() as cursor:
                    cursor.executemany(query, [_valores(row) for row in rows])
            if turno.numero == 1:
                self._copia(self.tablas["trading.paper_accounts"], sql.SQL("true"))
            steps = self.tablas["trading.life_steps"]
            for row in pasos:
                self.mano.execute(
                    "DELETE FROM trading.life_steps WHERE reservation_id = %s",
                    (row["reservation_id"],),
                )
                query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    steps.sql, steps.lista(),
                    sql.SQL(", ").join([sql.Placeholder()] * len(steps.columnas)),
                )  # fmt: skip
                self.mano.execute(query, _valores(row))
            self.mano.execute(
                "INSERT INTO trading.account_turns (paper_account_id, last, transaction, told)"
                " VALUES (%s, %s, '0', true) ON CONFLICT (paper_account_id)"
                " DO UPDATE SET last = excluded.last, transaction = '0', told = true",
                (self.captura.cuenta, turno.numero),
            )

    def acaba(self) -> Iterator[str]:
        """What does not add up once every turn is given: a row that is of none, one that is not
        here as it was there, and a key that is not kept, for the rows were put without them."""
        yield from self.captura.sin_explicar()
        self._sueltas(SIEMPRE)  # also what came after the last turn
        for t in self.tablas.values():
            if t.con_turno or t.nombre in POR_HORA:
                query = sql.SQL("SELECT count(*), md5(string_agg(f.x, '|' ORDER BY f.x)) FROM"
                                " (SELECT ROW({})::text AS x FROM {}) f")  # fmt: skip
                query = query.format(t.lista(), t.sql)
                here = self.conn.execute(query).fetchall()
                there = self.captura.conn.execute(query).fetchall()
                if here != there:
                    yield f"{t.nombre}: {here[0][0]} filas, y en la captura {there[0][0]}"
        yield from claves(self.conn)
        for (what,) in self.conn.execute(OBJECIONES).fetchall():
            yield f"trading.result_objections: {what}"

    # -- what is given again ----------------------------------------------------------------------

    def repetir(self, n: int) -> Resultado:
        """The turn ``n`` once more, and its rows in their place."""
        try:
            turno = self.captura.turno(n)
        except NoReconocida as error:
            return Resultado(n, "ninguna", "no_comprobada", motivo=str(error))
        found, steps = self.comprobar(turno)
        self.poner(turno, steps)
        return found

    def comprobar(self, turno: Turno) -> tuple[Resultado, list[Fila]]:
        """What the product writes from the same state against what the turn wrote, and the control
        that each step leaves. The base stays as it was."""
        self._sueltas(turno.at)
        n, name, steps = turno.numero, "ninguna", []
        try:
            name, call = self.transicion(turno)
            if call is None:
                differ = [*self._sin_foto(turno), *_horas(turno)]
                found = Resultado(n, name, "distinta" if differ else "sin_foto", tuple(differ))
            else:
                differ, steps = self._da(turno, call)
                differ += _horas(turno)
                found = Resultado(n, name, "distinta" if differ else "igual", tuple(differ))
        except Exception as error:  # whatever the product says to it: it was not given again
            text = f"{type(error).__name__}: {error}"
            found = Resultado(n, name, "no_comprobada", motivo=text[:600])
        if found.como not in ("igual", "sin_foto"):
            self.procesos.clear()  # nothing of a repetition that was not the same is kept
        return found, steps

    def _da(
        self, turno: Turno, call: Callable[[Any], object]
    ) -> tuple[list[Diferencia], list[Fila]]:
        self.reloj.fija(turno.at)
        self._secuencias(turno)
        mine = [f for f in turno.filas.get(TURNOS, ()) if f["kind"] == "paso"]
        with self.conn.transaction(force_rollback=True):
            if "trading.result_resolution_ends" in turno.filas:
                self._sin_lo_de_despues(turno)
            self._como(turno)
            call(Conexion(self.conn))
            self.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
            self.conn.execute("RESET SESSION AUTHORIZATION")
            self.conn.execute("RESET ROLE")
            differ = self._compara(turno)
            t = self.tablas["trading.life_steps"]
            steps = [
                dict(zip(t.columnas, row, strict=True))
                for row in self.conn.execute(
                    sql.SQL(PASOS).format(t.lista()), ([f["reservation_id"] for f in mine],)
                )
            ]
        return differ, steps

    def _sin_lo_de_despues(self, turno: Turno) -> None:
        """The market of a petition as it was at its turn (``AL_DIA``), until this is undone."""
        [end] = turno.filas["trading.result_resolution_ends"]
        pair = self.conn.execute(
            "SELECT r.market, r.symbol FROM trading.result_resolutions q"
            " JOIN trading.sim_results s ON s.result_id = q.result_id"
            " JOIN trading.risk_reservations r ON r.position_id = s.position_id"
            " WHERE q.audit_id = %s",
            (end["audit_id"],),
        ).fetchone()
        if pair is None:
            raise NoReconocida("el final de una petición que no está")
        self.conn.execute("SET LOCAL session_replication_role = replica")
        for name, column in AL_DIA.items():
            query = sql.SQL("DELETE FROM {} WHERE market = %s AND symbol = %s AND {} > %s")
            table = sql.Identifier(*name.split("."))
            self.conn.execute(query.format(table, sql.Identifier(column)), (*pair, turno.at))
        self.conn.execute("SET LOCAL session_replication_role = origin")

    def _como(self, turno: Turno) -> None:
        """As the service that gave it: its role, its session, its identifiers and the later hours
        that it read."""
        ids = sorted(
            str(row[column])
            for name, column in (("trading.sim_orders", "order_id"), ("ops.events", "event_id"))
            for row in turno.filas.get(name, ())
            if row[column].version == 7
        )
        given = {"reproduccion.ids": "".join(f"{i}," for i in ids)}
        for key, hours in _otras_horas(turno).items():
            given[f"{ESQUEMA}.{key}"] = ",".join(str((h - EPOCA) // MICRO) for h in hours)
        service = self.captura.sesiones.get(turno.run_id or "")
        opens = "ops.sessions" in turno.filas  # until it is written it is nobody's
        for name in ROLES:
            mine = turno.run_id if name == service and not opens else ""
            given["kbot.session." + name.removeprefix("svc-")] = mine or ""
        for key, value in given.items():
            self.conn.execute("SELECT set_config(%s, %s, true)", (key, value))
        if service is None:
            self.conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(OWNER)))
        else:
            self.conn.execute(sql.SQL("SET LOCAL SESSION AUTHORIZATION {}").format(
                sql.Identifier(ROLES[service])))  # fmt: skip

    def _secuencias(self, turno: Turno) -> None:
        """Each identity goes on from the first one of the turn; and the connection has the number
        of its session, which is what proves whose it is."""
        if turno.run_id is not None:
            self.conn.execute(
                "SELECT setval('ops.sessions_connection_seq', connection, true) FROM ops.sessions"
                " WHERE run_id = %s UNION ALL"
                " SELECT setval('ops.sessions_connection_seq', %s, true) WHERE %s",
                (
                    turno.run_id,
                    *next(
                        ((f["connection"], True) for f in turno.filas.get("ops.sessions", ())),
                        (1, False),
                    ),
                ),
            )
        for name, rows in turno.filas.items():
            if name == "ops.sessions":
                continue
            for column in self.tablas[name].generadas:
                self.conn.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, %s), %s, false)",
                    (name, column, min(row[column] for row in rows)),
                )

    def _compara(self, turno: Turno) -> list[Diferencia]:
        """Every table where the repetition wrote, or the turn did."""
        wrote = {name for (name,) in self.conn.execute(self.escritas, {"turno": turno.numero})}
        out = []
        for name in sorted(wrote | turno.filas.keys() | POR_HORA.keys()):
            t = self.tablas[name]
            where, args = sql.SQL("turn = %s"), (turno.numero,)
            if name in POR_HORA:
                where, args = _por_hora(name, turno.at, None)
            query = sql.SQL("SELECT {} FROM {} WHERE {}").format(t.lista(), t.sql, where)
            found = [dict(zip(t.columnas, r, strict=True)) for r in self.conn.execute(query, args)]
            out += _difieren(t, found, turno.filas.get(name, ()))
        return out

    # -- which one it was -------------------------------------------------------------------------

    def transicion(self, turno: Turno) -> tuple[str, Callable[[Any], object] | None]:
        """Its name and what gives it again; without that, if it did not keep its photo."""
        return {
            "propietario": self._propietario,
            "riesgo": self._riesgo,
            "broker": self._broker,
            "barrido": self._barrido,
            "watchdog": self._watchdog,
        }[turno.clase](turno)

    def _propietario(self, turno: Turno) -> Any:
        paper = self.captura.cuenta
        if turno.numero == 1:
            [(name, capital)] = self.captura.conn.execute(
                "SELECT name, capital FROM trading.paper_accounts"
            ).fetchall()
            self._secuencia("trading.paper_accounts", "paper_account_id", paper)
            return "apertura", _pide("SELECT trading.open_account(%s, %s)", name, capital)
        if row := turno.una("trading.owner_actions"):
            asked = {k: row[k] for k in ("audit_id", "kind", "restored") if row[k] is not None}
            query = "SELECT trading.record_owner_action(%s, %s)"
            return "accion", self._toma(query, paper, Jsonb(asked))
        row = turno.una("ops.halt_flags")
        if row is not None and row["kind"] == "pausa_propietario":
            query = "SELECT ops.owner_halt(%s, %s, %s)"
            return "pausa", self._toma(query, paper, row["raised"], row["cause"])
        if row := turno.una("trading.result_resolutions"):
            asked = {k: row[k] for k in ("audit_id", "revision", "reason")} | {
                "result_id": str(row["result_id"]),
                "worst": None if row["worst_known"] is None else str(row["worst_known"]),
                "open": row["open_ends"],
            }
            query = "SELECT trading.ask_resolution(%s, %s)"
            return "renuncia", self._toma(query, paper, Jsonb(asked))
        if row := turno.una("trading.declared_inputs"):
            asked = {k: row[k] for k in ("audit_id", "position_id", "kind", "reason")} | {
                "moment": row["moment"].isoformat(),
                "value": None if row["value"] is None else str(row["value"]),
            }
            query = "SELECT trading.declare_input(%s, %s)"
            return "declaracion", self._toma(query, paper, Jsonb(asked))
        if row := turno.una("ops.watchdog_action_states"):
            query = "SELECT ops.resolve_watchdog(%s, %s, %s)"
            return "resuelta", self._toma(query, paper, row["action_id"], row["cause"])
        raise NoReconocida(f"del propietario, con {sorted(turno.filas)}")

    def _toma(self, query: str, *args: Any) -> Callable[[Any], object]:
        def call(conn: Any) -> None:
            conn.execute("SELECT trading.lock_account(%s, 'propietario')", (self.captura.cuenta,))
            conn.execute(query, args)

        return call

    def _secuencia(self, tabla: str, columna: str, valor: int) -> None:
        self.conn.execute(
            "SELECT setval(pg_get_serial_sequence(%s, %s), %s, false)", (tabla, columna, valor)
        )

    def _barrido(self, turno: Turno) -> Any:
        row = turno.una("trading.reservation_ends")
        if row is None:
            raise NoReconocida("un barrido sin ningún final")
        paper = self.captura.cuenta

        def call(conn: Any) -> None:
            en_cuenta(conn, paper, "barrido",
                      lambda c, _: c.execute(CADUCAR, (paper, row["reservation_id"])))  # fmt: skip

        return "caducidad", call

    def _watchdog(self, turno: Turno) -> Any:
        row = turno.una("ops.watchdog_actions")
        if row is None:
            raise NoReconocida("del watchdog, sin actuación")
        given = (self.captura.cuenta, row["request"], row["snapshot"])
        return "actuacion", lambda conn: actuaciones.actuar(conn, *given)

    def _sesion(self, conn: Any, turno: Turno) -> Sesion:
        return Sesion(conn, self.captura.cuenta, turno.sesion, turno.at)

    def _broker(self, turno: Turno) -> Any:
        paper, run = self.captura.cuenta, turno.sesion
        if row := turno.una("ops.sessions"):
            self._latido(row["after_beat"], turno)
            return "sesion", _pide(SESION, paper, run)

        def tasks(conn: Any) -> _Broker:
            known = self.procesos.get(run)
            if known is None:
                start = broker_arranque(self.configuracion, paper, run)
                service = broker.Servicio(paper, self.configuracion.modelo, start)
                known = _Broker(self._sesion(conn, turno), service, self.configuracion.latencia)
                self.procesos[run] = known
            known.sesion = self._sesion(conn, turno)
            times = turno.filas.get("trading.step_times", ())
            known.medidas = {str(f["reservation_id"]): f for f in times}
            return known

        if row := turno.una("trading.consumptions"):
            intent = row["intent_id"]
            return "consumo", lambda conn: tasks(conn).consumir(intent)
        if row := turno.una("trading.result_resolution_ends"):
            return "resolucion", lambda conn: tasks(conn).resolver(row["audit_id"])
        if row := turno.clase_de("marca"):
            lote = self._corte(row["batch_id"])
            return "supervision", lambda conn: tasks(conn).supervisar(lote)
        if row := turno.clase_de("paso"):
            life, lote = str(row["reservation_id"]), self._corte(row["batch_id"])

            def step(conn: Any) -> None:
                with suppress(Agotada):  # told to its loop when what it left is already written
                    tasks(conn).paso(life, lote)

            return "paso", step
        if row := turno.una("trading.life_releases"):
            life = str(row["reservation_id"])

            def call(conn: Any) -> None:
                en_cuenta(conn, paper, "broker",
                          lambda c, at: broker.soltar(c, at, paper, life))  # fmt: skip

            return "suelta", call
        raise NoReconocida(f"del bróker, con {sorted(turno.filas)}")

    def _latido(self, number: int, turno: Turno) -> None:
        """The last beat of the watchdog that a session found: the table keeps only the last."""
        with self._a_mano():
            self.mano.execute("DELETE FROM ops.heartbeats")
            if number:  # of its last session, which was already open
                self.mano.execute(
                    "INSERT INTO ops.heartbeats (paper_account_id, service, run_id, number,"
                    " beat_at, state)"
                    " SELECT paper_account_id, service, run_id, %s, %s, 'visto' FROM ops.sessions"
                    " WHERE service = 'svc-watchdog' ORDER BY started_at DESC LIMIT 1",
                    (number, turno.at),
                )

    def _corte(self, lote: int) -> Corte:
        [(until,)] = self.conn.execute(
            "SELECT hasta FROM market.feed_batches WHERE batch_id = %s", (lote,)
        ).fetchall()
        return Corte(lote, until)

    def _riesgo(self, turno: Turno) -> Any:
        if row := turno.una("trading.bridge_evaluations"):
            return "puente", self._puente(turno, row)
        if row := turno.una("ops.startups"):
            return "arranque", self._arranque(turno, row)
        refused = turno.una("trading.intent_refusals")
        done = turno.una("trading.risk_evaluations")
        action = turno.una("ops.watchdog_action_states")
        if done is None and refused is None and action is None:
            raise NoReconocida(f"del riesgo, con {sorted(turno.filas)}")
        if done is not None and done["snapshot"] is None:
            return "evaluacion", None
        service = self._servicio(turno, done)
        memory = self._memoria(turno)
        ids = [] if done is None else [str(done["evaluation_id"])]
        if action is not None:
            return "integracion", _con_ids(ids, lambda c: actuaciones.integrar(c, service, memory))
        if refused is not None or turno.una("trading.risk_decisions"):
            row = refused or turno.filas["trading.risk_decisions"][0]
            [asked] = self.conn.execute(
                "SELECT kind, intent_id, request_sha256 FROM trading.intents WHERE intent_id = %s",
                (row["intent_id"],),
            ).fetchall()
            return "decision", _con_ids(
                ids, lambda c: riesgo.decidir_intencion(c, service, memory, *asked)
            )
        return "evaluacion", _con_ids(ids, lambda c: riesgo.evaluar_cuenta(c, service, memory))

    def _sin_foto(self, turno: Turno) -> Iterator[Diferencia]:
        """What can be said of an evaluation that did not keep its photo (F5E7-04): that it is the
        next one, over the same state, with what this process brings, that nothing came out of it,
        and that no case of §7.5.5 asked for the photo. **It is not decided again.**"""
        [row] = turno.filas["trading.risk_evaluations"]
        before = self._ultima("trading.risk_evaluations")
        state = self._ultima("trading.risk_states")
        limits = self.configuracion.limites
        for what, fine in {
            "algo más que su registro": sorted(turno.filas) == [TURNOS, "trading.risk_evaluations"]
            and len(turno.filas[TURNOS]) == 1,
            "una decisión": row["kind"] == "evaluar",
            "la primera": before is not None and state is not None,
            "su número": before is None or row["seq"] > before["seq"],
            "su estado": state is not None and row["base_seq"] == state["seq"],
            "otro estado": row["state_seq"] == row["base_seq"],
            "su hora": row["evaluated_at"] == turno.at,
            "su sesión": row["run_id"] == turno.run_id,
            "su turno": [turno.filas[TURNOS][0][k] for k in ("class", "run_id", "at")]
            == ["riesgo", turno.run_id, turno.at],
            "la primera de su sesión": before is None or row["run_id"] == before["run_id"],
            "la primera de su hora": before is None
            or _hora(row["evaluated_at"]) == _hora(before["evaluated_at"]),
            "otros parámetros": before is None
            or row["parameters_sha256"] == before["parameters_sha256"],
            "otros límites": row["limits_sha256"] == limits.fingerprint(),
            "la huella de su registro": row["record_sha256"] == riesgo.huella(row["record"]),
        }.items():
            if not fine:
                yield Diferencia("trading.risk_evaluations", f"sin foto, y {what}")

    def _ultima(self, name: str) -> Fila | None:
        """The last row of the account, which is of an earlier turn."""
        t = self.tablas[name]
        query = sql.SQL("SELECT {} FROM {} ORDER BY seq DESC LIMIT 1").format(t.lista(), t.sql)
        row = self.conn.execute(query).fetchone()
        return None if row is None else dict(zip(t.columnas, row, strict=True))

    def _memoria(self, turno: Turno) -> riesgo.Memoria:
        return riesgo.Memoria.nueva(self.captura.cuenta)

    def _servicio(self, turno: Turno, done: Fila | None) -> riesgo.Servicio:
        """What the process brought: it is in its photo and in its record."""
        said = self.configuracion
        base = riesgo.Servicio(
            cuenta=self.captura.cuenta,
            run_id=turno.sesion,
            limites=said.limites,
            aprobados=said.aprobados,
            propuesta=said.propuesta,
            propuesta_invalida=said.propuesta_invalida,
            auditoria=riesgo.Auditoria(0, 0, False),
            arranque=False,
            latido_watchdog=None,
        )
        if done is None:
            return base
        layer = json.loads(done["record"])["capa"]
        audit = layer["auditoria"]
        audit["diferencias"] = tuple(
            riesgo.Diferencia(d["evaluation_id"], tuple(d["que"])) for d in audit["diferencias"]
        )
        beat = json.loads(done["snapshot"]).get("health", {}).get("watchdog_heartbeat_at")
        return replace(
            base,
            auditoria=riesgo.Auditoria(**audit),
            arranque="arranque" not in layer["motivos"]["sin_reconciliar"],
            latido_watchdog=beat and datetime.fromisoformat(beat),
        )

    def _arranque(self, turno: Turno, row: Fila) -> Callable[[Any], object]:
        found = json.loads(row["checks"])
        beat = None if found["watchdog"] else (0, turno.at)
        if said := found.get("latido"):
            beat = said["numero"], datetime.fromisoformat(said["at"])

        def call(conn: Any) -> None:
            service = self._servicio(turno, None)
            bridge = self.configuracion.puente(self.captura.cuenta, turno.sesion)
            tasks = _Riesgo(self._sesion(conn, turno), service, bridge)
            tasks.latido = beat
            tasks.arrancar()

        return call

    def _puente(self, turno: Turno, row: Fila) -> Callable[[Any], object]:
        # what was loaded then is not kept, but it said which signals it left for later. With all
        # their candles here, those are left again: one that was not to be seen yet, or is not of
        # this version, does not come out in the record as it was there.
        e, pending = row["evaluated_at"], frozenset(json.loads(row["body"])["sin_cargar"])

        def call(conn: Any) -> None:
            service = self.configuracion.puente(self.captura.cuenta, turno.sesion)
            memory, missing = self.procesos.get("puente", puentes.Memoria()), 1
            while missing:
                memory, missing = puentes.preparar(conn, service, memory, e)
            self.procesos["puente"], done = puentes.evaluar_puente(
                conn, service, memory, e, pending
            )
            if not isinstance(done, puentes.Evaluacion):
                raise NoReconocida(f"no se evalúa: {done.motivo}")

        return call


def broker_arranque(said: Configuracion, cuenta: int, run: str) -> broker.Arranque:
    from kbot.capa.arranque import arranque

    return arranque(said.puente(cuenta, run))


def _pide(query: str, *args: Any) -> Callable[[Any], object]:
    return lambda conn: conn.execute(query, args)


def _con_ids(ids: list[str], call: Callable[[Any], object]) -> Callable[[Any], object]:
    """With the identifiers that the process made, in their order."""

    def done(conn: Any) -> None:
        left = [uuid.UUID(i) for i in ids]
        given = SimpleNamespace(**{k: getattr(uuid, k) for k in ("UUID", "uuid5")})
        given.uuid4 = lambda: left.pop(0) if left else uuid.uuid4()
        with (
            mock.patch.object(riesgo, "uuid", given),
            mock.patch.object(actuaciones, "uuid", given),
        ):
            call(conn)

    return done


def _por_hora(
    name: str, at: datetime, until: datetime | None
) -> tuple[sql.Composed, tuple[Any, ...]]:
    """The rows of a table of ``POR_HORA`` that were recorded in a turn."""
    where = sql.SQL("{0} >= %s AND (%s::timestamptz IS NULL OR {0} < %s)").format(
        sql.Identifier(POR_HORA[name])
    )
    if name == "market.feed_holds":
        where += sql.SQL(" AND NOT ") + sql.SQL(DEL_PROPIETARIO)
    return where, (at, until, until)


def _horas(turno: Turno) -> Iterator[Diferencia]:
    """The hours that are not given again, for what they measure: each one is of its turn, which
    ends before the next one begins, and those of a step go one after another."""
    until = turno.hasta or SIEMPRE
    read = [("la segunda hora", at) for hours in _otras_horas(turno).values() for at in hours]
    for name, rows in turno.filas.items():
        read += [(f"{name}.recorded_at", f["recorded_at"]) for f in rows if "recorded_at" in f]
    for what, at in read:
        if not turno.at <= at < until:
            yield Diferencia("las horas", f"{what}, {at}, no es del turno: {turno.at} a {until}")
    for row in turno.filas.get("trading.step_times", ()):
        order = [*ANTES, *pairwise(DESPUES)]
        if row["toma_at"] != turno.at or any(
            row[a] is not None and row[b] is not None and row[a] > row[b] for a, b in order
        ):
            yield Diferencia("las horas", f"las de un paso, desordenadas: {row}"[:600])


def _otras_horas(turno: Turno) -> dict[str, list[datetime]]:
    """What each one of ``OTRA_HORA`` read, from the rows of the turn. A reservation executed ends
    in the step of its life, with its hour; the others, by ``release_reservation``, one after
    another. ``check_exclusion`` writes none: it receives that of the turn, as its reservation."""
    ends = turno.filas.get("trading.reservation_ends", ())
    done = [(row["ended_at"], row["outcome"]) for row in ends if row["outcome"] != "ejecutada"]
    return {
        "consumo": [f["consumed_at"] for f in turno.filas.get("trading.consumptions", ())],
        "fin": sorted(at for at, _ in done),
        "caducidad": sorted(at for at, how in done if how == "caducada")[-1:],
        "escrito": [f["escrito_at"] for f in turno.filas.get("trading.step_times", ())],
    }


def _hora(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _valores(row: Fila) -> list[Any]:
    return [Jsonb(v) if isinstance(v, dict | list) else v for v in row.values()]


def _difieren(t: Tabla, found: Sequence[Fila], expected: Sequence[Fila]) -> Iterator[Diferencia]:
    """The rows of one side that the other does not have; and of two alike, in what."""
    out = MEDIDAS.get(t.nombre, frozenset()) | MEDIDAS.get("*", frozenset())

    def text(row: Fila) -> tuple[tuple[str, str], ...]:
        return tuple((k, repr(v)) for k, v in row.items() if k not in out)

    a, b = Counter(map(text, found)), Counter(map(text, expected))
    more, less = sorted((a - b).elements()), sorted((b - a).elements())
    for one, other in zip(more, less, strict=False):
        columns = [f"{k}: {v[:200]} y no {w[:200]}" for (k, v), (_, w) in
                   zip(one, other, strict=True) if v != w]  # fmt: skip
        yield Diferencia(t.nombre, "; ".join(columns))
    for row in more[len(less) :]:
        yield Diferencia(t.nombre, f"una fila de más: {dict(row)}"[:600])
    for row in less[len(more) :]:
        yield Diferencia(t.nombre, f"falta una fila: {dict(row)}"[:600])


__all__ = [
    "MEDIDAS",
    "Captura",
    "Diferencia",
    "NoReconocida",
    "Resultado",
    "Tabla",
    "Taller",
    "Turno",
    "claves",
]
