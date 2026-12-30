"""E4C4-31 and F5E1-11 with PostgreSQL: the copies of before 0005 and of 0005 still restore
after the update.

A cluster "of then" gets the roles and the migrations of Git at the base commit (head 0004),
and the code of then takes its hot copy; ``pg_dumpall`` takes its global objects. The
installed code restores that hot copy with those global objects, and with the global objects
that the installation leaves (those of the cluster of the CI, with the later roles). A hot
copy of the current head restores with the latter. An extra privilege in the hot copy, a
later role with other attributes or a membership, and global objects older than the hot copy
stop the restore: no check becomes a warning.

The same for head 0005 (base 2694da6, before the ledger), head 0006 (base 72eed8f, before
the results) and head 0007 (base 30b68df, before the feed), and the copy of the current head
carries a booked ledger: once restored, its reconciliation is consistent, a request sent
again gives its group without a duplicate, and
nothing is appended to a committed event (F5E1-14). It also carries results with their
evidence, classifications and a correction: once restored, each event keeps one owner, the
chains of revisions, of classifications and of corrections hold, and the retry of the
correction gives the booked one (02 §7.2.9).
"""

from __future__ import annotations

import getpass
import io
import json
import os
import subprocess
import sys
import tarfile
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.backup import local
from kbot.ledger.db import payload, reconciliar_cuenta, stored_events
from kbot.restore import executor, politica, steps
from kbot.restore.cluster import BINDIR, Cluster
from kbot.sim.clasificador import Rama, clasificar
from tests.db import test_alimento as alimento
from tests.db import test_asiento_db as asiento
from tests.db import test_intenciones_db as vidas
from tests.db import test_riesgo_db as riesgo
from tests.db.test_ledger import POSTINGS, book, counts
from tests.db.test_restore import _identity, _tool
from tests.db.test_resultados import (
    FINAL,
    add_evidence,
    as_json,
    booked_position,
    correct,
    correction,
)
from tests.unit.ledger.escenarios import SEQUENCES
from tools.grant_policy import RISK_TABLES

pytestmark = pytest.mark.skipif(
    not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18"
)

REPO = Path(__file__).resolve().parents[2]
MIGRA = Path(__file__).with_name("migra.py")
BASE = "16ba003"
BASE_0005 = "2694da6"
BASE_0006 = "72eed8f"
BASE_0007 = "30b68df"
BASE_0008 = "f06c8fa"
NOW = datetime(2026, 12, 1, 10, 40, tzinfo=UTC)
# The hold of the feed open in the copy of the current head, closed once the copy is made.
FEED_HOLD = uuid.UUID("5a1e0000-0000-4000-8000-000000000008")
THEN_PORT = 5481

# The hot copy of the code of then, in a process whose ``kbot`` is that code.
MAKE_COPY = """
import sys
from datetime import datetime
from pathlib import Path

import kbot
assert Path(kbot.__file__).resolve().is_relative_to(Path(sys.argv[4]).resolve()), kbot.__file__
from kbot.backup import local

copy = local.hot_copy(
    Path(sys.argv[1]), Path(sys.argv[2]), now=datetime.fromisoformat(sys.argv[5]),
    dsn=sys.argv[3], omit={}, listing="L1",
)
print(copy.path)
"""


@dataclass
class Copy:
    plain: Path
    manifest: Path


@dataclass
class Then:
    code: Path
    cluster: Cluster
    identity: Path
    recipients: Path
    root: Path
    hot: Copy
    globals_sql: Path

    def env(self) -> dict[str, str]:
        return {**os.environ, "PYTHONPATH": f"{self.code / 'src'}{os.pathsep}{self.code}"}

    def sql(self, statement: str) -> None:
        _psql(self.cluster, "kbot", ["-c", statement])

    def hot_copy(self, name: str) -> Copy:
        """A hot copy taken by the code of then, from the cluster of then."""
        directory = self.root / name
        directory.mkdir()
        dsn = f"host={self.cluster.socket} port={self.cluster.port} dbname=kbot user=kbot_backup"
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                MAKE_COPY,
                str(directory),
                str(self.recipients),
                dsn,
                str(self.code),
                NOW.isoformat(),
            ],
            capture_output=True,
            text=True,
            env=self.env(),
            cwd=self.code,
            check=False,
        )
        assert done.returncode == 0, done.stderr[-3000:]
        return _decrypted(self.identity, Path(done.stdout.strip().splitlines()[-1]))


def _psql(cluster: Cluster, dbname: str, args: list[str]) -> None:
    subprocess.run(
        [
            str(BINDIR / "psql"),
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            str(cluster.socket),
            "-p",
            str(cluster.port),
            "-U",
            "postgres",
            "-d",
            dbname,
            *args,
        ],
        check=True,
        capture_output=True,
    )


