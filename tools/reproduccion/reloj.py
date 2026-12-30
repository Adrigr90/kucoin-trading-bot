"""The simulated clock of a disposable base (``02`` §7.8.6, «Un solo reloj»; F5E7-01).

**The clock is replaced by its name, and no text is touched.** The schema ``reproduccion`` has four
functions called as those of PostgreSQL, and goes before ``pg_catalog`` in the ``search_path`` of
the base and of each function. A call without a schema, as all of the product, gets the simulated
one; and the migrations run already so, for the defaults are bound to it.

**The three hours are still three.** Each one is that of PostgreSQL translated: the simulated one in
force at that real instant. ``RelojBase.pon`` notes a pair, the real instant, read from the base,
and the simulated one. The pairs are in a file, which no snapshot hides: they are only added, each
of the same length and with its digest, so one half written is not read.

**Between two pairs the hour stands still,** so that a chain gives the same rows each time. With
``deriva`` it goes on, a thousand times slower and never more than ``DERIVA_MAX``: as in the server,
what a transaction reads later is later, and what is lost by taking one hour for another is seen.

**It is only for a base made here.** ``crear`` marks it, and ``preparar`` refuses any other, and one
with an account."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, Final

import psycopg
from pglast import ast as pg
from pglast import parse_sql
from pglast.enums import DiscardMode, VariableSetKind
from pglast.parser import ParseError, parse_plpgsql_json
from pglast.visitors import Visitor
from psycopg import sql

from kbot.core.instancia import INSTANCE, KRAKEN
from kbot.db.roles import OWNER
from kbot.ops.pgcheck import live_catalog

ESQUEMA: Final = "reproduccion"
PLATAFORMA: Final = "0011"  # the migration that says of which exchange a base is
MARCA: Final = "kbot: base desechable de la reproducción"
DELANTE: Final = (ESQUEMA, "pg_catalog")
RELOJES: Final = {
    "clock_timestamp": "VOLATILE",
    "statement_timestamp": "STABLE",
    "transaction_timestamp": "STABLE",
    "now": "STABLE",
}
DE_UNA_VEZ: Final = 8
EPOCA: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICRO: Final = timedelta(microseconds=1)
DERIVA_MAX: Final = 50  # microseconds: far less than what a program sleeps
# What reads the day of the machine, and is only of partitions (§7.8.6): the chain never calls it.
# Those that prepare them have a copy here, with the day of the clock.
CON_EL_DIA: Final = {
    "market.prepare_partitions()": True,
    "market.retire_day(date,uuid)": False,
    "market.feed_prepare_partitions()": True,
    "market.feed_prune_day(date)": False,
}

# The path of the file is what ``ruta`` gives, and 43, the length of a pair. It is read
# from its end, whose offset is no matter of the clock: the hour in force is nearly always there.
SIMULADA: Final = """
CREATE FUNCTION reproduccion.simulada(p_real timestamptz) RETURNS timestamptz
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
AS $$
DECLARE
    v_us int8 := round(extract(epoch FROM p_real) * 1000000)::int8;
    v_pairs int8;
    v_read int8 := 8;
    v_text text;
    v_at int8;
    v_line text;
BEGIN
    LOOP
        v_text := pg_read_file(reproduccion.ruta(), -43 * v_read, 43 * v_read);
        -- of its last line that ends, backwards: another one may be half written after it
        v_at := length(v_text) - strpos(reverse(v_text), E'\\n') - 41;
        WHILE v_at > 0 LOOP
            v_line := substr(v_text, v_at::int, 42);
            IF left(md5(left(v_line, 33)), 8) = right(v_line, 8) THEN
                IF left(v_line, 16)::int8 <= v_us THEN
                    RETURN timestamptz 'epoch' + interval '1 microsecond' * (
                        substr(v_line, 18, 16)::int8
                        + least((v_us - left(v_line, 16)::int8) / 1000, reproduccion.deriva())
                    );
                END IF;
            END IF;
            v_at := v_at - 43;
        END LOOP;
        SELECT s.size / 43 INTO v_pairs FROM pg_stat_file(reproduccion.ruta()) s;
        IF v_read >= v_pairs THEN
            RAISE EXCEPTION 'reloj: % is of before its first pair', p_real;
        END IF;
        v_read := least(v_read * 8, v_pairs);
    END LOOP;