def _decrypted(identity: Path, copy: Path) -> Copy:
    plain = copy.with_name(f"{copy.name}.volcado")
    subprocess.run(
        [_tool("age"), "--decrypt", "-i", str(identity), "-o", str(plain), str(copy / local.DUMP)],
        check=True,
        capture_output=True,
    )
    return Copy(plain, copy / local.MANIFEST)


def _head(copy: Copy) -> list[str]:
    manifest = json.loads(copy.manifest.read_text(encoding="utf-8"))
    return list(manifest["versiones"]["alembic"])


def _then(
    tmp_path_factory: pytest.TempPathFactory, base: str, head: str, port: int
) -> Iterator[Then]:
    """A cluster of then: the roles and migrations of Git at ``base``, its hot copy taken by
    the code of then, and its global objects."""
    root = tmp_path_factory.mktemp(f"cabeza-{head}")
    code = root / "codigo"
    archive = subprocess.run(
        [
            "git",
            "-C",
            str(REPO),
            "archive",
            "--format=tar",
            base,
            "src",
            "tools",
            "migrations",
            "alembic.ini",
            "sql",
        ],
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(code, filter="data")
    # Production of then: its bootstrap superuser is postgres, and roles.sql runs as it.
    cluster = Cluster(root=root / "produccion", superuser="postgres", port=port)
    cluster.root.mkdir()
    identity, recipients = _identity(root)
    try:
        cluster.create()
        cluster.stop()
        (cluster.data / "pg_hba.conf").write_text("local all all trust\n", encoding="utf-8")
        cluster.start()
        _psql(cluster, "postgres", ["-f", str(code / "sql" / "roles.sql")])
        made = Then(code, cluster, identity, recipients, root, Copy(root, root), root)
        migrated = subprocess.run(
            [sys.executable, str(MIGRA), "-c", str(code / "alembic.ini"), "upgrade", "head"],
            capture_output=True,
            text=True,
            cwd=code,
            check=False,
            env={
                **made.env(),
                "KBOT_DB_ADMIN_URL": f"postgresql+psycopg://postgres@/kbot?host={cluster.socket}",
                "PGPORT": str(port),
            },
        )
        assert migrated.returncode == 0, migrated.stderr[-3000:]
        made.hot = made.hot_copy("caliente")
        assert _head(made.hot) == [head]
        made.globals_sql = root / f"globales-{head}.sql"
        subprocess.run(
            [
                str(BINDIR / "pg_dumpall"),
                "--globals-only",
                f"--host={cluster.socket}",
                f"--port={port}",
                "--username=postgres",
                f"--file={made.globals_sql}",
            ],
            check=True,
            capture_output=True,
        )
        text = made.globals_sql.read_text(encoding="utf-8")
        assert "CREATE ROLE kbot_backup;" in text
        assert ("CREATE ROLE kbot_retire;" in text) == (head != "0004")
        yield made
    finally:
        cluster.destroy()


@pytest.fixture(scope="module")
def then(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Then]:
    yield from _then(tmp_path_factory, BASE, "0004", THEN_PORT)


@pytest.fixture(scope="module")
def then_0005(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Then]:
    yield from _then(tmp_path_factory, BASE_0005, "0005", 5488)


@pytest.fixture(scope="module")
def then_0006(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Then]:
    yield from _then(tmp_path_factory, BASE_0006, "0006", 5491)


@pytest.fixture(scope="module")
def then_0007(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Then]:
    yield from _then(tmp_path_factory, BASE_0007, "0007", 5493)


@pytest.fixture(scope="module")
def then_0008(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Then]:
    yield from _then(tmp_path_factory, BASE_0008, "0008", 5496)


@pytest.fixture(scope="module")
def installed_globals(tmp_path_factory: pytest.TempPathFactory, pghost: str) -> Path:
    """The global objects that the installation leaves: those of a cluster with the roles of
    the installed code (09_elegibilidad.sh takes a copy of them right after roles.sql)."""
    path = tmp_path_factory.mktemp("globales") / "globales-actuales.sql"
    subprocess.run(
        [
            str(BINDIR / "pg_dumpall"),
            "--globals-only",
            f"--host={pghost}",
            "--username=postgres",
            f"--file={path}",
        ],
        check=True,
        capture_output=True,
    )
    text = path.read_text(encoding="utf-8")
    assert "CREATE ROLE kbot_retire;" in text and "CREATE ROLE kbot_upload;" in text
    return path


@pytest.fixture(scope="module")
def current_hot(tmp_path_factory: pytest.TempPathFactory, pghost: str) -> Copy:
    root = tmp_path_factory.mktemp("caliente-actual")
    identity, recipients = _identity(root)
    with psycopg.connect(f"host={pghost} dbname=kbot user=postgres", autocommit=True) as conn:
        for name, build in SEQUENCES.items():
            book(conn, build(f"copia-{name}-{os.getpid()}"))
        # 02 §7.2.9: a result with two revisions, two classifications and a correction.
        libro, paper, result = booked_position(conn)
        add_evidence(conn, paper, result, 2)
        first = clasificar(1, FINAL, None, Rama("b1", D("-11")), None)
        second = clasificar(2, FINAL, None, Rama("b2", D("-16")), first)
        fixed = correction(libro, result, 2, 1, "5")
        correct(conn, paper, result, 2, 1, payload(fixed), as_json(second, 2))
        # 02 §7.3.7: the feed, whose control the copy carries and whose volume it leaves out.
        conn.execute("SELECT market.feed_prepare_partitions()")
        symbol = f"R{os.getpid()}USDTM"
        batch = alimento.now_batch(conn)
        when = alimento.just_before(batch)
        batch.trades = [alimento.trade(when, 1, symbol=symbol)]
        batch.marks = [alimento.mark(when, symbol=symbol)]
        batch.books = [alimento.book(when, symbol=symbol)]
        alimento.write(conn, batch)
        alta = alimento.interest(conn, f"copia-{os.getpid()}", True, symbol)
        batch = alimento.now_batch(conn)
        batch.coverage = [("FUTURES", symbol, "abierta", alta, when, None, None)]
        alimento.write(conn, batch)
        alimento.hold_open(conn, FEED_HOLD, alta)
        _the_layer_of_the_risk(conn)
        _the_lives_of_the_layer(conn)
        LIVES["rows"] = _fingerprint(conn)
    copies = root / "copias"
    copies.mkdir()
    copy = local.hot_copy(
        copies,
        recipients,
        now=NOW,
        dsn=f"host={pghost} dbname=kbot user=kbot_backup",
        omit={},
        listing="L1",
    )
    with psycopg.connect(f"host={pghost} dbname=kbot user=postgres", autocommit=True) as conn:
        conn.execute("SELECT market.feed_hold_close(%s)", (FEED_HOLD,))
    made = _decrypted(identity, copy.path)
    assert _head(made) == [politica.CURRENT]
    return made


def _restore(
    tmp_path: Path,
    port: int,
    hot: Copy,
    globals_sql: Path,
    check: Callable[[psycopg.Connection], None] | None = None,
) -> dict[str, Any]:
    """The integral restore of ``root``'s plan, with the expectations it chooses; ``check``
    runs on the restored cluster, started again, before it is removed."""
    plan = {
        "tipo": "integral",
        "muestra": False,
        "caliente": {"volcado": str(hot.plain), "manifiesto": str(hot.manifest)},
        "globales": str(globals_sql),
        "copias_de_dia": {},
        "parquet": {},
    }
    inputs = executor.inputs_from_plan(plan, REPO)
    root = tmp_path / f"restaurar-{port}"
    root.mkdir()
    work = tmp_path / f"trabajo-{port}"
    work.mkdir()
    cluster = Cluster(root=root, superuser=getpass.getuser(), port=port)
    try:
        result = steps.run(cluster, inputs, work, floor=0)
        if check is not None and result.get("estado") == "completa":
            cluster.start()
            with psycopg.connect(cluster.dsn("kbot"), autocommit=True) as conn:
                check(conn)
        return result
    finally:
        cluster.destroy()


def _complete(result: dict[str, Any]) -> None:
    assert result.get("error") is None, result.get("error")
    assert result["estado"] == "completa"
    assert [s["estado"] for s in result["pasos"]] == ["bien"] * 9 + ["no_aplica"]


def test_a_hot_copy_of_0004_restores_with_its_own_global_objects(
    then: Then, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5482, then.hot, then.globals_sql))


def test_a_hot_copy_of_0004_restores_with_the_global_objects_of_after_the_update(
    then: Then, installed_globals: Path, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5483, then.hot, installed_globals))


def _the_feed_control_survives(conn: psycopg.Connection) -> None:
    """02 §7.3.7: the copy carries the control of the feed and none of its volume, a declared
    loss; the open hold stays open, and the recorder goes on with the chain."""
    for table in alimento.VOLUME:
        row = conn.execute(f"SELECT count(*) FROM market.{table}").fetchone()
        assert row is not None and row[0] == 0, f"{table} is volume, never copied"
    for table in ("feed_batches", "feed_interest", "feed_coverage"):
        row = conn.execute(f"SELECT count(*) FROM market.{table}").fetchone()
        assert row is not None and row[0] > 0, f"{table} is control, always copied"
    kinds = conn.execute(
        "SELECT kind FROM market.feed_holds WHERE hold_id = %s", (FEED_HOLD,)
    ).fetchall()
    assert [k[0] for k in kinds] == ["abierta"], kinds
    last, _ = alimento.last_batch(conn)
    assert alimento.write(conn, alimento.now_batch(conn)) == last + 1


# 02 §7.5.12: what the copy of 0009 carries, and what must be the same after it is restored.
RISK_NAME = f"copia-riesgo-{os.getpid()}"