END
$$
"""
REAL: Final = "SELECT round(extract(epoch FROM pg_catalog.clock_timestamp()) * 1000000)::int8"
# The schemas that are of the product: neither of the server nor of the clock.
PRODUCTO: Final = """
CREATE VIEW reproduccion.producto AS SELECT n.oid FROM pg_catalog.pg_namespace n
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast', 'reproduccion')
"""
FUNCIONES: Final = """
SELECT p.oid::regprocedure::text, p.prosrc, l.lanname, pg_get_functiondef(p.oid),
       (SELECT substr(c, 13) FROM unnest(p.proconfig) c WHERE c LIKE 'search_path=%')
FROM pg_proc p
JOIN reproduccion.producto n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
ORDER BY 1
"""
# Every expression that the base keeps already parsed, with what it is of.
GUARDADAS: Final = """
SELECT 'defecto de ' || c.oid::regclass::text, d.adbin::text
FROM pg_attrdef d JOIN pg_class c ON c.oid = d.adrelid
JOIN reproduccion.producto n ON n.oid = c.relnamespace
UNION ALL
SELECT 'restricción ' || k.conname, k.conbin::text
FROM pg_constraint k JOIN reproduccion.producto n ON n.oid = k.connamespace
WHERE k.conbin IS NOT NULL
UNION ALL
SELECT 'regla de ' || r.ev_class::regclass::text, r.ev_action::text || r.ev_qual::text
FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
JOIN reproduccion.producto n ON n.oid = c.relnamespace
UNION ALL
SELECT 'índice ' || i.indexrelid::regclass::text, concat(i.indexprs::text, i.indpred::text)
FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid
JOIN reproduccion.producto n ON n.oid = c.relnamespace
WHERE i.indexprs IS NOT NULL OR i.indpred IS NOT NULL
UNION ALL
SELECT 'disparador ' || t.tgname, t.tgqual::text
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
JOIN reproduccion.producto n ON n.oid = c.relnamespace
WHERE t.tgqual IS NOT NULL
UNION ALL
SELECT 'política ' || p.polname, concat(p.polqual::text, p.polwithcheck::text) FROM pg_policy p
"""
DE_VERDAD: Final = """
SELECT array_agg(p.oid::int8) FROM pg_proc p
WHERE p.pronamespace = 'pg_catalog'::regnamespace AND p.proname = ANY(%s)
"""
# The clocks of PostgreSQL that have no other name to be hidden by, and its words for an instant.
SIN_NOMBRE: Final = ("timeofday",)
PALABRAS: Final = frozenset({"now", "today", "tomorrow", "yesterday"})
HASTA_LOCALTIMESTAMP: Final = 8  # SQLValueFunctionOp: from there on, users and catalogs


class RelojError(Exception):
    """The base is not one for a simulated clock, or something of it reads the real one."""


@dataclass
class RelojBase:
    """The clock of a base. ``conn`` is of its administrator, in autocommit."""

    conn: psycopg.Connection
    ruta: Path
    deriva: int = 0  # what the hour goes on between two pairs, at most, in microseconds
    ahora: datetime = field(default=EPOCA)
    ultima: int = 0
    archivo: BinaryIO = field(init=False)

    def __post_init__(self) -> None:
        self.archivo = self.ruta.open("ab", buffering=0)

    def pon(self, simulada: datetime) -> None:
        """From this instant on, that is the hour, or one just after the last one that somebody may
        have read. It does not go back."""
        if simulada < self.ahora:
            raise RelojError(f"el reloj no vuelve atrás: de {self.ahora} a {simulada}")
        if self.deriva:
            simulada = max(simulada, self.ahora + (self.deriva + 1) * MICRO)
        self.fija(simulada)

    def fija(self, simulada: datetime) -> None:
        """As ``pon``, and it may go back: only with no transaction that has to go on."""
        [(real,)] = self.conn.execute(REAL).fetchall()
        self.ultima = max(int(real), self.ultima)
        pair = f"{self.ultima:016d} {(simulada - EPOCA) // MICRO:016d}"
        line = f"{pair} {hashlib.md5(pair.encode(), usedforsecurity=False).hexdigest()[:8]}\n"
        # the first one, as many times as pairs are read at once
        self.archivo.write(line.encode("ascii") * (DE_UNA_VEZ if self.ahora == EPOCA else 1))
        self.ahora = simulada

    def cierra(self) -> None:
        self.archivo.close()

    def adelanta(self, cuanto: timedelta = MICRO) -> datetime:
        self.pon(self.ahora + cuanto)
        return self.ahora


def crear(admin: psycopg.Connection, nombre: str) -> None:
    """A new base with the mark of a disposable one."""
    base = sql.Identifier(nombre)
    admin.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
        base, sql.Identifier(OWNER)))  # fmt: skip
    admin.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(base, sql.Literal(MARCA)))


def _migra(url: str, repo: Path, hasta: str) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "tools.reproduccion.migra", "upgrade", hasta],
        cwd=repo, env=os.environ | {"KBOT_DB_ADMIN_URL": url}, capture_output=True, text=True,
        check=False,
    )  # fmt: skip
    if done.returncode != 0:
        raise RelojError(f"las migraciones: {done.stderr[-2000:]}")


def _de_kraken(conn: psycopg.Connection) -> None:
    """The migration that says of which exchange a base is looks at its name, and that of a replay
    is another: it is told here, before the migrations that depend on it."""
    conn.execute("ALTER TABLE market.exchange DISABLE TRIGGER exchange_solo_insercion")
    conn.execute("UPDATE market.exchange SET name = %s, book_levels = 10", (KRAKEN,))
    conn.execute("ALTER TABLE market.exchange ENABLE TRIGGER exchange_solo_insercion")


def preparar(
    conn: psycopg.Connection,
    ruta: Path,
    url: str,
    repo: Path,
    simulada: datetime,
    deriva: bool = False,
) -> RelojBase:
    """The base of ``conn``, an administrator, with its clock at ``simulada`` and the schema of the
    product, whose migrations are run with it. ``url`` is the same base for alembic, and ``ruta`` a
    file that the server can read."""
    solo_desechable(conn)
    [(nombre,)] = conn.execute("SELECT current_database()").fetchall()
    ruta.write_bytes(b"")
    ruta.chmod(0o644)
    conn.execute(f"CREATE SCHEMA {ESQUEMA}")
    conn.execute(f"GRANT USAGE ON SCHEMA {ESQUEMA} TO PUBLIC")
    conn.execute(PRODUCTO)
    conn.execute(
        sql.SQL("CREATE FUNCTION {}.ruta() RETURNS text LANGUAGE sql IMMUTABLE AS {}").format(
            sql.Identifier(ESQUEMA), sql.Literal(f"SELECT '{ruta.resolve().as_posix()}'")
        )
    )
    most = DERIVA_MAX if deriva else 0
    conn.execute(
        f"CREATE FUNCTION {ESQUEMA}.deriva() RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT {most}'"
    )
    conn.execute(SIMULADA)
    for name, kind in RELOJES.items():
        conn.execute(
            f"CREATE FUNCTION {ESQUEMA}.{name}() RETURNS timestamptz LANGUAGE sql {kind}"
            f" AS 'SELECT {ESQUEMA}.simulada(pg_catalog.{name}())'"
        )
    path = sql.SQL(", ".join([*DELANTE, "public"]))
    conn.execute(
        sql.SQL("ALTER DATABASE {} SET search_path = {}").format(sql.Identifier(nombre), path)
    )
    conn.execute(sql.SQL("SET search_path = {}").format(path))  # and this session, open before
    reloj = RelojBase(conn, ruta, most)
    reloj.pon(simulada)
    # alembic makes its table without a schema: in the first one of the path
    conn.execute(f"GRANT CREATE ON SCHEMA {ESQUEMA} TO {OWNER}")
    if INSTANCE.name == KRAKEN:
        _migra(url, repo, PLATAFORMA)
        _de_kraken(conn)
    _migra(url, repo, "head")
    conn.execute(f"ALTER TABLE {ESQUEMA}.alembic_version SET SCHEMA public")
    conn.execute(f"REVOKE CREATE ON SCHEMA {ESQUEMA} FROM {OWNER}")
    _delante(conn)
    if found := problemas(conn, repo):
        raise RelojError("la base lee la hora de verdad: " + "; ".join(found))
    return reloj


def solo_desechable(conn: psycopg.Connection) -> None:
    [(said, there)] = conn.execute(
        "SELECT shobj_description(d.oid, 'pg_database'), to_regclass('trading.paper_accounts')"
        " IS NOT NULL FROM pg_database d WHERE d.datname = current_database()"
    ).fetchall()
    if said != MARCA:
        raise RelojError("no es una base desechable: no lleva la marca de la reproducción")
    if there and conn.execute("SELECT 1 FROM trading.paper_accounts LIMIT 1").fetchone():
        raise RelojError("la base ya tiene una cuenta")


def _delante(conn: psycopg.Connection) -> None:
    """The clock before everything in the path of each function; and what reads the day of the
    machine, without anybody that may call it."""
    prefix = ", ".join(DELANTE)
    for signature, _, _, text, path in conn.execute(FUNCIONES).fetchall():
        if signature in CON_EL_DIA:
            if CON_EL_DIA[signature]:
                _copia(conn, signature, text)
            _cierra(conn, signature)
        elif path is not None:
            conn.execute(f"ALTER FUNCTION {signature} SET search_path = {prefix}, {path}")


def _copia(conn: psycopg.Connection, signature: str, text: str) -> None:
    """The same function with the day of the clock: what a simulated day needs prepared."""
    schema, name = signature.split("(")[0].split(".")
    today = f"(({ESQUEMA}.now() AT TIME ZONE 'UTC')::date)"
    conn.execute(
        text.replace(f"FUNCTION {schema}.{name}(", f"FUNCTION {ESQUEMA}.{name}(", 1).replace(
            "current_date", today
        )
    )
    conn.execute(f"ALTER FUNCTION {ESQUEMA}.{name}() OWNER TO {OWNER}")


def _cierra(conn: psycopg.Connection, signature: str) -> None:
    conn.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    for (who,) in conn.execute(
        "SELECT DISTINCT a.grantee::regrole::text FROM pg_proc p, aclexplode(p.proacl) a"
        " WHERE p.oid = %s::regprocedure AND a.grantee <> p.proowner AND a.grantee <> 0",
        (signature,),
    ).fetchall():
        conn.execute(f"REVOKE ALL ON FUNCTION {signature} FROM {who}")


def particiones(conn: psycopg.Connection) -> None:
    """Those of the simulated days around the hour of the clock."""
    for signature, copy in CON_EL_DIA.items():
        if copy:
            conn.execute(f"SELECT {ESQUEMA}.{signature.split('.')[1]}")


# -- what reads the real clock ---------------------------------------------------------------------


def problemas(conn: psycopg.Connection, repo: Path) -> list[str]:
    """Why this base is not the one of the product with another clock: a function with another body
    or another setting than the approved ones, or something that reads the real clock."""
    [(path,)] = conn.execute("SELECT current_setting('search_path')").fetchall()
    conn.execute("SET search_path = pg_catalog")  # each name with its schema
    try:
        return [*_catalogo(conn, repo), *_expresiones(conn), *_cuerpos(conn)]
    finally:
        conn.execute("SELECT set_config('search_path', %s, false)", (path,))


def _catalogo(conn: psycopg.Connection, repo: Path) -> Iterator[str]:
    text = (repo / "sql" / "security_definer_catalog.json").read_text(encoding="utf-8")
    approved = {entry["signature"]: entry for entry in json.loads(text)}
    prefix = f"search_path={', '.join(DELANTE)}, "
    live = {e["signature"]: e for e in live_catalog(conn)}
    live = {k: v for k, v in live.items() if not k.startswith(f"{ESQUEMA}.")}
    for signature in sorted(approved.keys() | live.keys()):
        found = live.get(signature)
        if found is not None and signature not in CON_EL_DIA:
            put = [c for c in found["config"] if c.startswith(prefix)]
            if len(put) != 1:
                yield f"{signature}: sin el reloj delante"
            found = found | {
                "config": [c.replace(prefix, "search_path=", 1) for c in found["config"]]
            }
        if found != approved.get(signature):
            yield f"{signature}: no es la aprobada"


def _expresiones(conn: psycopg.Connection) -> Iterator[str]:
    """By the identity of the function and not by its text: a default shows no schema."""
    [(oids,)] = conn.execute(DE_VERDAD, ([*RELOJES, *SIN_NOMBRE],)).fetchall()
    calls = re.compile(rf":(?:funcid|opfuncid) (?:{'|'.join(map(str, oids))})\b")
    words = re.compile(rf"\{{SQLVALUEFUNCTION :op [0-{HASTA_LOCALTIMESTAMP}] ")
    for where, tree in conn.execute(GUARDADAS).fetchall():
        if calls.search(tree) or words.search(tree):
            yield where


def _cuerpos(conn: psycopg.Connection) -> Iterator[str]:
    for signature, body, language, text, _ in conn.execute(FUNCIONES).fetchall():
        if signature in CON_EL_DIA:
            continue
        given = _consultas(text) if language == "plpgsql" else [body]
        for query in given:
            for found in horas_de_verdad(query):
                yield f"{signature}: {found}"


def _consultas(text: str) -> Iterator[str]:
    """Each query and expression of a PL/pgSQL function."""

    def walk(node: Any) -> Iterator[str]:
        if isinstance(node, dict):
            if "PLpgSQL_expr" in node:
                yield node["PLpgSQL_expr"]["query"]
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)

    yield from walk(json.loads(parse_plpgsql_json(text)))


class _Horas(Visitor):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []

    def visit_SQLValueFunction(self, _: Any, node: pg.SQLValueFunction) -> None:
        if node.op <= HASTA_LOCALTIMESTAMP:
            self.found.append(f"{node.op.name.removeprefix('SVFOP_')}")

    def visit_FuncCall(self, _: Any, node: pg.FuncCall) -> None:
        schema, name = ("", *(part.sval for part in node.funcname))[-2:]
        if name in SIN_NOMBRE or (name in RELOJES and schema):
            self.found.append(f"{schema}.{name}()".lstrip("."))

    def visit_VariableSetStmt(self, _: Any, node: pg.VariableSetStmt) -> None:
        if node.name == "search_path" or node.kind == VariableSetKind.VAR_RESET_ALL:
            self.found.append("otro search_path")

    def visit_DiscardStmt(self, _: Any, node: pg.DiscardStmt) -> None:
        if node.target == DiscardMode.DISCARD_ALL:
            self.found.append("otro search_path")

    def visit_A_Const(self, _: Any, node: pg.A_Const) -> None:
        text = node.val.sval if isinstance(node.val, pg.String) else ""
        if text.strip().lower() in PALABRAS:
            self.found.append(f"'{text}'")
        elif text.strip().lower() == "search_path":  # of set_config
            self.found.append("otro search_path")


def horas_de_verdad(query: str) -> list[str]:
    """What there is in a query that a clock with the same name does not replace, or that would
    put another one before it. By its tree, for capitals, quotes and casts say nothing."""
    tree = None
    for given in (query, f"SELECT {query}", f"SELECT {query.partition(':=')[2]}"):
        try:
            tree = parse_sql(given)
        except ParseError:
            continue
        break
    if tree is None:
        return [f"no se entiende: {query[:80]}"]
    seen = _Horas()
    seen(tree)
    return seen.found


__all__ = [
    "RelojBase",
    "RelojError",
    "crear",
    "horas_de_verdad",
    "particiones",
    "preparar",
    "problemas",
]