def _the_layer_of_the_risk(conn: psycopg.Connection) -> None:
    """Two states and a parameter set with its captures, an action of the owner, a halt, and
    two events, one completed and one that failed."""
    service = riesgo.Risk(conn)
    service.run = RISK_NAME
    service.begin()
    riesgo.whole_round(conn, service.paper)
    riesgo.act(conn, service.paper, audit_id=RISK_NAME, kind="reiniciar_pico")
    service.evaluate(
        text=riesgo.state_text(1, "a"),
        actions=[riesgo.result(RISK_NAME, "reiniciar_pico")],
        effects=[riesgo.effect("alerta", "a"), riesgo.effect("peticion_propietario", "p")],
    )
    riesgo.halt(conn, service.paper, "watchdog", "watchdog", True)
    to = riesgo.consumer()
    done = riesgo.emit(conn, to, f"prueba:{to}:bien", paper=service.paper)
    failed = riesgo.emit(conn, to, f"prueba:{to}:mal", paper=service.paper, risk=True)
    riesgo.claim(conn, to)
    riesgo.ended(conn, done, 1, "completado")
    riesgo.ended(conn, failed, 1, "fallido", "x")


# what the copy of the current head carries of the lives, for the checks after the restore
LIVES: dict[str, Any] = {}


def _fingerprint(conn: psycopg.Connection) -> dict[str, Any]:
    """Every row of the tables of 0009, table by table."""
    with conn.transaction():
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        return {
            table: conn.execute(
                "SELECT count(*), md5(coalesce(string_agg(md5(t::text), '' ORDER BY md5(t::text)),"
                f" '')) FROM {table} AS t"
            ).fetchone()
            for table in RISK_TABLES
        }


def _the_lives_of_the_layer(conn: psycopg.Connection) -> None:
    """02 §7.5.12: the entries, positions, closes, fundings, components and effects of an
    account."""
    desk = asiento.Desk(conn)
    symbol = asiento.future_symbol()
    asiento.future_metadata(desk, symbol)
    # a position with its stop moved, a close used in two lots, and two fundings, one of 0
    position = desk.position(symbol)
    moved, waiting, last = (desk.tighten(position, level) for level in ("96", "97", "98"))
    evaluation = asiento.evaluation(desk, moved, waiting, last)
    desk.send(asiento.BRIDGE, evaluation, kind="riesgo")
    desk.allowed(moved)
    desk.consume(moved)
    desk.allowed(waiting)
    desk.allowed(last)
    due = asiento.Settled(desk, symbol)
    funding, book = due.request(position, "0.03012", due.write_rate(), due.write_mark())
    paid = desk.send(asiento.FUNDING, funding)
    desk.libro.book = book
    due = asiento.Settled(desk, symbol, "0")
    nothing, book = due.request(position, None, due.write_rate(), due.write_mark())
    desk.send(asiento.FUNDING, nothing)
    desk.libro.book = book
    # the close uses its reservation in two lots, and the first one goes before the T_k that
    # competes with it, in one component
    order = desk.closing(position, "2")
    due = asiento.Settled(desk, symbol)
    quote = desk.quote(symbol)  # its attempt did not know the T_k yet
    rate_at, mark_at = due.write_rate(), due.write_mark()
    component, desk.libro.book = desk.component(
        position,
        max(rate_at, mark_at, quote[0]),
        desk.cancelled(position, order),
        (f"{order}:1", "lote", lambda known: desk.exit(
            order, position, 1, symbol, book=quote, latest=known)),
        (f"funding:{asiento.stamp(due.at)}", "funding", lambda known: due.request(
            position, "0.02008", rate_at, mark_at, known)),
    )  # fmt: skip
    desk.send(asiento.COMPONENT, component)
    lot, book = desk.exit(order, position, 1, symbol)
    view = desk.settle((lot, book))
    whole = desk.send(asiento.COMPONENT, component)
    # a position closed as dust, and a life released
    asset = asiento.spot_symbol()
    dusty, dust = asiento.dust_of(desk, asset)
    desk.settle(dust(asiento.as_dust(dusty, asset)))
    other = asiento.future_symbol()
    built, reservation, done = desk.entered(other)
    desk.settle(built)
    desk.settle(desk.exit(desk.closing(done, "3"), done, 3, other))
    asiento.classified(desk, done)
    desk.send(asiento.RELEASE, reservation)
    # a rejected entry, one refused by the layer, and one that expires
    rejected, impossible = (desk.entry(asiento.future_symbol()) for _ in range(2))
    desk.ready(rejected)
    desk.allowed(rejected, result="rechazada")
    desk.register(impossible)
    desk.cover(impossible, kind="imposible")
    with asiento.locked(conn, desk.paper):
        conn.execute(vidas.REFUSE, (desk.paper, impossible["intent_id"], "cobertura_imposible"))
    brief = vidas.Layer(conn, ttl=1)
    late = brief.entry()
    brief.ready(late)
    brief.allowed(late)
    expired, _ = brief.reservation(late)
    asiento.after(brief.now() + timedelta(seconds=1))
    assert brief.expire(expired)
    # an entry alive, which nobody consumed
    alive = desk.entry(asiento.future_symbol())
    desk.ready(alive)
    desk.allowed(alive)
    LIVES.update(
        paper=desk.paper, position=position, dusty=dusty, done=done, reservation=reservation,
        lot=lot, view=view, funding=funding, paid=paid, bridge=evaluation,
        waiting=waiting["intent_id"], last=last["intent_id"], alive=desk.reservation(alive)[0],
        expired=expired, component=component, whole=whole,
    )  # fmt: skip


def _the_lives_survive(conn: psycopg.Connection) -> None:
    given = LIVES
    paper = given["paper"]
    assert _fingerprint(conn) == given["rows"]

    def ask(sql: str, *args: Any) -> Any:
        return asiento.call(conn, sql, *args)

    def send(sql: str, kind: str, *args: Any) -> Any:
        with asiento.locked(conn, paper, kind):
            return ask(sql, paper, *args)

    # each position with what it holds, and each close with what it still reserves
    held = [
        ask("SELECT trading.open_quantity(%s, %s)", paper, given[name])
        for name in ("position", "dusty", "done")
    ]
    assert held == [1, 0, 0]
    pending = "SELECT coalesce(sum(trading.pending_close(close_reservation_id)), 0)"
    assert ask(f"{pending} FROM trading.close_reservations WHERE paper_account_id = %s", paper) == 0
    ends = dict(
        conn.execute(
            "SELECT reservation_id::text, outcome FROM trading.reservation_ends"
            " WHERE reservation_id = ANY(%s::uuid[])",
            ([given["reservation"], given["expired"], given["alive"]],),
        ).fetchall()
    )
    assert ends == {given["reservation"]: "ejecutada", given["expired"]: "caducada"}
    # what is sent again gives what is recorded, and writes nothing
    assert send(asiento.SETTLE, "broker", Jsonb(given["lot"])) == given["view"]
    assert send(asiento.FUNDING, "broker", Jsonb(given["funding"])) == given["paid"]
    assert send(asiento.COMPONENT, "broker", Jsonb(given["component"])) == given["whole"]
    assert send(asiento.BRIDGE, "riesgo", Jsonb(given["bridge"]))["recorded"] is False
    assert send(asiento.RELEASE, "broker", given["reservation"]) is False
    assert _fingerprint(conn) == given["rows"]
    # the effects of a life go on in their order
    with pytest.raises(psycopg.errors.RaiseException, match="orden_de_la_vida"):
        send(vidas.CONSUME, "broker", given["last"], 0)
    for effect in ("waiting", "last"):
        view = send(vidas.CONSUME, "broker", given[effect], 0)
        assert view["consumption"]["outcome"] == "consumida", view
    # an instrument with an open position admits no other
    with pytest.raises(psycopg.errors.RaiseException, match="exclusion: "), conn.transaction():
        conn.execute(
            "INSERT INTO trading.paper_positions (paper_account_id, position_id, reservation_id,"
            " market, symbol, family, strategy_version, parameter_seq, direction, opened_at,"
            " risk_tiers, correlation_id, interest_id) SELECT r.paper_account_id, r.position_id,"
            " r.reservation_id, o.market, o.symbol, r.family, r.strategy_version,"
            " r.parameter_seq, r.direction, clock_timestamp(), '[]', i.correlation_id,"
            " i.interest_id FROM trading.risk_reservations r JOIN trading.intents i"
            " USING (intent_id) JOIN trading.paper_positions o ON o.position_id = %s"
            " WHERE r.reservation_id = %s",
            (given["position"], given["alive"]),
        )
        conn.execute("SET CONSTRAINTS trading.paper_positions_exclusion IMMEDIATE")


def _the_risk_survives(conn: psycopg.Connection) -> None:
    [(paper,)] = conn.execute(
        "SELECT DISTINCT paper_account_id FROM trading.risk_evaluations WHERE run_id = %s",
        (RISK_NAME,),
    ).fetchall()
    rows = riesgo.states(conn, paper)
    assert [r[:4] for r in rows] == [(1, None, "cuenta_nueva", 0), (2, 1, "guardado", 1)]
    outcomes = conn.execute(
        "SELECT r.outcome FROM ops.event_results r JOIN ops.events e USING (event_id)"
        " WHERE e.paper_account_id = %s ORDER BY r.outcome",
        (paper,),
    ).fetchall()
    assert outcomes == [("completado",), ("fallido",)]
    assert riesgo.flags(conn, paper) == [("watchdog", True, "entradas")]
    # the chain goes on from what was restored, with its set and without repeating its effects
    service = riesgo.Risk(conn, paper)
    service.seq, service.state = rows[-1][0], rows[-1][4]
    service.set_sha256 = riesgo.parameter_set()["body_sha256"]
    service.evaluate(
        text=riesgo.state_text(2, "b"), effects=[riesgo.effect("alerta", "a", "otra vez")]
    )
    alerts = conn.execute(
        "SELECT count(*) FROM ops.events WHERE dedupe_key = %s", (f"efecto:{paper}:alerta:a",)
    ).fetchone()
    assert alerts == (1,)
    assert riesgo.states(conn, paper)[-1][3] == 2


def _the_head_survives(conn: psycopg.Connection) -> None:
    _the_lives_survive(conn)
    _the_risk_survives(conn)
    _the_ledger_survives(conn)
    _the_feed_control_survives(conn)


def _the_ledger_survives(conn: psycopg.Connection) -> None:
    """F5E1-11 and F5E1-14 on the restored cluster."""
    rows = conn.execute("SELECT DISTINCT paper_account_id FROM ledger.events").fetchall()
    papers = sorted(row[0] for row in rows)
    assert len(papers) >= len(SEQUENCES)
    for paper in papers:
        result = reconciliar_cuenta(conn, paper)
        assert result.consistente, (paper, result)
    paper = papers[-1]
    group = stored_events(conn, paper)[0]  # the opening: its accounts are never closed
    before = counts(conn, paper)
    again = conn.execute("SELECT ledger.post_event(%s, %s)", (paper, Jsonb(group))).fetchone()
    assert again is not None and again[0] == group
    assert counts(conn, paper) == before
    with pytest.raises(psycopg.errors.RaiseException, match="ledger: "), conn.transaction():
        conn.execute("SET LOCAL ROLE kbot_fn_owner")
        conn.execute(POSTINGS, (group["event_id"], 0, 50, group["event_id"], 0))
    assert counts(conn, paper) == before

    # F5E1B-03: a capital changed as a corruption would is found after the restore too
    def shift(delta: int) -> None:
        with conn.transaction():
            conn.execute("SET LOCAL session_replication_role = replica")
            conn.execute(
                "UPDATE trading.paper_accounts SET capital = capital + %s"
                " WHERE paper_account_id = %s",
                (delta, paper),
            )

    shift(1)
    try:
        changed = reconciliar_cuenta(conn, paper)
    finally:
        shift(-1)
    assert (changed.consistente, changed.event_id, changed.ordinal) == (
        False,
        group["event_id"],
        0,
    ), changed
    assert reconciliar_cuenta(conn, paper).consistente
    _the_results_survive(conn)


def _the_results_survive(conn: psycopg.Connection) -> None:
    """02 §7.2.9 on the restored cluster: one owner per event, the chains, and the retry."""
    corrections = conn.execute(
        "SELECT l.paper_account_id, l.result_id, l.revision, e.request, e.event_id"
        " FROM trading.sim_result_events l JOIN ledger.events e USING (event_id)"
        " WHERE e.kind = 'correccion'"
    ).fetchall()
    assert corrections, "the copy carries no correction"
    for _, result, revision, request, _ in corrections:
        assert (request["result"], request["revision"]) == (str(result), revision)
    broken = conn.execute(
        "SELECT"
        " (SELECT count(*) FROM trading.sim_evidence"
        "  WHERE ((revision = 1 AND previous IS NULL)"
        " OR (previous IS NOT NULL AND previous = revision - 1)) IS NOT TRUE),"
        " (SELECT count(*) FROM trading.sim_classifications"
        "  WHERE ((seq = 1 AND previous_seq IS NULL)"
        " OR (previous_seq IS NOT NULL AND previous_seq = seq - 1)) IS NOT TRUE),"
        " (SELECT count(*) FROM (SELECT event_id FROM trading.sim_result_events"
        "  GROUP BY event_id HAVING count(*) > 1) AS twice)"
    ).fetchone()
    assert broken == (0, 0, 0), broken
    for paper_id in {row[0] for row in corrections}:
        assert reconciliar_cuenta(conn, paper_id).consistente
    # F5E2B-01: the same whole request, its classification included, gives the original answer,
    # and the other one is refused: a correction of an open position has none, and its revision
    # may be classified later.
    with_one = 0
    for paper, result, revision, request, event_id in corrections:
        group = next(g for g in stored_events(conn, paper) if g["event_id"] == event_id)
        classified = conn.execute(
            "SELECT classification, seq FROM trading.sim_classifications"
            " WHERE result_id = %s AND revision = %s",
            (result, revision),
        ).fetchall()
        answers = []
        for given, seq in [(None, None), *classified]:
            try:
                with conn.transaction():
                    again = correct(conn, paper, result, revision, request["base"], group, given)
            except psycopg.errors.RaiseException as error:
                assert "conflicto_idempotencia" in str(error), error
            else:
                assert (again["event_id"], again["seq"]) == (event_id, seq)
                answers.append(given)
        assert len(answers) == 1, (result, revision, answers)
        with_one += answers != [None]
    assert with_one, "the copy carries no correction with its classification"


def test_a_hot_copy_of_the_current_head_restores_with_the_global_objects_installed(
    current_hot: Copy, installed_globals: Path, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5484, current_hot, installed_globals, _the_head_survives))


CHECK_ROW = (
    "SELECT market, symbol, minute, corte_vela, corte_cobertura, corte_sha256, trades,"
    " feed_open, feed_high, feed_low, feed_close, feed_volume, resultado, motivos, conocido"
    " FROM market.feed_rest_checks WHERE symbol = %s AND minute = %s"
)


def test_a_check_and_a_promise_survive_the_retirement_of_their_candle_and_a_restore(
    connect: Callable[..., psycopg.Connection],
    partitions: Callable[[date, date], None],
    installed_globals: Path,
    pghost: str,
    tmp_path: Path,
) -> None:
    """F5E3C2-11: a check against a REST candle and a promise of depth 50 are context. After
    kbot_retire retires the candle's day, a real hot copy restores both whole, with the
    batches they point at, and without the candle."""
    from kbot.ingest import alimento_db
    from tests.db.test_retirada import Case

    day = date(2010, 3, 4)  # older than every other day a test makes eligible
    m = datetime(2010, 3, 4, 10, 0, tzinfo=UTC)
    symbol = f"F{os.getpid()}USDTM"

    def seal(connect_: Callable[..., psycopg.Connection], partitions_: Any, sealed: date) -> None:
        partitions_(sealed, sealed)
        start = datetime(sealed.year, sealed.month, sealed.day, tzinfo=UTC)
        with connect_("kbot_ingest") as ingest:
            alimento.rest_candle(ingest, symbol, m)
            # the day of an instrument with trades closes whole: its 1440 minute states
            others = "FROM generate_series(%s::timestamptz, %s::timestamptz, interval '1 minute') g"
            others += " WHERE g <> %s"
            span = (start, start + timedelta(minutes=1439), m)
            ingest.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " SELECT 'FUTURES', %s, 'trade', g, 'S2', 0, 0, 0, 0 " + others,
                (symbol, *span),
            )
            ingest.execute(
                "INSERT INTO market.minute_status (market, symbol, minute_start, status,"
                " candle_state, flow_channel, flow_state) SELECT 'FUTURES', %s, g,"
                " 'sin_explicar', 'ausencia_no_verificable', 'trade', 'S2' " + others,
                (symbol, *span),
            )
            ingest.execute(
                "INSERT INTO market.minute_status (market, symbol, minute_start, status,"
                " candle_state, flow_channel, flow_state, candle_series) VALUES ('FUTURES', %s,"
                " %s, 'datos', 'cerrada_cruzada', 'trade', 'S1', 'last')",
                (symbol, m),
            )
        with connect_("kbot_archive") as archive:
            archive.execute("SELECT market.seal_day(%s)", (sealed,))

    case = Case(connect, partitions, tmp_path)
    generation = case.eligible(day, seal)
    with connect("postgres") as admin, connect("kbot_ingest") as ingest:
        alta = alimento.interest(admin, f"retirada-{os.getpid()}", True, symbol=symbol)
        batch = alimento.now_batch(ingest)
        desde = m - timedelta(seconds=10)
        batch.coverage = [("FUTURES", symbol, "abierta", alta, desde, None, None, True)]
        batch.trades = alimento.minute_trades(batch, symbol, m)
        alimento.write(ingest, batch)
        vela = alimento.candidate(ingest, symbol, m)
        assert vela is not None
        hecha = alimento_db.leer_comprobacion(ingest, vela)
        assert hecha is not None and hecha.resultado is not None, hecha
        assert hecha.resultado.motivos == () and hecha.resultado.operaciones == 4, hecha
        assert alimento_db.escribir_comprobacion(ingest, hecha) == "escrita"
        before = ingest.execute(CHECK_ROW, (symbol, m)).fetchone()
    assert before is not None
    report = case.retire()
    assert report.retired[:1] == [(day, generation)], report
    assert case.partitions_of(day) == 0
    root = tmp_path / "copia"
    root.mkdir()
    identity, recipients = _identity(root)
    copies = root / "copias"
    copies.mkdir()
    copy = local.hot_copy(
        copies,
        recipients,
        now=NOW,
        dsn=f"host={pghost} dbname=kbot user=kbot_backup",
        omit={},
        listing="L1",
    )
    made = _decrypted(identity, copy.path)

    def survives(conn: psycopg.Connection) -> None:
        assert conn.execute(CHECK_ROW, (symbol, m)).fetchone() == before
        promised = conn.execute(
            "SELECT l50 FROM market.feed_coverage WHERE interest_id = %s AND kind = 'abierta'",
            (alta,),
        ).fetchall()
        assert promised == [(True,)], promised
        anchors = {before[3], before[4]}
        found = conn.execute(
            "SELECT count(*) FROM market.feed_batches WHERE batch_id = ANY(%s)",
            (sorted(anchors),),
        ).fetchone()
        assert found == (len(anchors),), found
        candle = conn.execute(
            "SELECT count(*) FROM market.candles WHERE symbol = %s", (symbol,)
        ).fetchone()
        assert candle == (0,), "the candle's day is retired"
        retired = conn.execute(
            "SELECT generation_id::text FROM market.archive_retirements WHERE day = %s", (day,)
        ).fetchone()
        assert retired == (generation,), retired

    _complete(_restore(tmp_path, 5491, made, installed_globals, survives))


def test_a_hot_copy_of_0005_restores_with_its_own_global_objects(
    then_0005: Then, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5489, then_0005.hot, then_0005.globals_sql))


def test_a_hot_copy_of_0005_restores_with_the_global_objects_installed(
    then_0005: Then, installed_globals: Path, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5490, then_0005.hot, installed_globals))


def test_a_hot_copy_of_0006_restores_with_its_own_global_objects(
    then_0006: Then, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5492, then_0006.hot, then_0006.globals_sql))


def test_a_hot_copy_of_0006_restores_with_the_global_objects_installed(
    then_0006: Then, installed_globals: Path, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5498, then_0006.hot, installed_globals))


def test_a_hot_copy_of_0007_restores_with_its_own_global_objects(
    then_0007: Then, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5494, then_0007.hot, then_0007.globals_sql))


def test_a_hot_copy_of_0007_restores_with_the_global_objects_installed(
    then_0007: Then, installed_globals: Path, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5495, then_0007.hot, installed_globals))


def test_a_hot_copy_of_0008_restores_with_its_own_global_objects(
    then_0008: Then, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5497, then_0008.hot, then_0008.globals_sql))


def test_a_hot_copy_of_0008_restores_with_the_global_objects_installed(
    then_0008: Then, installed_globals: Path, tmp_path: Path
) -> None:
    _complete(_restore(tmp_path, 5498, then_0008.hot, installed_globals))


def test_global_objects_older_than_the_hot_copy_are_said_as_such(
    then: Then, current_hot: Copy, tmp_path: Path
) -> None:
    result = _restore(tmp_path, 5485, current_hot, then.globals_sql)
    assert result["estado"] == "fallida" and result["error"]["paso"] == 1
    assert "lacks roles of the hot copy" in result["error"]["mensaje"]
    assert "kbot_retire, kbot_upload" in result["error"]["mensaje"]


def test_an_extra_privilege_in_a_hot_copy_of_0004_stops_the_restore(
    then: Then, tmp_path: Path
) -> None:
    then.sql("GRANT TRUNCATE ON market.archive_seals TO kbot_web")
    try:
        altered = then.hot_copy("caliente-alterada")
    finally:
        then.sql("REVOKE TRUNCATE ON market.archive_seals FROM kbot_web")
    result = _restore(tmp_path, 5486, altered, then.globals_sql)
    assert result["estado"] == "fallida" and result["error"]["paso"] == 7
    assert (
        "unexpected table privilege: kbot_web market.archive_seals TRUNCATE"
        in result["error"]["mensaje"]
    )


@pytest.mark.parametrize(
    ("alteration", "step", "said"),
    [
        (
            "ALTER ROLE kbot_upload CONNECTION LIMIT 9;",
            1,
            "kbot_upload: attributes (True, 9, ['statement_timeout=30s'])",
        ),
        (
            "GRANT kbot_archive TO kbot_upload;",
            7,
            "unexpected membership: kbot_upload in kbot_archive",
        ),
    ],
)
def test_a_later_role_that_is_not_as_installed_stops_the_restore_of_a_copy_of_0004(
    then: Then,
    installed_globals: Path,
    tmp_path: Path,
    alteration: str,
    step: int,
    said: str,
) -> None:
    globals_sql = tmp_path / "globales-alterados.sql"
    globals_sql.write_text(
        installed_globals.read_text(encoding="utf-8") + f"\n{alteration}\n", encoding="utf-8"
    )
    result = _restore(tmp_path, 5487, then.hot, globals_sql)
    assert result["estado"] == "fallida" and result["error"]["paso"] == step
    assert said in result["error"]["mensaje"]
